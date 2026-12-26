"""Feed-layer diagnosis on the owner /ops_status face (2026-12-26).

Live evidence: a fresh Core process went /ready 503 after the blind
grace with an empty stream memory, and neither the host-replaced 503
body nor paid logs could name the failing layer (WS connect, REST
backfill, subscription proof, or an empty symbol set). These tests pin
that each layer is now named on the owner face with type/code/Aden
time only -- never a raw message, URL or secret -- and that the
public /ready summary is byte-for-byte the same contract.
"""
import asyncio
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import owner_operations as ops
from capitalguard.infrastructure.market.ws_client import BinanceWSClient

SECRET = "wss://example.invalid/stream?token=DO-NOT-LEAK-12345"


class _HttpError(Exception):
    def __init__(self, status):
        super().__init__(f"request failed for {SECRET}")
        self.response = MagicMock(status_code=status)


def _client(rest_get=None):
    client = BinanceWSClient(rest_get=rest_get)
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    client.handler = handler
    return client, emitted


def _feed(client_diag, **overrides):
    feed = {
        "watched_keys": ["BTCUSDT:Futures"],
        "active_trigger_count": 1,
        "degraded_symbols": [],
        "feed_blind": False,
        "uptime_seconds": 600.0,
        "last_tick_age_seconds": 3.0,
        "symbol_tick_age_seconds": {"BTCUSDT:Futures": 3.0},
        "alert_thread_alive": True,
        "streamer": {"clients": [client_diag]},
    }
    feed.update(overrides)
    return feed


def _lines(feed):
    return "\n".join(ops.feed_diagnosis_lines(feed))


# --- WS layer ---------------------------------------------------------------

def test_ws_error_records_type_and_http_code_without_raw_message():
    client, _ = _client()
    client.current_symbols = {"btcusdt"}
    client._pending_subscribe = {"btcusdt"}
    client._record_ws_error(_HttpError(451))
    diag = client.diagnostics()
    assert diag["connected"] is False
    assert diag["last_ws_error"]["error_type"] == "_HttpError"
    assert diag["last_ws_error"]["http_status"] == 451
    text = _lines(_feed(diag))
    assert "اتصال WS غير متصل" in text
    assert "_HttpError" in text and "رمز HTTP 451" in text
    assert "بتوقيت عدن" in text
    assert SECRET not in text and "DO-NOT-LEAK" not in text
    assert "example.invalid" not in text


def test_ws_connected_and_no_error_recorded_is_declared():
    client, _ = _client()
    client.ws = object()
    client._connected = True
    client._diag_connected_at = datetime(2026, 12, 26, 15, 53, 0,
                                         tzinfo=timezone.utc)
    text = _lines(_feed(client.diagnostics()))
    assert "اتصال WS متصل منذ 2026-12-26 18:53:00 بتوقيت عدن" in text
    assert "لا خطأ اتصال مسجل في هذه العملية" in text


# --- subscription proof layer ----------------------------------------------

def test_subscription_unproven_pending_and_empty_set_are_distinct():
    client, _ = _client()
    client.current_symbols = {"btcusdt"}
    client._pending_subscribe = {"btcusdt"}
    text = _lines(_feed(client.diagnostics()))
    assert "مرغوبة 1 (BTCUSDT)" in text and "معلقة 1" in text
    assert "إثبات الاشتراك: غير مثبت لـ BTCUSDT" in text

    empty, _ = _client()
    text = _lines(_feed(empty.diagnostics()))
    assert "مرغوبة 0" in text
    assert "لا رموز مرغوبة أصلاً (مجموعة الاشتراك فارغة)" in text

    proven, _ = _client()
    proven.current_symbols = {"btcusdt"}
    proven._verified_subscribe = {"btcusdt"}
    text = _lines(_feed(proven.diagnostics()))
    assert "مثبتة 1 (BTCUSDT)" in text
    assert "إثبات الاشتراك: مثبت كاملاً" in text


def test_subscription_rejection_venue_code_is_named():
    client, _ = _client()
    client.current_symbols = {"btcusdt"}
    client._pending_subscribe = {"btcusdt"}
    loop = asyncio.new_event_loop()
    client._agg_requests = {7: ("SUBSCRIBE", {"btcusdt": 0},
                                loop.create_future(), time.monotonic())}
    client._handle_agg_subscription_result(
        {"id": 7, "error": {"code": -1121, "msg": SECRET}, "code": -1121})
    diag = client.diagnostics()
    assert diag["last_subscription_rejection"]["venue_code"] == -1121
    text = _lines(_feed(diag))
    assert "آخر رفض اشتراك: رمز المنصة -1121" in text
    assert SECRET not in text and "DO-NOT-LEAK" not in text


# --- REST backfill layer ----------------------------------------------------

