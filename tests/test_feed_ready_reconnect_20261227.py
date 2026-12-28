"""Feed-blind /ready + WS reconnect bounds (2026-12-27 live outage).

Live evidence: Futures WS dropped 14:01:52 Aden and did not return
until 14:33:19, yet /ready was green at 14:26 with a 329s-old tick,
because a disconnect added no degraded symbol and feed-blind was
satisfied by any tick in the process lifetime. The listen loop also
had no attempt counter, no backoff, and no timeout on the setup
window (subscription lock / SUBSCRIBE send / finally emit), and
connected_at was stamped only after setup completed.

These tests pin: /ready reds after a confirmed 60s disconnect or a
stale newest tick with active triggers (never before confirmation,
never without triggers), returns green on reconnect + fresh tick,
the public /ready payload is unchanged, setup stages are bounded,
and attempts/backoff/phase/close_code are recorded.
"""
import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import owner_operations as ops
from capitalguard.infrastructure.market import ws_client as ws_mod
from capitalguard.infrastructure.market.ws_client import BinanceWSClient


# --- helpers ---------------------------------------------------------------

def _alert(**fields):
    from capitalguard.application.services.alert_service import AlertService
    svc = AlertService.__new__(AlertService)
    svc._bg_thread = None
    svc._started_mono = time.monotonic() - 3600
    svc._last_tick_at = None
    svc._symbol_last_tick = {}
    svc._degraded_symbols = set()
    svc._symbol_queues = {}
    svc.active_triggers = {"BTCUSDT:Futures": [
        {"id": 2, "item_type": "recommendation"}]}
    svc._trigger_loaded = {("recommendation", 2): (
        1, "rebuild", time.monotonic() - 3600)}
    svc.streamer = None
    for key, value in fields.items():
        setattr(svc, key, value)
    return svc


def _streamer(*, connected, disconnected_since=None):
    client = SimpleNamespace(
        connected=connected,
        disconnected_since_mono=disconnected_since)
    return SimpleNamespace(client=client, spot_client=None)


def _clock(monkeypatch, start):
    from capitalguard.application.services import alert_service as alert_mod
    from capitalguard.interfaces.api import main as api_main
    clock = [float(start)]
    fake_time = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(alert_mod, "time", fake_time)
    monkeypatch.setattr(api_main, "time", fake_time)
    monkeypatch.setattr(alert_mod, "spot_feed_enabled", lambda: False)
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
    return clock, api_main


# --- stale tick ------------------------------------------------------------

def test_stale_tick_confirms_after_bound_plus_60(monkeypatch):
    now = time.monotonic()
    clock, api_main = _clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 3600)
    # Newest tick 150s old: crossed the 120s stale bound 30s ago,
    # so 30s of confirmation remain -- not red yet.
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 150.0},
                                 now=now)
    assert obs["state"] == "early_warning"
    assert obs["reason"] == "stale_tick"
    assert obs["confirm_remaining_seconds"] == 30.0
    assert api_main._alert_feed_blind(
        svc, {"BTCUSDT:Futures": 150.0}, market="Futures") is False
    clock[0] += 31
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 181.0},
                                 now=clock[0])
    assert obs["blind"] is True and obs["reason"] == "stale_tick"
    assert api_main._alert_feed_blind(
        svc, {"BTCUSDT:Futures": 181.0}, market="Futures") is True


def test_stale_tick_first_observation_after_long_silence_confirms(
        monkeypatch):
    # The live case: tick 329s old at first look. The silence
    # duration is proven by the tick age itself, so no extra 60s
    # of somebody watching is owed.
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 3600)
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 329.0},
                                 now=now)
    assert obs["blind"] is True and obs["reason"] == "stale_tick"


def test_fresh_tick_or_no_triggers_never_blind(monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 3600)
    # Inside the stale bound: healthy however old the process is.
    assert svc.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 119.0}, now=now)["state"] == "no"
    # No active triggers: a stale tick alone never reds /ready.
    idle = _alert(_started_mono=now - 3600, active_triggers={})
    assert idle.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 9999.0}, now=now)["state"] == "no"
    assert idle.observe_feed_blind(
        None, {}, now=now)["state"] == "no"


