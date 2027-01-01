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
from types import SimpleNamespace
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
    svc.active_triggers = {"BTCUSDT:Futures": [
        {"id": 2, "item_type": "recommendation"}]}
    # Oldest active trigger loaded with the process. Its age alone
    # never confirms blindness; reviewer-case tests override it.
    svc._trigger_loaded = {("recommendation", 2): (
        1, "rebuild", time.monotonic() - 600)}
    svc.streamer = None
    for key, value in fields.items():
        setattr(svc, key, value)
    return svc


def _shared_clock(monkeypatch, start, *, spot_enabled=False):
    """One controlled monotonic clock for both blind-verdict faces.

    Module first-seen lists start empty exactly as in a fresh
    process; no old state is injected anywhere. Tests advance the
    clock to let the shared 60s confirmation window complete.
    """
    from capitalguard.application.services import alert_service as alert_mod
    from capitalguard.interfaces.api import main as api_main
    clock = [float(start)]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(alert_mod, "time", fake_time)
    monkeypatch.setattr(api_main, "time", fake_time)
    monkeypatch.setattr(alert_mod, "spot_feed_enabled",
                        lambda: spot_enabled)
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
    return clock, api_main


def test_blind_yes_after_grace_with_triggers_and_no_routed_tick(
        monkeypatch):
    svc = _alert()
    clock, _api_main = _shared_clock(
        monkeypatch, svc._started_mono + 600)
    # First observation, ten minutes in: early warning only. The
    # trigger's age never confirms blindness by itself.
    first = svc.feed_diagnostics()
    assert first["feed_blind"] is None
    assert first["feed_blind_state"] == "early_warning"
    assert first["feed_blind_confirm_remaining_seconds"] == 60.0
    assert "عمى البث: نعم" not in _lines(first)

    clock[0] += 61
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is True
    assert feed["feed_blind_state"] == "confirmed"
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
    from capitalguard.interfaces.api import main as api_main
    from capitalguard.interfaces.api.main import app

    # Fresh blind-confirmation clocks, as in a new process: this
    # fixture's no-tick alert is a first observation, never a
    # confirmed blind feed. Without this pin, an earlier test's
    # leaked _BLIND_FIRST_SEEN (CI #8387) adds alert_feed_blind to
    # failed_checks once the suite outlives the startup grace.
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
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
                           "build_commit", "build_commit_state", "failed_checks"}
    assert detail["failed_checks"] == ["alert_degraded_symbols"]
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


# --- blind verdict clock: reviewer case 2026-12-26 ---------------------------
# One shared first-observation clock behind /ready and /ops_status.
# Trigger age never back-dates it: no face confirms before the 60s
# window completes, and both confirm together afterwards. No old
# state is injected; tests advance one controlled clock.

def test_blind_early_warning_when_trigger_just_added_to_old_process(
        monkeypatch):
    now = time.monotonic()
    clock, api_main = _shared_clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 600,
        _trigger_loaded={("recommendation", 2): (1, "add", now - 5)},
    )
    # Owner face observes first: early warning, full window ahead.
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is None
    assert feed["feed_blind_state"] == "early_warning"
    assert feed["feed_blind_confirm_remaining_seconds"] == 60.0
    text = _lines(feed)
    assert "عمى البث: إنذار مبكر" in text
    assert "ليس عمى مؤكداً بعد" in text
    assert "عمى البث: نعم" not in text
    # /ready at the same instant shares that window: not blind yet,
    # and its mirrored first-seen is the observation, not the
    # trigger stamp five seconds earlier.
    state = [None]
    assert api_main._alert_feed_blind(svc, {}, state=state) is False
    assert state[0] == now

    clock[0] += 61
    feed2 = svc.feed_diagnostics()
    assert feed2["feed_blind"] is True
    assert feed2["feed_blind_state"] == "confirmed"
    assert "عمى مؤكد" in _lines(feed2)
    assert api_main._alert_feed_blind(svc, {}, state=state) is True