def test_backfill_http_failure_named_without_raw_message():
    async def rest_get(symbol, from_id, limit):
        raise _HttpError(451)

    client, _ = _client(rest_get=rest_get)
    client._last_agg_id["BTCUSDT"] = 10
    client._observed_head["BTCUSDT"] = 11
    asyncio.run(client._backfill_symbol("BTCUSDT"))
    diag = client.diagnostics()
    assert diag["last_backfill"]["outcome"] == "failure"
    assert diag["last_backfill"]["http_status"] == 451
    text = _lines(_feed(diag, degraded_symbols=["BTCUSDT"]))
    assert "آخر ملء REST (Futures): فشل لـ BTCUSDT" in text
    assert "رمز HTTP 451" in text and "بتوقيت عدن" in text
    assert "إخفاقات متتالية: BTCUSDT ×1" in text
    assert SECRET not in text and "DO-NOT-LEAK" not in text


def test_backfill_continuity_failure_is_classified_not_raw():
    async def rest_get(symbol, from_id, limit):
        return [{"a": 99, "p": "100.0", "T": 1_700_000_000_000}]

    client, _ = _client(rest_get=rest_get)
    client._last_agg_id["BTCUSDT"] = 10
    client._observed_head["BTCUSDT"] = 99
    asyncio.run(client._backfill_symbol("BTCUSDT"))
    diag = client.diagnostics()
    assert diag["last_backfill"]["reason_code"] == "CONTINUITY"
    text = _lines(_feed(diag))
    assert "انقطاع استمرارية التسلسل" in text
    assert "continuity" not in text


def test_backfill_success_and_no_backfill_recorded_are_declared():
    async def rest_get(symbol, from_id, limit):
        return [{"a": 11, "p": "100.0", "T": 1_700_000_000_000}]

    client, emitted = _client(rest_get=rest_get)
    client._last_agg_id["BTCUSDT"] = 10
    client._observed_head["BTCUSDT"] = 11
    asyncio.run(client._backfill_symbol("BTCUSDT"))
    assert any(p.get("control") == "resync_done" for p in emitted)
    text = _lines(_feed(client.diagnostics()))
    assert "آخر ملء REST (Futures): نجاح لـ BTCUSDT" in text

    fresh, _ = _client()
    text = _lines(_feed(fresh.diagnostics()))
    assert "لا ملء مسجل في هذه العملية" in text


# --- watched / degraded / blind / tick age ----------------------------------

def _alert(**fields):
    from capitalguard.application.services.alert_service import AlertService
    svc = AlertService.__new__(AlertService)
    svc._bg_thread = None
    svc._started_mono = time.monotonic() - 600
    svc._last_tick_at = None
    svc._symbol_last_tick = {}
    svc._degraded_symbols = set()
    svc._symbol_queues = {}
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": 2}]}
    svc.streamer = None
    for key, value in fields.items():
        setattr(svc, key, value)
    return svc


def test_blind_yes_after_grace_with_triggers_and_no_routed_tick():
    feed = _alert().feed_diagnostics()
    assert feed["feed_blind"] is True
    assert feed["watched_keys"] == ["BTCUSDT:Futures"]
    assert feed["last_tick_age_seconds"] is None
    text = _lines(feed)
    assert "الرموز المراقبة: 1 (BTCUSDT:Futures)" in text
    assert "عمى البث: نعم" in text
    assert "لا تيك موجه في هذه العملية بعد" in text
    # No streamer bound: the WS/REST/subscription source is declared
    # unavailable, never invented.
    assert "غير متاح" in text


def test_blind_undecided_inside_grace_and_no_when_idle_or_ticked():
    young = _alert(_started_mono=time.monotonic() - 60).feed_diagnostics()
    assert young["feed_blind"] is None
    assert "لم يُحسم بعد" in _lines(young)

    idle = _alert(active_triggers={}).feed_diagnostics()
    assert idle["feed_blind"] is False
    assert "عمى البث: لا" in _lines(idle)

    ticked = _alert(
        _last_tick_at=time.monotonic() - 5,
        _symbol_last_tick={"BTCUSDT:Futures": time.monotonic() - 5},
    ).feed_diagnostics()
    assert ticked["feed_blind"] is False
    assert "عمر آخر تيك موجه: 5 ثانية" in _lines(ticked)


def test_degraded_symbols_named_on_owner_face():
    feed = _alert(_degraded_symbols={"BTCUSDT"}).feed_diagnostics()
    assert feed["degraded_symbols"] == ["BTCUSDT"]
    text = _lines(feed)
    assert "الرموز المتدهورة: 1 (BTCUSDT)" in text
    assert "التقييم معلّق" in text


def test_missing_feed_source_declared_unavailable():
    text = _lines(None)
    assert "تشخيص البث: غير متاح" in text
    assert "لا يُستنتج سبب من غيابه" in text


def test_blind_bounds_mirror_ready_constants():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.interfaces.api import main as api_main
    assert AlertService._FEED_BLIND_GRACE_SECONDS == \
        api_main.FEED_BLIND_GRACE_SECONDS
    assert AlertService._FEED_BLIND_CONFIRM_SECONDS == \
        api_main.FEED_BLIND_CONFIRM_SECONDS


# --- public /ready unchanged -------------------------------------------------

