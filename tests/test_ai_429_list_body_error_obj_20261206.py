"""A 429 body that is a JSON list ([{"error": {...}}]) is read like the dict form: flags and the retry hint."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
from services import parsing_utils as pu  # noqa: E402
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt  # noqa: E402
from capitalguard.interfaces.telegram import historical_receipt_retry as rr  # noqa: E402
from tests.test_historical_awaiting_ai_read_gate import _batch, _receipt, rr_db  # noqa: E402,F401

ERR = {"code": 429, "message": "Please retry in 12s",
       "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": "Q-per-day"}]},
                   {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "12.5s"}]}
AS_DICT = {"error": ERR}
AS_LIST = [{"error": ERR}]


def _all(body):
    return (pu._quota_id(body), pu._error_detail_types(body), pu._mentions_retry(body), pu._retry_hint_seconds({}, body))


def test_list_body_reads_like_dict_body():
    assert _all(AS_LIST) == _all(AS_DICT) == ("Q-per-day", "google.rpc.QuotaFailure,google.rpc.RetryInfo", True, 12.5)


@pytest.mark.parametrize("body", [[], [None], ["x"], [1, 2], [{"nope": 1}], [{"error": "text"}], [{"error": None}], {"error": []},
                                  None, "text", 5, {}])
def test_odd_bodies_never_raise_and_give_no_values(body):
    assert _all(body) == (None, "none", False, None)


@pytest.mark.parametrize("raw,expected", [("999999999999s", 86400.0), ("1e30", 86400.0), ("inf", 86400.0), ("-5s", 0.0),
                                          ("nan", None), ("soon", None), ("", None), ("86400", 86400.0), ("30s", 30.0)])
def test_retry_delay_is_bounded_never_negative_else_ignored(raw, expected):
    body = [{"error": {"details": [{"retryDelay": raw}]}}]
    assert pu._retry_hint_seconds({}, body) == expected
    assert pu._retry_hint_seconds({"retry-after": raw}, None) == expected


def test_post_with_retries_returns_the_hint_from_a_list_body(monkeypatch):
    import httpx

    class Resp:
        status_code = 429
        headers = {"content-type": "application/json"}
        text = "[]"

        def json(self):
            return AS_LIST

    class C:
        async def __aenter__(s): return s
        async def __aexit__(s, *a): return False
        async def post(s, *a, **k): return Resp()

    monkeypatch.setattr(httpx, "AsyncClient", C)
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "1")
    ok, body, status, _t, hint, diag = asyncio.run(pu._post_with_retries("http://x", {}, {}))
    assert (ok, status, hint) == (False, 429, 12.5)
    assert diag["body_shape"] == "json_non_dict"


def test_list_hint_stamps_the_pause_and_receipt_stays_awaiting(rr_db):
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=31)
    rr_db.commit()
    hint = pu._retry_hint_seconds({}, [{"error": {"details": [{"retryDelay": "3600s"}]}}])
    rr._mark_last_class(rec.id, "AI_PROVIDER_RATE_LIMITED", hint)
    rr_db.expire_all()
    row = rr_db.get(HistoricalForwardReceipt, rec.id)
    st = row.metadata_json["ai_retry"]
    until = datetime.fromisoformat(st["rate_limited_until"])
    now = datetime.now(timezone.utc)
    assert now + timedelta(seconds=3500) < until < now + timedelta(seconds=3700)
    assert row.validation_status == "AWAITING_AI_READ"
    created = now - timedelta(hours=1)
    assert not rr.is_due_awaiting(row.metadata_json, created, now)                       # paused
    assert rr.is_due_awaiting(row.metadata_json, created, until + timedelta(seconds=1))  # resumes after


def test_huge_list_hint_pause_is_capped_at_24h(rr_db):
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=32)
    rr_db.commit()
    hint = pu._retry_hint_seconds({}, [{"error": {"details": [{"retryDelay": "99999999999s"}]}}])
    rr._mark_last_class(rec.id, "AI_PROVIDER_RATE_LIMITED", hint)
    rr_db.expire_all()
    until = datetime.fromisoformat(rr_db.get(HistoricalForwardReceipt, rec.id).metadata_json["ai_retry"]["rate_limited_until"])
    assert until <= datetime.now(timezone.utc) + timedelta(hours=24, seconds=5)


def test_unusable_list_hint_keeps_normal_spacing(rr_db):
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=33)
    rr_db.commit()
    hint = pu._retry_hint_seconds({}, [{"error": {"details": [{"retryDelay": "soon"}]}}])
    rr._mark_last_class(rec.id, "AI_PROVIDER_RATE_LIMITED", hint)
    rr_db.expire_all()
    st = rr_db.get(HistoricalForwardReceipt, rec.id).metadata_json["ai_retry"]
    assert hint is None and "rate_limited_until" not in st


def test_unreadable_header_hint_does_not_hide_a_valid_body_hint():
    body = [{"error": {"details": [{"retryDelay": "7s"}]}}]
    assert pu._retry_hint_seconds({"retry-after": "soon"}, body) == 7.0   # garbage header, valid body
    assert pu._retry_hint_seconds({"retry-after": "nan"}, body) == 7.0    # NaN header, valid body
    assert pu._retry_hint_seconds({"retry-after": ""}, body) == 7.0       # empty header, valid body
    assert pu._retry_hint_seconds({"retry-after": "30"}, body) == 30.0    # a valid header still comes first


def test_unreadable_body_delay_does_not_hide_a_later_valid_one():
    body = [{"error": {"details": [{"retryDelay": "soon"}, {"retryDelay": "nan"}, {"retryDelay": "9s"}]}}]
    assert pu._retry_hint_seconds({}, body) == 9.0


def test_list_with_two_error_objects_reads_the_first_only():
    first = {"error": {"message": "no word", "details": [{"@type": "x/First", "retryDelay": "5s",
                                                           "violations": [{"quotaId": "Q-first"}]}]}}
    second = {"error": {"message": "please retry", "details": [{"@type": "x/Second", "retryDelay": "99s",
                                                                 "violations": [{"quotaId": "Q-second"}]}]}}
    body = [{"note": "no error object here"}, first, second]
    assert pu._quota_id(body) == "Q-first"
    assert pu._error_detail_types(body) == "First"
    assert pu._mentions_retry(body) is False
    assert pu._retry_hint_seconds({}, body) == 5.0