def test_blind_first_natural_ready_observation_agrees_with_ops_face(
        monkeypatch):
    # Reviewer case 2026-12-26: process up 10 minutes, no tick ever,
    # trigger present since startup, and the FIRST /ready observation
    # happens only now. No old state is injected: module state starts
    # empty exactly as in a fresh process. /ready must not confirm
    # before its 60s confirmation window completes, the owner face
    # must not already say "confirmed", and both must agree once
    # the shared window completes.
    now = time.monotonic()
    started = now - 600
    clock, api_main = _shared_clock(monkeypatch, now)
    svc = _alert(
        _started_mono=started,
        _trigger_loaded={("recommendation", 2): (1, "rebuild", started)},
    )
    assert api_main._alert_feed_blind(svc, {}) is False
    assert api_main._BLIND_FIRST_SEEN[0] == now
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is None
    assert feed["feed_blind_state"] == "early_warning"
    assert feed["feed_blind_confirm_remaining_seconds"] == 60.0
    assert "عمى البث: نعم" not in _lines(feed)

    clock[0] += 59
    assert api_main._alert_feed_blind(svc, {}) is False
    feed = svc.feed_diagnostics()
    assert feed["feed_blind_state"] == "early_warning"
    assert feed["feed_blind_confirm_remaining_seconds"] == 1.0

    clock[0] += 2
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is True
    assert feed["feed_blind_state"] == "confirmed"
    assert "عمى مؤكد" in _lines(feed)
    assert api_main._alert_feed_blind(svc, {}) is True


def test_blind_per_market_views_share_clock_when_spot_feed_on(
        monkeypatch):
    # With the Spot feed on, /ready judges Futures and Spot apart;
    # the owner face observes those same per-market windows.
    now = time.monotonic()
    clock, api_main = _shared_clock(monkeypatch, now, spot_enabled=True)
    svc = _alert(_started_mono=now - 600)
    futures_state = [None]
    assert api_main._alert_feed_blind(
        svc, {}, market="Futures", state=futures_state) is False
    assert futures_state[0] == now
    feed = svc.feed_diagnostics()
    assert feed["feed_blind_state"] == "early_warning"
    assert api_main._alert_feed_blind(
        svc, {}, market="Spot", state=[None]) is False

    clock[0] += 61
    assert svc.feed_diagnostics()["feed_blind"] is True
    assert api_main._alert_feed_blind(
        svc, {}, market="Futures", state=futures_state) is True
    assert api_main._alert_feed_blind(
        svc, {}, market="Spot", state=[None]) is False


def test_blind_window_clears_on_tick_and_restarts_on_next_silence(
        monkeypatch):
    now = time.monotonic()
    clock, api_main = _shared_clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 600)
    assert svc.feed_diagnostics()["feed_blind_state"] == "early_warning"
    clock[0] += 61
    assert svc.feed_diagnostics()["feed_blind"] is True
    # A routed tick clears the window on both faces.
    svc._symbol_last_tick = {"BTCUSDT:Futures": clock[0]}
    svc._last_tick_at = clock[0]
    assert svc.feed_diagnostics()["feed_blind"] is False
    assert api_main._alert_feed_blind(
        svc, {"BTCUSDT:Futures": 0.0}) is False
    # Silence again is a new first observation, never an instant
    # confirmation from the cleared window.
    svc._symbol_last_tick = {}
    svc._last_tick_at = None
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is None
    assert feed["feed_blind_state"] == "early_warning"
    assert api_main._alert_feed_blind(svc, {}) is False


def test_blind_missing_trigger_stamp_still_uses_shared_clock(
        monkeypatch):
    # The load stamp is informational age only; its absence neither
    # confirms nor blocks confirmation -- the shared observation
    # clock governs, exactly as on /ready.
    now = time.monotonic()
    clock, api_main = _shared_clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 600, _trigger_loaded={})
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is None
    assert feed["feed_blind_state"] == "early_warning"
    assert feed["oldest_trigger_age_seconds"] is None
    assert "عمى البث: نعم" not in _lines(feed)
    clock[0] += 61
    assert svc.feed_diagnostics()["feed_blind"] is True
    assert api_main._alert_feed_blind(svc, {}) is True