def test_public_ready_summary_unchanged_and_leaks_no_symbols(monkeypatch):
    pytest.importorskip("fastapi.testclient", reason="FastAPI test client")
    from fastapi.testclient import TestClient
    from capitalguard.interfaces.api.main import app

    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = None
    alert.symbol_tick_ages.return_value = {}
    alert.degraded_symbols.return_value = ["BTCUSDT"]
    alert.active_trigger_count.return_value = 1
    alert.scalar_spot_trigger_count.return_value = 0
    alert.other_spot_trigger_count.return_value = 0
    for attr, value in {"ready": True, "ptb_app": MagicMock(),
                        "services": {"alert_service": alert},
                        "runtime_status": "ready",
                        "degraded_tasks": set()}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)

    response = TestClient(app).get("/ready")
    assert response.status_code == 503  # degraded symbol still red
    detail = response.json()["detail"]
    assert set(detail) == {"status", "ai_service", "ptb_persistence_backend",
                           "build_commit", "build_commit_state"}
    assert "BTCUSDT" not in response.text


def test_owner_operations_text_carries_feed_diagnosis(db_session):
    client, _ = _client()
    client.current_symbols = {"btcusdt"}
    client._pending_subscribe = {"btcusdt"}
    client._record_ws_error(_HttpError(451))
    feed = _feed(client.diagnostics(), degraded_symbols=["BTCUSDT"],
                 feed_blind=True, last_tick_age_seconds=None)
    text = ops.owner_operations_text(
        db_session, now=datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc),
        feed_diagnosis=feed)
    assert "الرموز المراقبة: 1 (BTCUSDT:Futures)" in text
    assert "الرموز المتدهورة: 1 (BTCUSDT)" in text
    assert "عمى البث: نعم" in text
    assert "رمز HTTP 451" in text
    assert "إثبات الاشتراك: غير مثبت" in text
    assert SECRET not in text
    assert len(text) < 4096

# --- whole-face Telegram bound: reviewer case 2026-12-26 -------------------
# Ten symbols of 20 characters per market, every subscription list full:
# the unbounded face reached 4,164 chars before the last error line.

def _reviewer_feed():
    def syms(prefix):
        return [f"{prefix}{i:02d}" + "X" * 15 for i in range(10)]

    fut, spot = syms("FUT"), syms("SPT")
    assert all(len(s) == 20 for s in fut + spot)
    at = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)

    def client(market, symbols):
        return {
            "market": market, "connected": False, "connected_at": at,
            "last_ws_error": {"error_type": "ClientConnectorError",
                              "http_status": 451, "at": at},
            "desired_symbols": symbols, "verified_symbols": symbols,
            "pending_subscribe": symbols,
            "last_subscription_rejection": {
                "venue_code": -1121, "symbols": symbols, "at": at},
            "last_backfill": {
                "outcome": "failure", "symbol": symbols[0],
                "error_type": "ClientResponseError", "http_status": 451,
                "reason_code": "CONTINUITY", "at": at},
            "backfill_running": symbols,
            "backfill_failures": {s: 3 for s in symbols},
        }

    return {
        "watched_keys": [s + ":Futures" for s in fut]
                        + [s + ":Spot" for s in spot],
        "active_trigger_count": 20, "degraded_symbols": fut + spot,
        "feed_blind": True, "uptime_seconds": 600.0,
        "last_tick_age_seconds": None,
        "streamer": {"clients": [client("Futures", fut),
                                 client("Spot", spot)]},
    }


def test_reviewer_case_ten_20char_symbols_per_market_stays_under_4096(
        db_session):
    from capitalguard.infrastructure.db.models import Channel, User
    from capitalguard.infrastructure.observability.handler_failure import (
        last_handler_failure_line,
    )
    owner = User(telegram_user_id=31337, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    for i in range(40):
        db_session.add(Channel(
            analyst_id=owner.id, telegram_channel_id=-5000 - i,
            title=("قناة طويلة & " * 12) + str(i), is_active=True))
    db_session.flush()
    feed = _reviewer_feed()
    page = 1
    while True:
        text = ops.owner_operations_text(
            db_session,
            now=datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc),
            page=page, feed_diagnosis=feed)
        # Whole face as sent: /ops_status appends the handler line.
        whole = text + "\n" + last_handler_failure_line()
        assert len(whole) < 4096, f"page {page}: {len(whole)} chars"
        # Diagnosis layers survive the bound, remainders declared.
        assert "الرموز المراقبة: 20" in text
        assert "الرموز المتدهورة: 20" in text
        assert "عمى البث: نعم" in text
        assert "بث Futures: اتصال WS غير متصل" in text
        assert "بث Spot: اتصال WS غير متصل" in text
        assert "اشتراك Futures: مرغوبة 10" in text
        assert "إثبات الاشتراك: غير مثبت" in text
        assert "آخر رفض اشتراك: رمز المنصة -1121" in text
        assert "آخر ملء REST (Futures): فشل" in text
        assert "آخر ملء REST (Spot): فشل" in text
        assert "رمز HTTP 451" in text
        assert "انقطاع استمرارية التسلسل" in text
        assert "أخرى" in text  # capped lists declare their remainder
        assert SECRET not in text
        if f"/ops_status {page + 1}" not in text:
            break
        page += 1
        assert page < 20
    assert page > 1  # channels paged, not dropped