def test_fresh_tick_clears_stale_window(monkeypatch):
    now = time.monotonic()
    clock, _api = _clock(monkeypatch, now)
    svc = _alert(_started_mono=now - 3600)
    assert svc.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 329.0}, now=now)["blind"] is True
    # Recovery: a fresh routed tick clears the verdict at once
    # (resync degradation, when present, still gates /ready itself).
    assert svc.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 1.0}, now=now)["state"] == "no"
    # A later silence is a new episode, judged on its own duration.
    clock[0] += 150
    obs = svc.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 150.0}, now=clock[0])
    assert obs["state"] == "early_warning"
    assert obs["confirm_remaining_seconds"] == 30.0


# --- disconnect ------------------------------------------------------------

def test_disconnect_confirms_60s_after_episode_start(monkeypatch):
    now = time.monotonic()
    clock, api_main = _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 30))
    # Fresh-ish tick history does not mask a down socket, but a
    # transient drop inside 60s never confirms.
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 35.0},
                                 now=now)
    assert obs["state"] == "early_warning"
    assert obs["reason"] == "disconnected"
    assert obs["confirm_remaining_seconds"] == 30.0
    assert api_main._alert_feed_blind(
        svc, {"BTCUSDT:Futures": 35.0}, market="Futures") is False
    clock[0] += 31
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 66.0},
                                 now=clock[0])
    assert obs["blind"] is True and obs["reason"] == "disconnected"
    assert api_main._alert_feed_blind(
        svc, {"BTCUSDT:Futures": 66.0}, market="Futures") is True


def test_long_unobserved_disconnect_confirms_at_first_look(monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 24 * 60))
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 329.0},
                                 now=now)
    assert obs["blind"] is True and obs["reason"] == "disconnected"


def test_disconnect_without_triggers_or_recovered_never_blind(
        monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    idle = _alert(
        _started_mono=now - 3600, active_triggers={},
        streamer=_streamer(connected=False,
                           disconnected_since=now - 3600))
    assert idle.observe_feed_blind(
        "Futures", {}, now=now)["state"] == "no"
    # Reconnected with a fresh tick: green again.
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=True))
    assert svc.observe_feed_blind(
        "Futures", {"BTCUSDT:Futures": 2.0}, now=now)["state"] == "no"


def test_disconnect_inside_startup_grace_undecided(monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 60,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 60))
    assert svc.observe_feed_blind(
        "Futures", {}, now=now)["state"] == "undecided"


def test_owner_face_names_disconnect_not_no_tick(monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        _symbol_last_tick={"BTCUSDT:Futures": now - 329},
        _last_tick_at=now - 329,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 24 * 60))
    feed = svc.feed_diagnostics()
    assert feed["feed_blind"] is True
    assert feed["feed_blind_reasons"] == {"Futures": "disconnected"}
    text = "\n".join(ops.feed_diagnosis_lines(feed))
    assert "محفزات Futures نشطة وبث Futures منقطع" in text
    assert "بلا أي تيك موجه لها" not in text


def test_stale_bound_mirrors_ready_constant():
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.interfaces.api import main as api_main
    assert AlertService._FEED_STALE_TICK_SECONDS == \
        api_main.FEED_STALE_TICK_SECONDS


# --- /ready integration ----------------------------------------------------

def _ready_app(monkeypatch, svc):
    from capitalguard.interfaces.api import main as api_main
    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 329.0
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 329.0}
    alert.degraded_symbols.return_value = []
    alert.scalar_spot_trigger_count.return_value = 0
    alert.other_spot_trigger_count.return_value = 0
    alert.scalar_spot_reconciliation_held_count.return_value = 0
    alert.other_spot_cutover_held_count.return_value = 0
    # The real shared observer judges; everything else is healthy.
    alert.observe_feed_blind.side_effect = svc.observe_feed_blind
    for attr, value in {"ready": True, "ptb_app": MagicMock(),
                        "services": {"alert_service": alert},
                        "runtime_status": "ready",
                        "degraded_tasks": set()}.items():
        monkeypatch.setattr(api_main.app.state, attr, value,
                            raising=False)
    monkeypatch.delenv("ALERT_SPOT_FEED_ENABLED", raising=False)
    return api_main, alert