# --- extreme pressure: whole face can never exceed 4096 ----------------------

def test_extreme_pressure_monster_numbers_and_lists_stay_under_4096(
        db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import Channel, User
    from capitalguard.infrastructure.observability.handler_failure import (
        last_handler_failure_line,
    )
    owner = User(telegram_user_id=31338, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    for i in range(100):
        db_session.add(Channel(
            analyst_id=owner.id, telegram_channel_id=-9000 - i,
            title=("قناة & طويلة " * 20) + str(i), is_active=True))
    db_session.flush()
    # Provider numbers of monster magnitude.
    monkeypatch.setattr(ops, "provider_usage_summary", lambda session: {
        "scope_batches": 10 ** 4000, "complete": True,
        "provider_calls": 10 ** 4000, "provider_tokens": 10 ** 4000,
        "cost": 1e308, "currency": "USD" * 100,
        "partial": {}, "partial_cost_by_currency": {},
        "unavailable_reason": None})
    at = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)
    symbols = [f"SYM{i:04d}" + "X" * 33 for i in range(2000)]
    assert all(len(s) == 40 for s in symbols[:5])

    def client(market):
        return {
            "market": market, "connected": False, "connected_at": at,
            "last_ws_error": {"error_type": "E" * 40,
                              "http_status": 451, "at": at},
            "desired_symbols": symbols, "verified_symbols": symbols,
            "pending_subscribe": symbols,
            "last_subscription_rejection": {
                "venue_code": 10 ** 5000, "symbols": symbols, "at": at},
            "last_backfill": {
                "outcome": "failure", "symbol": symbols[0],
                "error_type": "E" * 40, "http_status": 451,
                "reason_code": "CONTINUITY", "at": at},
            "backfill_running": symbols,
            "backfill_failures": {s: 10 ** 5000 for s in symbols},
        }

    feed = {
        "watched_keys": [s + ":Futures" for s in symbols],
        "active_trigger_count": 10 ** 5000,
        "degraded_symbols": symbols,
        "feed_blind": True, "feed_blind_state": "confirmed",
        # Per-market blind naming at its longest realistic rendering:
        # one market confirmed, the other still early-warning (the
        # staggered clocks render both clauses -- longer than both
        # confirmed), and no routed tick in either market, so the
        # per-market age line carries its longest form for each.
        "feed_blind_markets": ["Futures"],
        "feed_blind_pending_markets": ["Spot"],
        "last_tick_age_seconds_by_market": {"Futures": None,
                                            "Spot": None},
        "uptime_seconds": 1e308,
        "last_tick_age_seconds": float("inf"),
        "streamer": {"clients": [client("Futures"), client("Spot")]
                     + [client("Futures") for _ in range(48)]},
    }
    page = 1
    while True:
        text = ops.owner_operations_text(
            db_session,
            now=datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc),
            page=page, feed_diagnosis=feed)
        whole = text + "\n" + last_handler_failure_line()
        assert len(text) <= 3750, f"page {page}: {len(text)} chars"
        assert len(whole) < 4096, f"page {page}: {len(whole)} chars"
        # Critical diagnosis layers survive the compression.
        assert "الرموز المراقبة: 2000" in text
        assert "الرموز المتدهورة: 2000" in text
        assert "عمى مؤكد" in text
        # Blind-market naming and per-market tick ages survive the
        # same pressure: confirmed Futures, early-warning Spot, and
        # each market's age named on its own line.
        assert "عمى مؤكد في Futures" in text
        assert "محفزات Futures نشطة بلا أي تيك موجه لها" in text
        assert "إنذار مبكر في Spot لم يكتمل تأكيده بعد" in text
        assert ("عمر آخر تيك موجه لكل سوق: "
                "Futures لا تيك موجه في هذه العملية بعد · "
                "Spot لا تيك موجه في هذه العملية بعد.") in text
        assert "بث Futures: اتصال WS غير متصل" in text
        assert "اشتراك Futures: مرغوبة 2000" in text
        assert "إثبات الاشتراك: غير مثبت" in text
        assert "آخر رفض اشتراك: رمز المنصة" in text
        assert "آخر ملء REST (Futures): فشل" in text
        assert "رمز HTTP 451" in text
        assert "انقطاع استمرارية التسلسل" in text
        assert "أخرى" in text  # capped lists declare their remainder
        assert "…" in text  # monster numbers compressed, declared
        # Invariant: with today's bounded sources the final hard cap
        # is never reached, so it never cuts the red (blind) line --
        # compression above it keeps the whole diagnosis intact.
        assert "حُذف باقي العرض" not in text
        if f"/ops_status {page + 1}" not in text:
            break
        page += 1
        assert page < 60
    assert page > 1  # channels paged under pressure, not dropped


