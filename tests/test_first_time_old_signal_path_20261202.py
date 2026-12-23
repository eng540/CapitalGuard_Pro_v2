"""First-time forward of an old signal: adaptive path (1m) instead of the plain 1d path, and a one-time fallback to it."""
import logging
from datetime import datetime, timedelta, timezone

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from tests.test_historical_forwarding_auto_progression import FakeProvider, _ai_record, _auto_batch

TEXT = "#BTCUSDT LONG Entry 91850.9 Stop 91000 TP1 92000 Futures"


def _spy(svc, fail_on=None, exc=None):
    calls = []
    real = svc.replay_service.replay_g6

    def wrapped(session, **kw):
        calls.append(kw["interval"])
        if fail_on and kw["interval"] in fail_on:
            raise exc
        return real(session, **kw)

    svc.replay_service.replay_g6 = wrapped
    return calls


def _run(db_session, svc, age_days):
    now = datetime.now(timezone.utc)
    src = now - timedelta(days=age_days)
    batch, _, _, _ = _auto_batch(db_session, raw_text=TEXT, source_time=src, ai_record=_ai_record(entry="91850.9", stop="91000", targets=(("92000", None),)))
    return svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=now, limit=3, provider=FakeProvider())["items"][0]


def test_old_signal_uses_adaptive_interval_not_1d(db_session):
    svc = HistoricalForwardingService()
    calls = _spy(svc)
    _run(db_session, svc, 300)
    assert calls == ["1m"]


def test_recent_signal_also_uses_the_one_minute_adaptive_path(db_session):
    # P0-1 (20261204): the resolution never depends on the post's age.
    svc = HistoricalForwardingService()
    calls = _spy(svc)
    _run(db_session, svc, 20)
    assert calls == ["1m"]


def test_code_error_on_plain_path_falls_back_to_adaptive_once(db_session, caplog):
    svc = HistoricalForwardingService()
    svc._auto_replay_interval = lambda start, end: "1h"   # force the plain path: the one-time fallback is kept as a safety net
    calls = _spy(svc, fail_on={"1h"}, exc=ValueError("boom"))
    with caplog.at_level(logging.WARNING):
        item = _run(db_session, svc, 20)
    assert calls == ["1h", "1m"]
    assert item.get("error_type") is None and item["status"] != "REPLAY_FAILED"
    assert any("retry on adaptive path" in r.getMessage() for r in caplog.records)


def test_error_on_adaptive_path_is_not_retried_and_reports_internal_error(db_session):
    svc = HistoricalForwardingService()
    calls = _spy(svc, fail_on={"1m"}, exc=ValueError("boom"))
    item = _run(db_session, svc, 300)
    assert calls == ["1m"]
    assert item["status"] == "REPLAY_FAILED" and item["error_type"] == "ValueError"


def test_error_after_replay_returns_is_not_retried_and_state_is_clean(db_session):
    svc = HistoricalForwardingService()
    svc._auto_replay_interval = lambda start, end: "1h"   # force the plain path: the one-time fallback is kept as a safety net
    calls = _spy(svc)

    def boom(*a, **k):
        raise ValueError("after")
    svc._attach_measurement = boom
    now = datetime.now(timezone.utc)
    batch, _, _, _ = _auto_batch(db_session, raw_text=TEXT, source_time=now - timedelta(days=20), ai_record=_ai_record(entry="91850.9", stop="91000", targets=(("92000", None),)))
    res = svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=now, limit=3, provider=FakeProvider())
    assert calls == ["1h"]
    item = res["items"][0]
    assert item["status"] == "REPLAY_FAILED" and "adaptive_fallback" not in item
    assert res["failed"] == 1 and len(res["items"]) == 1


def test_fallback_marks_item_and_counts_once(db_session):
    svc = HistoricalForwardingService()
    svc._auto_replay_interval = lambda start, end: "1h"   # force the plain path: the one-time fallback is kept as a safety net
    _spy(svc, fail_on={"1h"}, exc=ValueError("boom"))
    now = datetime.now(timezone.utc)
    batch, _, _, _ = _auto_batch(db_session, raw_text=TEXT, source_time=now - timedelta(days=20), ai_record=_ai_record(entry="91850.9", stop="91000", targets=(("92000", None),)))
    res = svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=now, limit=3, provider=FakeProvider())
    item = res["items"][0]
    assert item["adaptive_fallback"] is True and item["interval"] == "1m"
    assert len(res["items"]) == 1 and res["failed"] == 0
    assert len([s for s in (res.get("replay_statuses") or [])]) <= 1
