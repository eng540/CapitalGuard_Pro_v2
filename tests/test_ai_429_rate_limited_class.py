"""429 handling: provider retry hint parsing, the separate rate-limited class, daily-quota pause and resume,
and the guarantee that rate limiting never consumes the content cap or exhausts a deferred receipt on age."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from services import parsing_utils  # noqa: E402
from services.provider_router import ProviderRouter  # noqa: E402

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_ai_routing_record import has_usable_read, raw_text_sha256
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
from capitalguard.interfaces.telegram import historical_receipt_retry as rr
from tests.test_historical_awaiting_ai_read_gate import RAW, _batch, _failed_rec, _receipt, rr_db  # noqa: F401


# ---- body parsing with and without retryDelay ----

def test_retry_hint_from_header():
    assert parsing_utils._retry_hint_seconds({"retry-after": "30"}, None) == 30.0


def test_retry_hint_from_google_body_retry_delay():
    body = {"error": {"details": [{"@type": "x.RetryInfo", "retryDelay": "12.5s"}]}}
    assert parsing_utils._retry_hint_seconds({}, body) == 12.5


def test_retry_hint_absent_or_garbage_is_none():
    assert parsing_utils._retry_hint_seconds({}, {"error": {"details": []}}) is None
    assert parsing_utils._retry_hint_seconds({"retry-after": "soon"}, None) is None
    assert parsing_utils._retry_hint_seconds(None, "not a dict") is None


def test_quota_id_only_quota_id_is_extracted():
    body = {"error": {"message": "USER TEXT SECRET", "details": [{"violations": [{"quotaId": "PerDay-X", "other": "k"}]}]}}
    assert parsing_utils._quota_id(body) == "PerDay-X"
    assert parsing_utils._quota_id({}) is None


def test_router_rests_route_on_provider_hint_and_keeps_floor():
    router = ProviderRouter([])
    fake = SimpleNamespace(route_name="a")
    router.record_failure(fake, 429, 600.0)
    assert router._resting["a"] - __import__("time").monotonic() > 500
    router.record_failure(fake, 429, None)
    assert router._resting["a"] - __import__("time").monotonic() <= router.rate_limit_cooldown_seconds + 1


# ---- the bot maps 429 to its own class (never the exception type name) ----

def test_http_429_maps_to_rate_limited_class_with_hint(monkeypatch):
    import httpx

    class Resp:
        status_code = 429
        headers = {"retry-after": "900"}

        def json(self):
            return {}

    class C:
        async def __aenter__(s): return s
        async def __aexit__(s, *a): return False
        async def post(s, *a, **k): return Resp()

    monkeypatch.setattr(httpx, "AsyncClient", C)
    call = r.make_http_ai_call("http://x/ai/parse", 1)
    with pytest.raises(r.AiRateLimitedError) as e:
        asyncio.run(call("t"))
    assert e.value.retry_after_seconds == 900.0

    # decision level: class is the explicit name, which is in the no-read set
    class Spy:
        async def __call__(self, text):
            raise r.AiRateLimitedError(900.0)
    d = asyncio.run(r.route_text_ai_first(r.NO_LOCAL, "t", Spy()))
    assert d.failure_class == "AI_PROVIDER_RATE_LIMITED" and d.retry_after_seconds == 900.0


def test_rate_limited_record_is_never_a_usable_read():
    rec = _failed_rec("AI_PROVIDER_RATE_LIMITED")
    assert has_usable_read({"ai_routing": rec}, RAW) is False


# ---- daily-quota pause and resume ----

def test_rate_limited_receipt_waits_until_hint_then_resumes():
    now = datetime.now(timezone.utc)
    created = now - timedelta(hours=1)
    state = {"n": 1, "last_class": "AI_PROVIDER_RATE_LIMITED",
             "last_at": (now - timedelta(minutes=5)).isoformat(),
             "rate_limited_until": (now + timedelta(hours=3)).isoformat()}
    assert not rr.is_due_awaiting({"ai_retry": state}, created, now)                      # paused
    assert rr.is_due_awaiting({"ai_retry": state}, created, now + timedelta(hours=3, seconds=1))  # resumed


def test_rate_limited_wait_outlives_the_72h_provider_window():
    now = datetime.now(timezone.utc)
    created = now - timedelta(seconds=rr.AWAITING_PROVIDER_MAX_AGE_SECONDS + 3600)
    state = {"n": 4, "last_class": "AI_PROVIDER_RATE_LIMITED", "last_at": (now - timedelta(hours=5)).isoformat()}
    assert rr.is_due_awaiting({"ai_retry": state}, created, now)
    state["last_class"] = "AI_PROVIDER_UNAVAILABLE"
    assert not rr.is_due_awaiting({"ai_retry": state}, created, now)


def test_rate_limited_never_exhausts_on_age_and_stays_awaiting(rr_db):
    batch = _batch(rr_db)
    old = _receipt(rr_db, batch, sid=21, age=rr.AWAITING_PROVIDER_MAX_AGE_SECONDS + 500, meta={
        "ai_retry": {"n": 3, "last_class": "AI_PROVIDER_RATE_LIMITED", "last_at": datetime.now(timezone.utc).isoformat()}})
    rr_db.commit()
    done, _ = rr._exhaust_awaiting()
    assert old.id not in done
    assert rr_db.get(HistoricalForwardReceipt, old.id).validation_status == "AWAITING_AI_READ"


# ---- not consuming the content cap ----

def test_rate_limited_tries_do_not_count_toward_content_cap(rr_db):
    now = datetime.now(timezone.utc)
    state = {"n": rr.AWAITING_CONTENT_MAX_ATTEMPTS + 3, "last_class": "AI_PROVIDER_RATE_LIMITED",
             "last_at": (now - timedelta(hours=5)).isoformat()}
    assert rr.is_due_awaiting({"ai_retry": state}, now - timedelta(hours=10), now)
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=22, meta={"ai_retry": dict(state, last_at=now.isoformat())})
    rr_db.commit()
    done, _ = rr._exhaust_awaiting()
    assert rec.id not in done


def test_mark_last_class_stores_pause_and_clears_it_on_other_class(rr_db):
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=23)
    rr_db.commit()
    rr._mark_last_class(rec.id, "AI_PROVIDER_RATE_LIMITED", 3600)
    rr_db.expire_all()
    st = rr_db.get(HistoricalForwardReceipt, rec.id).metadata_json["ai_retry"]
    assert st["last_class"] == "AI_PROVIDER_RATE_LIMITED" and "rate_limited_until" in st
    rr._mark_last_class(rec.id, "AI_PROVIDER_UNAVAILABLE", None)
    rr_db.expire_all()
    assert "rate_limited_until" not in rr_db.get(HistoricalForwardReceipt, rec.id).metadata_json["ai_retry"]


# ---- acceptance condition 1: the 429 warning carries route, quota id and hint, never the body or user text ----

def test_429_warning_logs_route_quota_and_hint_never_body_or_user_text(monkeypatch, caplog):
    import logging

    from services import llm_parser as L
    from services.provider_router import ProviderRoute

    secret_body = "fake-provider-secret-9f8e7d"
    user_text = "fake user text SECRET-USER-7734"
    route = ProviderRoute("gemini", "gemini-2.5-flash-lite", "https://invalid.test/chat", "fake", "openai",
                          frozenset({"text"}), 1)
    monkeypatch.setattr(L, "get_provider_router", lambda: ProviderRouter([route]))
    body = {"error": {"message": f"quota exceeded {secret_body}",
                      "details": [{"@type": "x.RetryInfo", "retryDelay": "321s"},
                                  {"violations": [{"quotaId": "PerDayQuota-7"}]}]}}

    async def post(url, headers, payload):
        return False, body, 429, {}, 321.0, None

    monkeypatch.setattr(L, "_post_with_retries", post)
    with caplog.at_level(logging.DEBUG):
        out = asyncio.run(L._parse_with_configured_routes(user_text))
    assert out == {"__error_code__": "provider_rate_limited", "retry_after_seconds": 321.0}
    warn = [r for r in caplog.records if r.name == L.log.name and r.levelno >= logging.WARNING]
    assert len(warn) == 1, [r.getMessage() for r in caplog.records]
    msg = warn[0].getMessage()
    assert route.route_name in msg and "PerDayQuota-7" in msg and "321" in msg
    for r in caplog.records:
        assert secret_body not in r.getMessage()
        assert user_text not in r.getMessage()
        assert r.exc_info is None


# ---- a 429 without a hint keeps the normal spacing; no quota window is guessed ----

def test_rate_limited_without_hint_keeps_normal_spacing_and_guesses_no_window(rr_db):
    now = datetime.now(timezone.utc)
    created = now - timedelta(hours=1)
    base = {"n": 1, "last_class": "AI_PROVIDER_RATE_LIMITED"}
    early = dict(base, last_at=(now - timedelta(seconds=rr.DELAYS_SECONDS[1] - 1)).isoformat())
    late = dict(base, last_at=(now - timedelta(seconds=rr.DELAYS_SECONDS[1] + 1)).isoformat())
    assert not rr.is_due_awaiting({"ai_retry": early}, created, now)   # normal spacing still applies
    assert rr.is_due_awaiting({"ai_retry": late}, created, now)        # no guessed window beyond it
    batch = _batch(rr_db)
    rec = _receipt(rr_db, batch, sid=24)
    rr_db.commit()
    rr._mark_last_class(rec.id, "AI_PROVIDER_RATE_LIMITED", None)
    rr_db.expire_all()
    st = rr_db.get(HistoricalForwardReceipt, rec.id).metadata_json["ai_retry"]
    assert st["last_class"] == "AI_PROVIDER_RATE_LIMITED" and "rate_limited_until" not in st


# ---- 429 diagnostics: body_json, detail @type names, retry-word boolean; never values or text ----

def test_error_detail_types_names_only_and_never_raises():
    body = {"error": {"details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "9s"},
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": "q"}]},
        {"violations": []},
        "junk",
    ]}}
    assert parsing_utils._error_detail_types(body) == "google.rpc.QuotaFailure,google.rpc.RetryInfo"
    assert parsing_utils._error_detail_types({}) == "none"
    assert parsing_utils._error_detail_types(None) == "none"
    assert parsing_utils._error_detail_types("not a dict") == "none"
    assert parsing_utils._error_detail_types({"error": {"details": "junk"}}) == "none"


def test_mentions_retry_boolean_only_and_never_raises():
    assert parsing_utils._mentions_retry({"error": {"message": "Please RETRY in 32s"}}) is True
    assert parsing_utils._mentions_retry({"error": {"message": "quota exceeded"}}) is False
    assert parsing_utils._mentions_retry({}) is False
    assert parsing_utils._mentions_retry(None) is False
    assert parsing_utils._mentions_retry({"error": {"message": 42}}) is False


def test_429_warning_carries_diagnostics_and_still_never_body_or_user_text(monkeypatch, caplog):
    import logging

    from services import llm_parser as L
    from services.provider_router import ProviderRoute

    secret_body = "fake-provider-secret-5a6b7c"
    user_text = "fake user text SECRET-USER-990011"
    route = ProviderRoute("gemini", "gemini-2.5-flash-lite", "https://invalid.test/chat", "fake", "openai",
                          frozenset({"text"}), 1)
    monkeypatch.setattr(L, "get_provider_router", lambda: ProviderRouter([route]))
    body = {"error": {"message": f"Quota exceeded, please retry later. {secret_body}",
                      "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "44s"},
                                  {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                   "violations": [{"quotaId": "PerDay-9"}]}]}}

    async def post(url, headers, payload):
        return False, body, 429, {}, 44.0, None

    monkeypatch.setattr(L, "_post_with_retries", post)
    with caplog.at_level(logging.DEBUG):
        out = asyncio.run(L._parse_with_configured_routes(user_text))
    assert out == {"__error_code__": "provider_rate_limited", "retry_after_seconds": 44.0}
    warn = [r for r in caplog.records if r.name == L.log.name and r.levelno >= logging.WARNING]
    assert len(warn) == 1, [r.getMessage() for r in caplog.records]
    msg = warn[0].getMessage()
    assert "body_json=True" in msg
    assert "detail_types=google.rpc.QuotaFailure,google.rpc.RetryInfo" in msg
    assert "retry_word=True" in msg
    assert "PerDay-9" in msg and "44" in msg and route.route_name in msg
    for r in caplog.records:
        assert secret_body not in r.getMessage()
        assert user_text not in r.getMessage()
        assert r.exc_info is None


def test_429_warning_non_json_body_logs_flags_only(monkeypatch, caplog):
    import logging

    from services import llm_parser as L
    from services.provider_router import ProviderRoute

    user_text = "fake user text SECRET-USER-554433"
    route = ProviderRoute("gemini", "gemini-2.5-flash-lite", "https://invalid.test/chat", "fake", "openai",
                          frozenset({"text"}), 1)
    monkeypatch.setattr(L, "get_provider_router", lambda: ProviderRouter([route]))

    async def post(url, headers, payload):
        return False, None, 429, {}, None, None   # non-JSON 429 body: parsed body is None

    monkeypatch.setattr(L, "_post_with_retries", post)
    with caplog.at_level(logging.DEBUG):
        out = asyncio.run(L._parse_with_configured_routes(user_text))
    assert out == {"__error_code__": "provider_rate_limited"}
    warn = [r for r in caplog.records if r.name == L.log.name and r.levelno >= logging.WARNING]
    assert len(warn) == 1, [r.getMessage() for r in caplog.records]
    msg = warn[0].getMessage()
    assert "body_json=False" in msg and "detail_types=none" in msg and "retry_word=False" in msg
    assert "quota_id=None" in msg and "retry_after_seconds=None" in msg
    for r in caplog.records:
        assert user_text not in r.getMessage()
        assert r.exc_info is None


# ---- 429 response diagnostics: _safe_token / _host_class / _rate_limit_diag, secrets never logged ----

def test_safe_token_keeps_safe_chars_replaces_others_caps_at_40():
    assert parsing_utils._safe_token("nginx/1.25.4") == "nginx/1.25.4"
    assert parsing_utils._safe_token("gfe") == "gfe"
    assert parsing_utils._safe_token("a b") == "a#b"
    assert parsing_utils._safe_token("gfe v2") == "gfe#v2"
    assert parsing_utils._safe_token("x" * 100) == "x" * 40
    assert parsing_utils._safe_token("") is None
    assert parsing_utils._safe_token("$$$") == "###"


def test_host_class_google_proxy_other_unknown():
    assert parsing_utils._host_class({}, "gfe") == "google"
    assert parsing_utils._host_class({}, "ESF") == "google"
    assert parsing_utils._host_class({"cf-ray": "abc"}, "cloudflare") == "proxy"
    assert parsing_utils._host_class({"cf-ray": "abc"}, "") == "proxy"
    assert parsing_utils._host_class({"x-envoy-upstream-service-time": "5"}, "") == "proxy"
    assert parsing_utils._host_class({}, "my-custom-server") == "other"
    assert parsing_utils._host_class({}, "") == "unknown"
    assert parsing_utils._host_class(None, "") == "unknown"
    # the server token wins over proxy markers: a Google front end behind a proxy is still google
    assert parsing_utils._host_class({"cf-ray": "abc"}, "gfe") == "google"


def test_rate_limit_diag_numbers_and_tokens_only_never_secrets():
    headers = {
        "Authorization": "Bearer fake-secret-aaa111",
        "Cookie": "session=fake-secret-bbb222",
        "Set-Cookie": "x=fake-secret-ccc333",
        "X-Api-Key": "fake-secret-ddd444",
        "Content-Type": "application/json; charset=utf-8",
        "Retry-After": "30",
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": "soon",
        "Server": "gfe",
        "Via": "1.1 google",
    }
    raw = "raw body fake-secret-eee555"
    body = {"error": {"message": "fake-secret-eee555"}}
    d = parsing_utils._rate_limit_diag(headers, body, raw)
    assert d["body_chars"] == len(raw)
    assert d["body_json"] is True
    assert d["body_shape"] == "json_dict"
    assert d["content_type"] == "application/json"
    assert d["rate_headers"] == "retry-after=30,x-ratelimit-remaining=0"
    assert d["host_class"] == "google"
    assert d["server"] == "gfe"
    names = d["header_names"].split(",")
    assert "via" in names
    for banned in ("authorization", "cookie", "set-cookie", "x-api-key"):
        assert banned not in names
    assert d["other_headers"] == 4                       # the four sensitive names: counted, never named
    joined = ",".join(str(v) for v in d.values())
    for secret in ("fake-secret-aaa111", "fake-secret-bbb222", "fake-secret-ccc333",
                   "fake-secret-ddd444", "fake-secret-eee555"):
        assert secret not in joined
    assert "1.1 google" not in joined                    # the Via VALUE is never a diag value
    assert "utf-8" not in joined                         # content-type parameters are never a diag value


def test_rate_limit_diag_body_shapes_and_never_raises():
    assert parsing_utils._rate_limit_diag({}, None, "")["body_shape"] == "none"
    assert parsing_utils._rate_limit_diag({}, None, "<html>down</html>")["body_shape"] == "html_like"
    assert parsing_utils._rate_limit_diag({}, ["x"], '["x"]')["body_shape"] == "json_non_dict"
    assert parsing_utils._rate_limit_diag({}, None, "weird")["body_shape"] == "other_text"
    d = parsing_utils._rate_limit_diag(None, None, None)
    assert d["body_chars"] == 0 and d["host_class"] == "unknown"


def test_429_warning_carries_response_diagnostics_and_still_never_secrets(monkeypatch, caplog):
    import logging

    from services import llm_parser as L
    from services.provider_router import ProviderRoute

    user_text = "fake user text SECRET-USER-112233"
    route = ProviderRoute("gemini", "gemini-2.5-flash-lite", "https://invalid.test/chat", "fake", "openai",
                          frozenset({"text"}), 1)
    monkeypatch.setattr(L, "get_provider_router", lambda: ProviderRouter([route]))
    headers = {
        "Authorization": "Bearer fake-secret-hdr-445566",
        "Cookie": "session=fake-secret-hdr-778899",
        "Set-Cookie": "x=fake-secret-hdr-101010",
        "X-Api-Key": "fake-secret-hdr-121212",
        "Content-Type": "text/html; charset=utf-8",
        "Retry-After": "17",
        "Server": "gfe v2",
        "Via": "1.1 google",
    }
    raw = "<html>fake-secret-body-131313</html>"
    diag = parsing_utils._rate_limit_diag(headers, None, raw)

    async def post(url, hdrs, payload):
        return False, None, 429, raw, 17.0, diag

    monkeypatch.setattr(L, "_post_with_retries", post)
    with caplog.at_level(logging.DEBUG):
        out = asyncio.run(L._parse_with_configured_routes(user_text))
    assert out == {"__error_code__": "provider_rate_limited", "retry_after_seconds": 17.0}
    warn = [r for r in caplog.records if r.name == L.log.name and r.levelno >= logging.WARNING]
    assert len(warn) == 1, [r.getMessage() for r in caplog.records]
    msg = warn[0].getMessage()
    assert f"body_chars={len(raw)}" in msg
    assert "body_shape=html_like" in msg
    assert "content_type=text/html" in msg
    assert "headers=content-type,retry-after,server,via" in msg  # allowlisted names only
    assert "other_headers=4" in msg                  # Authorization/Cookie/Set-Cookie/X-Api-Key: counted, never named
    assert "rate_headers=retry-after=17" in msg
    assert "host_class=google" in msg
    assert "server=gfe#v2" in msg                    # sanitized: space replaced by the fixed token
    for r in caplog.records:
        m = r.getMessage()
        for secret in ("fake-secret-hdr-445566", "fake-secret-hdr-778899", "fake-secret-hdr-101010",
                       "fake-secret-hdr-121212", "fake-secret-body-131313", user_text, raw,
                       "1.1 google", "utf-8"):       # no disallowed header VALUE either (Via value, ct parameters)
            assert secret not in m
        assert r.exc_info is None


# ---- shape proof: every diag value matches its allowed format; unlisted names are counted, never named ----

def test_diag_values_match_the_allowed_shapes_and_unlisted_names_are_counted():
    import re as _re
    token = _re.compile(r"[A-Za-z0-9./-]{1,40}")
    rate = _re.compile(r"[a-z0-9-]+=[0-9]+(\.[0-9]+)?(,[a-z0-9-]+=[0-9]+(\.[0-9]+)?)*")
    headers = {
        "Content-Type": "text/html; charset=utf-8",
        "Retry-After": "9",
        "Server": "ESF",
        "Via": "1.1 google",
        "X-Session-Id": "fake-secret-sess-1",
        "X-Csrf": "fake-secret-csrf-2",
    }
    d = parsing_utils._rate_limit_diag(headers, None, "<html>x</html>")
    assert isinstance(d["body_chars"], int) and d["body_chars"] >= 0
    assert isinstance(d["body_json"], bool)
    assert d["body_shape"] in {"none", "json_dict", "json_non_dict", "html_like", "other_text"}
    assert d["host_class"] in {"google", "proxy", "other", "unknown"}
    assert isinstance(d["other_headers"], int)
    for field in ("content_type", "server"):
        assert d[field] == "none" or token.fullmatch(d[field])
    names = [] if d["header_names"] == "none" else d["header_names"].split(",")
    for n in names:
        assert parsing_utils._allowed_name(n)
    assert d["rate_headers"] == "none" or rate.fullmatch(d["rate_headers"])
    assert d["other_headers"] == 2                        # x-session-id and x-csrf: counted, never named
    assert "x-session-id" not in d["header_names"] and "x-csrf" not in d["header_names"]
    joined = ",".join(str(v) for v in d.values())
    for leaked in ("1.1 google", "utf-8", "fake-secret-sess-1", "fake-secret-csrf-2"):
        assert leaked not in joined