def test_tail_larger_than_budget_omits_channels_declared_never_overflows(
        db_session, monkeypatch):
    # A future/unbounded tail line: compressed tail alone exceeds
    # text_budget-150-260, the exact reviewer floor case. Channel
    # detail must be omitted declared, and the hard cap must hold.
    from capitalguard.infrastructure.observability.handler_failure import (
        last_handler_failure_line,
    )
    monkeypatch.setattr(
        ops, "feed_diagnosis_lines",
        lambda feed, **kwargs: [
            "الرموز المراقبة: 1 (BTCUSDT:Futures) · محفزات نشطة: 1.",
            "عمى البث: نعم — عمى مؤكد.",
            "طبقة تشخيص طويلة " + "x" * 5000])
    text = ops.owner_operations_text(
        db_session,
        now=datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc),
        feed_diagnosis={"watched_keys": ["BTCUSDT:Futures"]})
    whole = text + "\n" + last_handler_failure_line()
    assert len(text) <= 3750
    assert len(whole) < 4096
    assert "حُذفت تفاصيلها من هذه الواجهة" in text  # declared omission
    assert "حذف معلن" in text
    assert "الرموز المراقبة: 1" in text
    assert "عمى مؤكد" in text


# --- blind market named: reviewer case 2026-12-26 ---------------------------
# Per-market confirmation clocks combine into one verdict; the face
# must name WHICH market is blind and show each market's tick age, or
# "no tick at all" sits above the other market's live tick.

def _mixed_market_alert(now, *, dead_market):
    live_market = "Spot" if dead_market == "Futures" else "Futures"
    live_key = f"ETHUSDT:{live_market}"
    return _alert(
        _started_mono=now - 600,
        active_triggers={
            "BTCUSDT:Futures": [{"id": 2, "item_type": "recommendation"}],
            "ETHUSDT:Spot": [{"id": 3, "item_type": "recommendation"}],
        },
        _trigger_loaded={
            ("recommendation", 2): (1, "rebuild", now - 600),
            ("recommendation", 3): (1, "rebuild", now - 600),
        },
        _symbol_last_tick={live_key: now - 3},
        _last_tick_at=now - 3,
    ), live_key, live_market