def test_ready_reds_on_confirmed_disconnect_and_recovers(monkeypatch):
    now = time.monotonic()
    clock, _api = _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 24 * 60))
    api_main, alert = _ready_app(monkeypatch, svc)
    ready, detail = api_main._readiness_detail()
    assert ready is False
    assert detail["checks"]["alert_feed_blind"] is True
    # Public summary adds only the failed check names (no values leak).
    with pytest.raises(Exception) as excinfo:
        api_main.readiness_check()
    summary = excinfo.value.detail
    assert set(summary) == {"status", "ai_service",
                            "ptb_persistence_backend", "build_commit",
                            "build_commit_state", "failed_checks"}
    assert summary["failed_checks"] == ["alert_feed_blind"]
    assert summary["status"] == "not_ready"
    # Recovery: socket back + fresh tick -> green again (no
    # degraded/resync symbols in this reading).
    svc.streamer = _streamer(connected=True)
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 1.0}
    alert.last_tick_age_seconds.return_value = 1.0
    ready, detail = api_main._readiness_detail()
    assert ready is True
    assert detail["checks"]["alert_feed_blind"] is False


def test_ready_green_before_disconnect_confirmation(monkeypatch):
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=False,
                           disconnected_since=now - 30))
    api_main, alert = _ready_app(monkeypatch, svc)
    alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 35.0}
    ready, _detail = api_main._readiness_detail()
    assert ready is True


# --- WS reconnect machinery ------------------------------------------------

class _FakeClosed(Exception):
    def __init__(self, code=1006):
        super().__init__("closed")
        self.code = code


class _FakeWS:
    def __init__(self, *, hang_send=False, recv_exc=None):
        self.hang_send = hang_send
        self.recv_exc = recv_exc
        self.sent = []

    async def send(self, message):
        if self.hang_send:
            await asyncio.sleep(3600)
        self.sent.append(message)

    async def recv(self):
        if self.recv_exc is not None:
            raise self.recv_exc
        await asyncio.sleep(3600)