@pytest.mark.parametrize("dead_market", ["Futures", "Spot"])
def test_blind_face_names_dead_market_beside_live_other_market(
        monkeypatch, dead_market):
    now = time.monotonic()
    clock, _api_main = _shared_clock(monkeypatch, now, spot_enabled=True)
    svc, live_key, live_market = _mixed_market_alert(
        now, dead_market=dead_market)

    # Early warning already names the pending market, never a bare
    # "no tick" above the live market's tick.
    first = svc.feed_diagnostics()
    assert first["feed_blind_state"] == "early_warning"
    assert first["feed_blind_markets"] == []
    assert first["feed_blind_pending_markets"] == [dead_market]
    first_text = _lines(first)
    assert f"إنذار مبكر في {dead_market}" in first_text
    assert f"{live_market} 3 ثانية" in first_text
    assert "بلا أي تيك موجه،" not in first_text

    clock[0] += 61
    svc._symbol_last_tick = {live_key: clock[0] - 2}
    svc._last_tick_at = clock[0] - 2
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is True
    assert feed["feed_blind_state"] == "confirmed"
    assert feed["feed_blind_markets"] == [dead_market]
    assert feed["feed_blind_pending_markets"] == []
    ages = feed["last_tick_age_seconds_by_market"]
    assert ages[dead_market] is None
    assert ages[live_market] == 2.0
    text = _lines(feed)
    assert f"عمى مؤكد في {dead_market}" in text
    assert f"محفزات {dead_market} نشطة بلا أي تيك موجه لها" in text
    assert f"عمر آخر تيك موجه لكل سوق: {dead_market} لا تيك" in text \
        or f"· {dead_market} لا تيك" in text
    assert f"{live_market} 2 ثانية" in text
    # The misleading unscoped claim is gone from the same reading.
    assert "محفزات نشطة بلا أي تيك موجه في هذه العملية" not in text


def test_blind_face_names_both_markets_when_both_dead(monkeypatch):
    now = time.monotonic()
    clock, _api_main = _shared_clock(monkeypatch, now, spot_enabled=True)
    svc = _alert(
        _started_mono=now - 600,
        active_triggers={
            "BTCUSDT:Futures": [{"id": 2, "item_type": "recommendation"}],
            "ETHUSDT:Spot": [{"id": 3, "item_type": "recommendation"}],
        },
        _trigger_loaded={
            ("recommendation", 2): (1, "rebuild", now - 600),
            ("recommendation", 3): (1, "rebuild", now - 600),
        },
    )
    assert svc.feed_diagnostics()["feed_blind_pending_markets"] == [
        "Futures", "Spot"]
    clock[0] += 61
    feed = svc.feed_diagnostics()
    assert feed["feed_blind_markets"] == ["Futures", "Spot"]
    assert feed["last_tick_age_seconds_by_market"] == {
        "Futures": None, "Spot": None}
    text = _lines(feed)
    assert "عمى مؤكد في Futures وSpot" in text
    assert "Futures لا تيك" in text and "Spot لا تيك" in text


def test_ops_status_renders_event_log_writer_error_bounded(db_session):
    # Reviewer HOLD 19633: report() collected last_write_error but
    # feed_diagnosis_lines never read streamer.event_log_shadow, so
    # /ops_status could not show the writer failure it claimed.
    client, _ = _client()
    feed = _feed(client.diagnostics())
    feed["streamer"]["event_log_shadow"] = {
        "enabled": True, "written": 123456, "queued": 7,
        "write_failures": 42, "last_write_error": "ValueError",
        "out_of_order_rejected": 3, "conflicts": 1,
        "overflow_dropped": 2, "retention_blocked": True,
        "degraded_scopes": [f"binance:Futures:SYM{i}USDT"
                             for i in range(30)],
        "chain_problems": {f"scope{i}": ["x"] for i in range(30)},
        "open_gaps": {f"scope{i}": [[1, 2]] for i in range(30)},
    }
    text = ops.owner_operations_text(
        db_session, now=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        feed_diagnosis=feed)
    assert "كاتب سجل الأحداث" in text
    assert "ValueError" in text
    assert "إخفاقات كتابة 42" in text
    assert "مرفوض خارج الترتيب 3" in text
    assert len(text) < 4096
    # A raw/secret-bearing error value never renders verbatim.
    feed["streamer"]["event_log_shadow"]["last_write_error"] = SECRET
    text = "\n".join(ops.feed_diagnosis_lines(feed))
    assert SECRET not in text and "DO-NOT-LEAK" not in text
    assert len(text) < 4096


def test_ops_status_cmd_itself_renders_writer_pending_retained(
        db_session, monkeypatch):
    # Reviewer: cover ops_status_cmd itself, and pending_retained
    # beside queued so "منتظر 0" never hides a retained failed batch.
    from contextlib import contextmanager
    from unittest.mock import AsyncMock

    from capitalguard.infrastructure.db import uow
    from capitalguard.interfaces.telegram import admin_commands, helpers

    # No clients: feed_diagnosis_lines returns early after the writer
    # line; the writer face must survive that early return.
    feed = _feed({})
    feed["streamer"]["clients"] = []
    feed["streamer"]["event_log_shadow"] = {
        "enabled": True, "written": 10, "queued": 0,
        "pending_retained": 5, "write_failures": 3,
        "last_write_error": SECRET, "out_of_order_rejected": 1,
        "conflicts": 0, "overflow_dropped": 0,
        "retention_blocked": False, "degraded_scopes": [],
        "chain_problems": {}, "open_gaps": {},
    }
    alert = SimpleNamespace(
        latest_stream_quote=lambda: None,
        feed_diagnostics=lambda: feed)
    monkeypatch.setattr(admin_commands, "_is_admin", lambda _: True)
    monkeypatch.setattr(
        helpers, "get_service",
        lambda context, name, kind: SimpleNamespace(alert_service=alert))

    @contextmanager
    def _scope():
        yield db_session

    monkeypatch.setattr(uow, "session_scope", _scope)
    reply = AsyncMock()
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=1, type="private"),
        message=SimpleNamespace(reply_html=reply))
    asyncio.run(admin_commands.ops_status_cmd(
        update, SimpleNamespace(args=[])))
    reply.assert_awaited_once()
    text = reply.await_args.args[0]
    assert "كاتب سجل الأحداث" in text
    assert "منتظر 0" in text
    assert "محتجزة بعد فشل 5" in text
    assert "لا مصدر بث مربوط" in text
    assert SECRET not in text and "DO-NOT-LEAK" not in text
    assert "example.invalid" not in text
    assert len(text) < 4096


def test_ops_status_renders_chain_verification_pending_and_progress():
    # Reviewer 19940/2: report() named pending/progress/last
    # completion, but the owner face printed only the problem
    # count, so an unfinished first cycle read as healthy.
    feed = _feed({})
    feed["streamer"]["clients"] = []
    feed["streamer"]["event_log_shadow"] = {
        "enabled": True, "written": 10, "queued": 0,
        "pending_retained": 0, "write_failures": 0,
        "last_write_error": None, "out_of_order_rejected": 0,
        "conflicts": 0, "overflow_dropped": 0,
        "retention_blocked": False, "degraded_scopes": [],
        "chain_problems": {}, "open_gaps": {},
        "chain_verification": {
            "pending": True,
            "through_batch_seq": {"binance:Futures:BTCUSDT": 7},
            "cycle_complete_age_seconds": {
                "binance:Futures:BTCUSDT": None},
            "out_of_order_batches": {"binance:Futures:BTCUSDT": [3]},
        },
    }
    text = _lines(feed)
    assert "تحقق سلسلة سجل الأحداث: جارٍ الآن" in text
    assert "binance:Futures:BTCUSDT حتى دفعة 7" in text
    assert "لم يكتمل تحقق كامل بعد" in text
    assert "دفعات إعادة ملء متأخرة 1" in text
    # Completed cycle: pending clears and the completion age shows.
    verification = feed["streamer"]["event_log_shadow"][
        "chain_verification"]
    verification["pending"] = False
    verification["cycle_complete_age_seconds"] = {
        "binance:Futures:BTCUSDT": 42.0}
    text = _lines(feed)
    assert "لا تحقق جارٍ الآن" in text
    assert "آخر اكتمال قبل 42 ثانية" in text
    # Many scopes stay bounded with a declared remainder.
    verification["through_batch_seq"] = {
        f"binance:Futures:SYM{i}USDT": i for i in range(30)}
    verification["cycle_complete_age_seconds"] = {
        f"binance:Futures:SYM{i}USDT": 5.0 for i in range(30)}
    text = _lines(feed)
    assert "نطاقاً آخر" in text
    assert len(text) < 4096
    # A report without verification data never reads as healthy.
    del feed["streamer"]["event_log_shadow"]["chain_verification"]
    text = _lines(feed)
    assert "لا يُستنتج منه أن السلسلة سليمة" in text