class _FakeConnect:
    """websockets.connect stand-in: each call pops the next script
    item -- an exception to raise at handshake, or a _FakeWS."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.script.pop(0) if self.script else _FakeWS()

        class _CM:
            async def __aenter__(self_inner):
                if isinstance(item, BaseException):
                    raise item
                return item

            async def __aexit__(self_inner, *exc):
                return False

        return _CM()


def _client(**fields):
    client = BinanceWSClient()
    client.handler = MagicMock(side_effect=lambda payload: asyncio.sleep(0))
    for key, value in fields.items():
        setattr(client, key, value)
    return client


async def _run_until(client, predicate, timeout=5.0):
    client._running = True
    task = asyncio.create_task(client._listen_loop())
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return predicate()
    finally:
        client._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def test_reconnect_delay_backoff_and_cap():
    for attempt, low in ((1, 5.0), (2, 10.0), (3, 20.0), (4, 40.0)):
        for _ in range(20):
            delay = BinanceWSClient._reconnect_delay(attempt)
            assert low <= delay <= min(60.0, low * 1.25)
    for attempt in (5, 6, 20, 100):
        for _ in range(20):
            assert BinanceWSClient._reconnect_delay(attempt) == 60.0


def test_handshake_failures_count_attempts_and_log_phase_close_code(
        monkeypatch, caplog):
    fake = _FakeConnect([_FakeClosed(1006)] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    monkeypatch.setattr(
        ws_mod.websockets.exceptions, "ConnectionClosed", _FakeClosed)
    client = _client()
    client._reconnect_delay = lambda attempt: 0.01
    with caplog.at_level(logging.WARNING, logger=ws_mod.log.name):
        ok = asyncio.run(_run_until(
            client, lambda: client._reconnect_attempts >= 3))
    assert ok
    diag = client.diagnostics()
    assert diag["reconnect_attempts"] >= 3
    assert diag["last_ws_error"]["phase"] == "handshake"
    assert diag["last_ws_error"]["close_code"] == 1006
    assert diag["connected_at"] is None  # handshake never completed
    assert diag["disconnected_seconds"] is not None
    text = caplog.text
    assert "phase=handshake" in text and "close_code=1006" in text
    assert "attempt=1" in text and "attempt=3" in text
    # Explicit open/close timeouts reach the connect call.
    _url, kwargs = fake.calls[0]
    assert kwargs["open_timeout"] == BinanceWSClient._WS_OPEN_TIMEOUT
    assert kwargs["close_timeout"] == BinanceWSClient._WS_CLOSE_TIMEOUT


def test_setup_send_hang_is_bounded_and_named_subscribe(
        monkeypatch, caplog):
    # Socket opens, SUBSCRIBE send hangs: the setup ceiling kills
    # the attempt, connected_at already proves the handshake, and
    # the failure phase is subscribe -- the 14:08 live shape.
    fake = _FakeConnect([_FakeWS(hang_send=True)] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    client = _client(current_symbols={"btcusdt"})
    client._SETUP_TIMEOUT = 0.05
    client._reconnect_delay = lambda attempt: 0.01
    with caplog.at_level(logging.ERROR, logger=ws_mod.log.name):
        ok = asyncio.run(_run_until(
            client, lambda: client._reconnect_attempts >= 2))
    assert ok
    diag = client.diagnostics()
    assert diag["last_ws_error"]["phase"] == "subscribe"
    assert diag["last_ws_error"]["error_type"] in (
        "TimeoutError", "CancelledError")
    assert diag["connected_at"] is not None
    assert diag["connected"] is False
    assert "phase=subscribe" in caplog.text


def test_setup_lock_hang_is_bounded(monkeypatch):
    fake = _FakeConnect([_FakeWS()] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    client = _client(current_symbols={"btcusdt"})
    client._SETUP_TIMEOUT = 0.05
    client._reconnect_delay = lambda attempt: 0.01

    async def scenario():
        await client._subscription_lock.acquire()
        try:
            return await _run_until(
                client, lambda: client._reconnect_attempts >= 2)
        finally:
            client._subscription_lock.release()

    assert asyncio.run(scenario())
    assert client.diagnostics()["last_ws_error"]["phase"] == "subscribe"


def test_finally_emit_hang_is_bounded(monkeypatch, caplog):
    # Live socket drops; the plan_connection_lost emit hangs behind
    # a full queue. The emit ceiling lets the loop retry anyway.
    monkeypatch.setattr(
        ws_mod.websockets.exceptions, "ConnectionClosed", _FakeClosed)
    fake = _FakeConnect(
        [_FakeWS(recv_exc=_FakeClosed(1011))] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    client = _client(current_symbols={"btcusdt"})
    client._plan_watch_symbols = frozenset({"btcusdt"})
    client._EMIT_TIMEOUT = 0.05
    client._reconnect_delay = lambda attempt: 0.01

    async def hanging_handler(payload):
        await asyncio.sleep(3600)

    client.handler = hanging_handler
    with caplog.at_level(logging.WARNING, logger=ws_mod.log.name):
        ok = asyncio.run(_run_until(
            client, lambda: len(fake.calls) >= 2))
    assert ok  # second attempt started despite the hung emit
    assert "plan_connection_lost emit" in caplog.text
    assert client.diagnostics()["last_ws_error"]["phase"] == "recv"
    assert client.diagnostics()["last_ws_error"]["close_code"] == 1011


def test_attempt_counter_resets_after_healthy_socket(monkeypatch):
    monkeypatch.setattr(
        ws_mod.websockets.exceptions, "ConnectionClosed", _FakeClosed)
    # Two handshake failures, then a socket that completes setup
    # and drops in recv: that drop is attempt 1 of a new episode.
    fake = _FakeConnect([
        _FakeClosed(1006), _FakeClosed(1006),
        _FakeWS(recv_exc=_FakeClosed(1000)),
        _FakeWS(recv_exc=_FakeClosed(1000)),
    ] * 3)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    client = _client()
    client._reconnect_delay = lambda attempt: 0.01
    seen = []

    async def scenario():
        client._running = True
        task = asyncio.create_task(client._listen_loop())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and len(fake.calls) < 4:
                seen.append(client._reconnect_attempts)
                await asyncio.sleep(0.005)
        finally:
            client._running = False
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(scenario())
    assert len(fake.calls) >= 4
    assert max(seen) >= 2  # counted up during handshake failures
    # After the healthy socket's drop the counter restarted at 1,
    # never continuing 3, 4, ... from the handshake episode.
    assert client._reconnect_attempts <= 2


def test_disconnect_without_stamp_still_judges_stale_tick(monkeypatch):
    # A stampless disconnect (stand-in / lost episode stamp) must
    # not mask tick silence that is already proven: the stale
    # crossing start governs confirmation.
    now = time.monotonic()
    _clock(monkeypatch, now)
    svc = _alert(
        _started_mono=now - 3600,
        streamer=_streamer(connected=False, disconnected_since=None))
    obs = svc.observe_feed_blind("Futures", {"BTCUSDT:Futures": 329.0},
                                 now=now)
    assert obs["blind"] is True and obs["reason"] == "disconnected"


def test_setup_failure_loop_keeps_original_disconnect_stamp(
        monkeypatch):
    # Handshake succeeds, setup hangs, retry: the disconnect
    # episode start must survive every retry, or readiness's 60s
    # confirmation restarts forever and /ready stays green through
    # a permanent setup-failure loop.
    fake = _FakeConnect([_FakeWS(hang_send=True)] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    client = _client(current_symbols={"btcusdt"})
    client._SETUP_TIMEOUT = 0.05
    client._reconnect_delay = lambda attempt: 0.01
    episode_start = time.monotonic() - 3600
    client._disconnected_since_mono = episode_start
    ok = asyncio.run(_run_until(
        client, lambda: client._reconnect_attempts >= 3))
    assert ok
    assert client.disconnected_since_mono == episode_start
    assert client.diagnostics()["disconnected_seconds"] >= 3600


def test_finally_emit_ceiling_is_total_not_per_symbol(
        monkeypatch, caplog):
    # Four watched plan symbols behind a hung emit: one 0.2s
    # ceiling total lets the loop retry, not 4 x 0.2s.
    monkeypatch.setattr(
        ws_mod.websockets.exceptions, "ConnectionClosed", _FakeClosed)
    fake = _FakeConnect(
        [_FakeWS(recv_exc=_FakeClosed(1011))] * 10)
    monkeypatch.setattr(ws_mod.websockets, "connect", fake)
    symbols = {"btcusdt", "ethusdt", "solusdt", "xrpusdt"}
    client = _client(current_symbols=set(symbols))
    client._plan_watch_symbols = frozenset(symbols)
    client._EMIT_TIMEOUT = 0.2
    client._reconnect_delay = lambda attempt: 0.01

    async def hanging_handler(payload):
        await asyncio.sleep(3600)

    client.handler = hanging_handler
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=ws_mod.log.name):
        ok = asyncio.run(_run_until(
            client, lambda: len(fake.calls) >= 2, timeout=3.0))
    elapsed = time.monotonic() - started
    assert ok
    assert elapsed < 0.55, elapsed
    assert "skipped past" in caplog.text


def test_ws_client_import_binds_websockets_exceptions_in_fresh_process():
    # CI #8298: websockets 12.0 does not bind its exceptions
    # submodule on a plain `import websockets`, so the listen
    # loop's `except websockets.exceptions.ConnectionClosed`
    # raised AttributeError whenever no earlier import in the
    # process had loaded the submodule -- order-sensitive in CI
    # and fatal to the loop in production (an AttributeError
    # while matching an except clause bypasses the generic
    # handler too). Only a fresh interpreter proves ws_client
    # binds it itself; in this process it may already be loaded.
    src = Path(ws_mod.__file__).resolve().parents[3]
    env = dict(os.environ, PYTHONPATH=str(src))
    proc = subprocess.run(
        [sys.executable, "-c",
         "from capitalguard.infrastructure.market import ws_client;"
         "assert ws_client.websockets.exceptions.ConnectionClosed"],
        env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