def _shadow_feed(**shadow_overrides):
    feed = _feed({})
    feed["streamer"]["clients"] = []
    shadow = {
        "enabled": True, "written": 10, "queued": 0,
        "pending_retained": 0, "write_failures": 0,
        "last_write_error": None, "out_of_order_rejected": 0,
        "conflicts": 0, "overflow_dropped": 0,
        "retention_blocked": False, "degraded_scopes": [],
        "chain_problems": {}, "open_gaps": {},
        "chain_verification": {
            "pending": False,
            "through_batch_seq": {"binance:Futures:BTCUSDT": 7},
            "cycle_complete_age_seconds": {
                "binance:Futures:BTCUSDT": 42.0},
            "tail_anchored": {"binance:Futures:BTCUSDT": True},
            "out_of_order_batches": {},
        },
    }
    shadow.update(shadow_overrides)
    feed["streamer"]["event_log_shadow"] = shadow
    return feed


def test_ops_status_names_anchor_problem_and_unanchored_tail():
    # Anchor verification 2027-01-01: the owner face showed only
    # "مشاكل سلسلة N", so an anchor problem was indistinguishable
    # from any other chain problem, and no tail-anchored state
    # rendered at all.
    feed = _shadow_feed(chain_problems={
        "binance:Futures:BTCUSDT": [
            "count_mismatch:3", "tail_anchor_missing",
            "unanchored_tail_batch:8"],
    })
    feed["streamer"]["event_log_shadow"]["chain_verification"][
        "tail_anchored"] = {"binance:Futures:BTCUSDT": False}
    feed["evaluation_checkpoints"] = {
        "BTCUSDT:Futures": "tail_anchor_missing",
        "ETHUSDT:Futures": "advanced",
        "SOLUSDT:Futures": "awaiting_batch",
    }
    text = _lines(feed)
    assert "مشاكل سلسلة 1" in text
    assert "مشاكل سلسلة سجل الأحداث مسماة" in text
    assert "مرساة ذيل مفقودة (tail_anchor_missing)" in text
    assert "دفعة ذيل غير مرسوّة (unanchored_tail_batch:8)" in text
    assert "الذيل غير مرسو" in text
    # Blocked checkpoint named by key and reason; healthy keys
    # are not listed as blocked.
    assert "نقاط تقدم التقييم المحجوبة مسماة" in text
    assert "BTCUSDT:Futures: مرساة ذيل مفقودة (tail_anchor_missing)" \
        in text
    assert "ETHUSDT:Futures" not in text.split(
        "نقاط تقدم التقييم المحجوبة مسماة")[1]
    # Anchor problems sort ahead of batch problems under the cap.
    assert text.index("tail_anchor_missing") < text.index(
        "count_mismatch:3")


def test_ops_status_anchor_face_bounds_and_unavailable_states():
    # Many problem scopes / blocked keys stay bounded with declared
    # remainders; malformed codes never render verbatim; missing
    # checkpoint data and unknown anchor state never read as safe.
    feed = _shadow_feed(chain_problems={
        f"binance:Futures:SYM{i}USDT": ["anchor_tampered"] * 9
        for i in range(30)})
    feed["evaluation_checkpoints"] = {
        f"SYM{i}USDT:Futures": "unanchored_tail_batch:5"
        for i in range(30)}
    text = _lines(feed)
    assert "مرساة معدّلة (anchor_tampered)" in text
    assert "نطاقاً آخر (عددها معلن)" in text
    assert "مفتاحاً محجوباً آخر (عددها معلن)" in text
    assert len(text) < 4096
    # Compressed face (name_cap=0): counts declared, names omitted
    # declared -- never a silent drop.
    text = "\n".join(ops.feed_diagnosis_lines(
        feed, name_cap=0, name_budget=0, max_clients=1))
    assert "أسماؤها مختصرة لحد العرض الحالي (عددها معلن)" in text
    assert "anchor_tampered" not in text
    # Malformed problem/outcome values never echo raw text.
    feed = _shadow_feed(chain_problems={
        "binance:Futures:BTCUSDT": [SECRET]})
    feed["evaluation_checkpoints"] = {"BTCUSDT:Futures": SECRET}
    text = _lines(feed)
    assert SECRET not in text and "DO-NOT-LEAK" not in text
    assert "سبب غير مسمّى" in text
    # No checkpoint data / unknown anchor state: declared
    # unavailable, never "nothing blocked" / "anchored".
    feed = _shadow_feed()
    del feed["streamer"]["event_log_shadow"]["chain_verification"][
        "tail_anchored"]
    text = _lines(feed)
    assert "حالة مرساة الذيل غير متاحة بعد" in text
    assert "نقاط تقدم التقييم: غير متاحة" in text
    assert "لا يُستنتج منها غياب حجب" in text
    # Empty / all-healthy checkpoints are distinct declared states.
    feed["evaluation_checkpoints"] = {}
    assert "لا شيء مسجل بعد" in _lines(feed)
    feed["evaluation_checkpoints"] = {"BTCUSDT:Futures": "advanced"}
    assert "المحجوبة: لا شيء (1 مفتاحاً" in _lines(feed)


def test_report_tail_anchored_from_completed_cycle_only(tmp_path):
    # report() carries tail_anchored per scope from the completed
    # verification cycle: None before any cycle, True over an
    # anchored tail, False once the anchor row is gone -- with the
    # anchor problem named in chain_problems either way.
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from capitalguard.application.services.event_log_shadow import (
        EventLogShadowWriter)
    from capitalguard.domain.market_event import event_from_payload
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
        EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventBatchHead, MarketEventLog, MarketEventLogAnchor)
    from capitalguard.infrastructure.db.models.progress_checkpoint import (
        EvidenceManifest, MarketEventReceipt, PathProgressCheckpoint)

    engine = create_engine(f"sqlite:///{tmp_path / 'anchor.sqlite'}")
    # The writer records Received/Persisted progress in the batch
    # transaction (five progress points), so its tables exist here
    # exactly as in production.
    Base.metadata.create_all(
        engine, tables=[EvaluationCheckpoint.__table__,
                        EvaluationIntervalDeposit.__table__,
                        EvaluationResult.__table__,
                        MarketEventLog.__table__,
                        MarketEventBatchHead.__table__,
                        MarketEventLogAnchor.__table__,
                        PathProgressCheckpoint.__table__,
                        MarketEventReceipt.__table__,
                        EvidenceManifest.__table__])
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    writer = EventLogShadowWriter(factory, enabled=True)
    scope = ("binance", "Futures", "BTCUSDT")
    # No completed cycle yet: unknown, never assumed anchored.
    writer._chain_state_for(scope)
    report = writer.report()
    assert report["chain_verification"]["tail_anchored"] == {
        "binance:Futures:BTCUSDT": None}
    writer.write_events([event_from_payload(
        {"symbol": "BTCUSDT", "market": "Futures", "price": 49735.0,
         "venue_ts": 1798670000001, "agg_id": 1, "replay": False},
        market="Futures", receive_time_ms=1)])
    writer.run_chain_verification_once()
    report = writer.report()
    assert report["chain_verification"]["tail_anchored"] == {
        "binance:Futures:BTCUSDT": True}
    assert report["chain_problems"] == {}
    session = factory()
    session.query(MarketEventLogAnchor).delete()
    session.commit()
    session.close()
    writer.run_chain_verification_once()
    report = writer.report()
    assert report["chain_verification"]["tail_anchored"] == {
        "binance:Futures:BTCUSDT": False}
    assert "tail_anchor_missing" in report["chain_problems"][
        "binance:Futures:BTCUSDT"]
