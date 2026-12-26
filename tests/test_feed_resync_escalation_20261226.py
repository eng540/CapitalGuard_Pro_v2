"""Bounded honest escalation for a resync that never completes (2026-12-26).

Live evidence: /ready 503 repeatedly while /health stayed 200 and the bot
answered; /ops_status named BTCUSDT degraded with evaluation suspended,
the last REST backfill failed with ConnectTimeout and another in flight,
while SOLUSDT ticks kept arriving. The diagnosed cycle (gap/reconnect ->
resync_start -> immediate degradation, live ticks buffered, REST backfill
failing to close continuity, 10s x3 retries then a 60s cooldown and a
fresh budget) had no total cap and no escalation: no exit but the cause
vanishing or a restart.

The constitution's gap rule governs the fix: recover the sequence
immediately and record it in order, or record the gap as unrecovered --
never invent a recovery. After a declared total cap (two exhausted
budgets = 6 failed attempts, or a 300s episode with one budget failed)
the gap is recorded unrecovered (symbol, market, watermark, observed
head, time, last failure type), the watermark resets to the newest live
agg id actually seen, in-gap ticks are dropped unevaluated, degradation
clears, and live evaluation resumes from the next tick only.

Tests drive the normal path (live ticks through _route_tick, injected
REST getter only -- the client's own test hook) with the retry/cooldown
constants shrunk on the instance, the same pattern the existing retry
tests use. No stale state is injected.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from capitalguard.application.services import owner_operations as ops
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.market.ws_client import (
    BinanceSpotWSClient, BinanceWSClient)

pytestmark = pytest.mark.asyncio


class _Collector:
    def __init__(self):
        self.payloads = []

    async def __call__(self, payload):
        self.payloads.append(payload)

    def controls(self):
        return [p for p in self.payloads if "control" in p]

    def ticks(self):
        return [p for p in self.payloads if "agg_id" in p]


def _tick(symbol="BTCUSDT", price=100.0, agg_id=1, venue_ts=1000):
    return {"symbol": symbol, "price": price, "venue_ts": venue_ts,
            "agg_id": agg_id}


def _fast_client(cls=BinanceWSClient, rest_get=None):
    client = cls(rest_get=rest_get)
    client._BACKFILL_RETRY_SECONDS = 0.01
    client._BACKFILL_EXHAUSTED_COOLDOWN = 0.01
    seen = _Collector()
    client.handler = seen
    return client, seen


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_repeated_connect_timeout_escalates_once_and_resumes_live():
    """ConnectTimeout on every backfill attempt: after two exhausted
    budgets (6 attempts) exactly one escalation declares the gap
    unrecovered, degradation clears, no in-gap tick was ever emitted,
    a tick inside the gap stays dropped, and the next live tick after
    the observed head passes and evaluates as live."""
    calls = {"n": 0}

    async def failing_rest(symbol, from_id, limit):
        calls["n"] += 1
        raise httpx.ConnectTimeout("connect timed out")

    client, seen = _fast_client(rest_get=failing_rest)
    try:
        await client._route_tick(_tick(agg_id=10))          # live, watermark 10
        await client._route_tick(_tick(agg_id=12))          # gap: 11 missing
        # Live ticks keep arriving while backfill keeps failing; each is
        # buffered/observed, none may be emitted inside the gap.
        head = 12
        escalated = False
        for _ in range(200):
            await asyncio.sleep(0.02)
            if any(p.get("control") == "resync_gap_unrecovered"
                   for p in seen.controls()):
                escalated = True
                break
            head += 1
            await client._route_tick(_tick(agg_id=head))
        assert escalated, "escalation never fired"
        # Let any stray retry fire: escalation must happen exactly once
        # and no further backfill attempt may follow it.
        calls_at_escalation = calls["n"]
        await asyncio.sleep(0.15)
        assert calls["n"] == calls_at_escalation == 6
        gaps = [p for p in seen.controls()
                if p.get("control") == "resync_gap_unrecovered"]
        assert len(gaps) == 1
        assert not any(p.get("control") == "resync_done"
                       for p in seen.controls())  # no invented recovery
        assert "BTCUSDT" not in client._degraded
        assert client.is_degraded("BTCUSDT") is False

        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["symbol"] == "BTCUSDT"
        assert record["market"] == "Futures"
        assert record["watermark_agg_id"] == 10
        assert record["observed_head_agg_id"] >= 12
        assert record["attempts"] == 6
        assert record["error_type"] == "ConnectTimeout"
        assert isinstance(record["at"], datetime)
        assert record["at"].utcoffset() is not None
        # The control the consumer receives carries the same facts.
        assert gaps[0]["watermark_agg_id"] == 10
        assert gaps[0]["observed_head_agg_id"] == record["observed_head_agg_id"]
        assert gaps[0]["error_type"] == "ConnectTimeout"

        # Nothing inside the gap was emitted: only the pre-gap live tick.
        assert [p["agg_id"] for p in seen.ticks()] == [10]
        observed_head = record["observed_head_agg_id"]
        assert client._last_agg_id["BTCUSDT"] == observed_head

        # A tick inside the declared gap is dropped, never evaluated
        # retroactively; the next live tick after the head passes live.
        await client._route_tick(_tick(agg_id=observed_head))       # in-gap
        await client._route_tick(_tick(agg_id=observed_head - 1))   # in-gap
        assert [p["agg_id"] for p in seen.ticks()] == [10]
        await client._route_tick(_tick(price=101.0,
                                       agg_id=observed_head + 1))
        live = seen.ticks()[-1]
        assert live["agg_id"] == observed_head + 1
        assert live["replay"] is False
        assert client._last_agg_id["BTCUSDT"] == observed_head + 1
    finally:
        await client.stop()


async def test_success_before_cap_never_escalates_and_records_no_gap():
    """Two failed attempts, then the fill succeeds inside the cap:
    verified resync_done as before, no escalation, no gap record, and
    the episode failure count is cleared for the next episode."""
    # The successful fill must cover through the observed head (13):
    # the buffered live tick is dropped by the first failure, and the
    # observed-head gate rightly refuses a resync_done short of it.
    responses = [
        httpx.ConnectTimeout("connect timed out"),
        httpx.ConnectTimeout("connect timed out"),
        [{"a": 11, "p": "101", "T": 1001}, {"a": 12, "p": "102", "T": 1002},
         {"a": 13, "p": "103", "T": 1003}],
    ]
    calls = {"n": 0}

    async def rest(symbol, from_id, limit):
        calls["n"] += 1
        r = responses[min(calls["n"] - 1, len(responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    client, seen = _fast_client(rest_get=rest)
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(price=103.0, agg_id=13))
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_done"
                        for p in seen.controls()))
        await asyncio.sleep(0.1)  # no late escalation may follow success
        assert not any(p.get("control") == "resync_gap_unrecovered"
                       for p in seen.controls())
        assert client.diagnostics()["last_unrecovered_gap"] is None
        assert "BTCUSDT" not in client._degraded
        assert client._last_agg_id["BTCUSDT"] == 13
        assert client.diagnostics()["resync_total_failures"] == {}
        kinds = [("ctl" if "control" in p else
                  ("replay" if p["replay"] else "live"),
                  p.get("control") or p["agg_id"]) for p in seen.payloads]
        assert kinds == [("live", 10), ("ctl", "resync_start"),
                         ("ctl", "resync_start"), ("ctl", "resync_start"),
                         ("replay", 11), ("replay", 12), ("replay", 13),
                         ("ctl", "resync_done")]
    finally:
        await client.stop()


async def test_episode_age_cap_escalates_after_one_failed_budget():
    """Slow attempts: once the episode is older than the age bound and
    one full budget (3 attempts) has failed, escalation fires without
    waiting for a second budget. The bound is shrunk on the instance,
    like the retry constants, to stand in for elapsed episode time."""
    calls = {"n": 0}

    async def failing_rest(symbol, from_id, limit):
        calls["n"] += 1
        raise httpx.ConnectTimeout("connect timed out")

    client, seen = _fast_client(rest_get=failing_rest)
    client._BACKFILL_ESCALATION_MAX_SECONDS = 0.0  # episode already old
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=12))
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_gap_unrecovered"
                        for p in seen.controls()))
        await asyncio.sleep(0.1)
        assert calls["n"] == BinanceWSClient._BACKFILL_MAX_FAILURES
        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["attempts"] == BinanceWSClient._BACKFILL_MAX_FAILURES
        assert "BTCUSDT" not in client._degraded
    finally:
        await client.stop()


async def test_spot_and_futures_episodes_are_independent():
    """The same symbol degrading on both markets: Futures exhausts its
    cap and escalates; Spot (its backfill still within budget) stays
    degraded and untouched, and vice versa the Futures record names
    Futures only."""
    async def failing_rest(symbol, from_id, limit):
        raise httpx.ConnectTimeout("connect timed out")

    futures, fut_seen = _fast_client(BinanceWSClient, failing_rest)
    spot, spot_seen = _fast_client(BinanceSpotWSClient, failing_rest)
    # Spot retries stay inside its first budget for this test's span.
    spot._BACKFILL_RETRY_SECONDS = 3600
    try:
        for client in (futures, spot):
            await client._route_tick(_tick(agg_id=10))
            await client._route_tick(_tick(agg_id=12))
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_gap_unrecovered"
                        for p in fut_seen.controls()))
        assert "BTCUSDT" not in futures._degraded
        assert futures.diagnostics()["last_unrecovered_gap"]["market"] == "Futures"
        # Spot: still degraded, no escalation, no gap record, and its
        # payloads carry the Spot market label as before.
        assert "BTCUSDT" in spot._degraded
        assert spot.diagnostics()["last_unrecovered_gap"] is None
        assert not any(p.get("control") == "resync_gap_unrecovered"
                       for p in spot_seen.controls())
        assert all(p.get("market") == "Spot" for p in spot_seen.payloads)
        # Futures resumes live; Spot's watermark did not move.
        head = futures.diagnostics()["last_unrecovered_gap"]["observed_head_agg_id"]
        await futures._route_tick(_tick(agg_id=head + 1))
        assert fut_seen.ticks()[-1]["agg_id"] == head + 1
        assert spot._last_agg_id["BTCUSDT"] == 10
    finally:
        await futures.stop()
        await spot.stop()


# --- consumer: degradation clears in FIFO, evaluation resumes live ---------

class _Life:
    async def close_recommendation_async(self, **kw):
        return None


class _FakeCache:
    def __init__(self):
        self.values = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ttl=None):
        self.values[key] = value


def _svc():
    svc = AlertService(_Life(), None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc.core_eval_calls = []
    svc._evaluate_core_triggers = AsyncMock(
        side_effect=lambda *a, **k: svc.core_eval_calls.append(a) or [])
    return svc


def _trig():
    return {"id": 1, "item_type": "recommendation", "user_id": "111",
            "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
            "stop_loss": Decimal("95"),
            "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
            "asset": "BTCUSDT", "market": "Futures",
            "processed_events": {"ACTIVATED"},
            "profit_stop_mode": "NONE", "profit_stop_active": False}


async def _run_router(svc, payloads, key="BTCUSDT:Futures"):
    task = asyncio.ensure_future(svc._route_ticks())
    for p in payloads:
        await svc.price_queue.put(p)
    await asyncio.wait_for(svc.price_queue.join(), 5)
    if key in svc._symbol_queues:
        await asyncio.wait_for(svc._symbol_queues[key].join(), 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_gap_unrecovered_clears_degradation_and_resumes_evaluation(monkeypatch):
    """Through the real router/worker FIFO: resync_start suspends
    evaluation; resync_gap_unrecovered (not resync_done) clears the
    degraded set -- so /ready can go green -- and the next live tick
    evaluates. The tick queued inside the gap stays unevaluated."""
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig()]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    tick = {"symbol": "BTCUSDT", "market": "Futures",
            "low": 99, "high": 99, "close": 99}
    await _run_router(svc, [
        dict(tick),  # creates the worker; evaluated
        {"control": "resync_start", "symbol": "BTCUSDT",
         "gap_started_mono": 1.0},
        dict(tick),  # inside the gap: suspended, never evaluated
    ])
    assert svc.degraded_symbols() == ["BTCUSDT"]
    assert len(svc.core_eval_calls) == 1

    await _run_router(svc, [
        {"control": "resync_gap_unrecovered", "symbol": "BTCUSDT",
         "watermark_agg_id": 10, "observed_head_agg_id": 25,
         "attempts": 6, "error_type": "ConnectTimeout"},
        dict(tick),  # first live tick after the gap: evaluates
    ])
    assert svc.degraded_symbols() == []
    assert svc.streamer.replay_snapshot == {}
    assert len(svc.core_eval_calls) == 2


# --- owner face: gap named, 4096 bound under pressure -----------------------

def _gap_client_diag(market="Futures"):
    at = datetime(2026, 12, 26, 18, 55, tzinfo=timezone.utc)
    return {
        "market": market, "connected": True, "connected_at": at,
        "last_ws_error": None,
        "desired_symbols": ["BTCUSDT"], "verified_symbols": ["BTCUSDT"],
        "pending_subscribe": [], "last_subscription_rejection": None,
        "degraded_symbols": [], "backfill_running": [],
        "backfill_failures": {},
        "last_backfill": {"outcome": "failure", "symbol": "BTCUSDT",
                          "error_type": "ConnectTimeout", "at": at},
        "last_unrecovered_gap": {
            "symbol": "BTCUSDT", "market": market,
            "watermark_agg_id": 10, "observed_head_agg_id": 25,
            "attempts": 6, "error_type": "ConnectTimeout", "at": at},
    }


async def test_owner_face_names_last_unrecovered_gap():
    feed = {
        "watched_keys": ["BTCUSDT:Futures"], "active_trigger_count": 1,
        "degraded_symbols": [], "feed_blind": False,
        "uptime_seconds": 600.0, "last_tick_age_seconds": 3.0,
        "streamer": {"clients": [_gap_client_diag()]},
    }
    text = "\n".join(ops.feed_diagnosis_lines(feed))
    assert "آخر فجوة بث غير مستردة (Futures): BTCUSDT" in text
    assert "أُعلنت غير مستردة 2026-12-26 21:55:00 بتوقيت عدن" in text
    assert "السبب ConnectTimeout" in text
    assert "دون تقييم رجعي داخل الفجوة" in text
    assert "الرموز المتدهورة: لا شيء." in text


async def test_owner_face_with_gap_line_stays_under_4096_under_pressure(db_session):
    """Extreme pressure (many long-named symbols, both markets, monster
    counts) plus a gap record on every client: the whole face stays
    inside the existing 3750 budget / 4096 Telegram limit and the gap
    line survives compression."""
    from capitalguard.infrastructure.db.models import Channel, User
    from capitalguard.infrastructure.observability.handler_failure import (
        last_handler_failure_line)
    owner = User(telegram_user_id=31339, user_type="ANALYST", is_active=True)
    db_session.add(owner)
    db_session.flush()
    for i in range(30):
        db_session.add(Channel(
            analyst_id=owner.id, telegram_channel_id=-9100 - i,
            title=("قناة & طويلة " * 20) + str(i), is_active=True))
    db_session.flush()
    at = datetime(2026, 12, 26, 18, 55, tzinfo=timezone.utc)
    symbols = [f"SYM{i:04d}" + "X" * 33 for i in range(500)]

    def client(market):
        diag = _gap_client_diag(market)
        diag.update({
            "connected": False,
            "last_ws_error": {"error_type": "E" * 40,
                              "http_status": 451, "at": at},
            "desired_symbols": symbols, "verified_symbols": symbols,
            "pending_subscribe": symbols,
            "last_subscription_rejection": {
                "venue_code": 10 ** 5000, "symbols": symbols, "at": at},
            "backfill_running": symbols,
            "backfill_failures": {s: 10 ** 5000 for s in symbols},
        })
        return diag

    feed = {
        "watched_keys": [s + ":Futures" for s in symbols],
        "active_trigger_count": 10 ** 5000,
        "degraded_symbols": symbols,
        "feed_blind": True, "feed_blind_state": "confirmed",
        "feed_blind_markets": ["Futures"],
        "feed_blind_pending_markets": ["Spot"],
        "last_tick_age_seconds_by_market": {"Futures": None, "Spot": None},
        "uptime_seconds": 1e308,
        "last_tick_age_seconds": float("inf"),
        "streamer": {"clients": [client("Futures"), client("Spot")]
                     + [client("Futures") for _ in range(20)]},
    }
    page = 1
    while True:
        text = ops.owner_operations_text(
            db_session,
            now=datetime(2026, 12, 26, 19, 0, tzinfo=timezone.utc),
            page=page, feed_diagnosis=feed)
        whole = text + "\n" + last_handler_failure_line()
        assert len(text) <= 3750, f"page {page}: {len(text)} chars"
        assert len(whole) < 4096, f"page {page}: {len(whole)} chars"
        assert "آخر فجوة بث غير مستردة (Futures): BTCUSDT" in text
        assert "السبب ConnectTimeout" in text
        assert "حُذف باقي العرض" not in text
        if f"/ops_status {page + 1}" not in text:
            break
        page += 1
        assert page < 60


# --- unsubscribe race: a backfill in flight when the symbol is removed ------
#
# Reviewer HOLD on c167664d: update_subscriptions cleared the counters and
# state but did not cancel the in-flight backfill task. If REST then failed,
# the exception block recreated _backfill_failures/_resync_total_failures
# from zero, escalation was not due (no watermark), and retry_armed started
# a resync buffer with no watermark that nothing ever filled: after a
# re-subscribe the first live tick buffered forever and the symbol stalled.
# The fix cancels the task on removal and stamps every backfill/timer with
# a per-symbol sync generation bumped on removal, so any completion that
# races the cancellation -- failure or success, before or after a re-add --
# recreates and touches nothing. The gated REST below deliberately
# completes despite the cancellation (the response raced it), which is the
# only way the late outcome can still arrive.

def _gated_rest(outcomes):
    """REST getter whose each call waits for its release event, even if
    the backfill task is cancelled while waiting, then raises/returns
    the scripted outcome. Returns (getter, started_events, releases)."""
    started = [asyncio.Event() for _ in outcomes]
    releases = [asyncio.Event() for _ in outcomes]
    calls = {"n": 0}

    async def rest(symbol, from_id, limit):
        i = calls["n"]
        calls["n"] += 1
        started[i].set()
        try:
            await releases[i].wait()
        except asyncio.CancelledError:
            await releases[i].wait()  # completion raced the cancellation
        outcome = outcomes[i]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return rest, started, releases, calls


def _assert_no_sync_state(client, symbol="BTCUSDT"):
    assert symbol not in client._last_agg_id
    assert symbol not in client._observed_head
    assert symbol not in client._degraded
    assert symbol not in client._resync_buffers
    assert symbol not in client._backfill_running
    assert symbol not in client._backfill_failures
    assert symbol not in client._resync_total_failures
    assert symbol not in client._backfill_not_before
    assert symbol not in client._retry_timers
    assert symbol not in client._gap_start_mono
    diag = client.diagnostics()
    assert diag["backfill_failures"] == {}
    assert diag["resync_total_failures"] == {}
    assert diag["degraded_symbols"] == []
    assert diag["backfill_running"] == []


async def test_unsubscribe_during_rest_then_failure_recreates_nothing():
    """The reviewer's exact case: remove the symbol while REST is in
    flight, then fail REST. No counters, buffer, timer, degraded flag
    or watermark may be recreated, no retry may fire, a stale tick
    after removal is dropped whole, and re-subscribe + first live
    tick work immediately."""
    rest, started, releases, calls = _gated_rest(
        [httpx.ConnectTimeout("connect timed out")])
    client, seen = _fast_client(rest_get=rest)
    try:
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(agg_id=10))   # live, watermark 10
        await client._route_tick(_tick(agg_id=12))   # gap: backfill starts
        await asyncio.wait_for(started[0].wait(), 5)
        assert "BTCUSDT" in client._backfill_running

        await client.update_subscriptions([])        # unsubscribe mid-REST
        _assert_no_sync_state(client)
        releases[0].set()                            # REST now fails late
        await asyncio.sleep(0.15)                    # any retry would fire
        assert calls["n"] == 1                       # no retry was armed
        _assert_no_sync_state(client)
        assert not any(p.get("control") in ("resync_done",
                                            "resync_gap_unrecovered")
                       for p in seen.controls())

        # A stale tick buffered from the earlier subscription recreates
        # no observed head/watermark and is not emitted.
        await client._route_tick(_tick(agg_id=13))
        _assert_no_sync_state(client)
        assert [p["agg_id"] for p in seen.ticks()] == [10]

        # Re-subscribe: the first live tick passes live at once (the
        # stall the reviewer proved cannot recur).
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(price=101.0, agg_id=50))
        live = seen.ticks()[-1]
        assert live["agg_id"] == 50 and live["replay"] is False
        assert client._last_agg_id["BTCUSDT"] == 50
        assert "BTCUSDT" not in client._resync_buffers
        assert "BTCUSDT" not in client._degraded
    finally:
        for release in releases:
            release.set()
        await client.stop()


@pytest.mark.parametrize("rows", [
    [{"a": 11, "p": "101", "T": 1001}, {"a": 12, "p": "102", "T": 1002}],
    [],  # empty page: pre-fix this raised continuity into the failure path
])
async def test_unsubscribe_during_rest_then_late_success_recreates_nothing(rows):
    """Late REST success after removal is the same race with the other
    outcome: no replay tick, no resync_done, no watermark/observed
    head/degraded/buffer/counters for the unwanted symbol, and
    re-subscribe + first live tick work."""
    rest, started, releases, calls = _gated_rest([rows])
    client, seen = _fast_client(rest_get=rest)
    try:
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=12))
        await asyncio.wait_for(started[0].wait(), 5)

        await client.update_subscriptions([])
        releases[0].set()                            # REST succeeds late
        await asyncio.sleep(0.15)
        assert calls["n"] == 1
        _assert_no_sync_state(client)
        assert [p["agg_id"] for p in seen.ticks()] == [10]  # no replay
        assert not any(p.get("control") == "resync_done"
                       for p in seen.controls())

        await client._route_tick(_tick(agg_id=13))   # stale tick: dropped
        _assert_no_sync_state(client)
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(price=101.0, agg_id=50))
        live = seen.ticks()[-1]
        assert live["agg_id"] == 50 and live["replay"] is False
        assert client._last_agg_id["BTCUSDT"] == 50
    finally:
        for release in releases:
            release.set()
        await client.stop()


async def test_remove_readd_before_old_rest_completes_clobbers_nothing():
    """Remove and re-add while the old REST is still in flight, start a
    fresh episode (live tick, new gap, new backfill), then fail the old
    REST: the dead episode must not pop the new buffer, clear its
    degraded/running flags, or count its failure. The new backfill
    then completes normally."""
    rest, started, releases, calls = _gated_rest([
        httpx.ConnectTimeout("connect timed out"),
        [{"a": 21, "p": "101", "T": 2001}, {"a": 22, "p": "102", "T": 2002}],
    ])
    client, seen = _fast_client(rest_get=rest)
    try:
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=12))
        await asyncio.wait_for(started[0].wait(), 5)

        await client.update_subscriptions([])        # remove mid-REST
        await client.update_subscriptions(["BTCUSDT"])  # re-add at once
        await client._route_tick(_tick(agg_id=20))   # fresh live tick
        await client._route_tick(_tick(agg_id=22))   # fresh gap/backfill
        await asyncio.wait_for(started[1].wait(), 5)
        assert client._last_agg_id["BTCUSDT"] == 20
        assert "BTCUSDT" in client._degraded
        assert "BTCUSDT" in client._backfill_running
        assert [t["agg_id"] for t in client._resync_buffers["BTCUSDT"]] == [22]

        releases[0].set()                            # old REST fails late
        await asyncio.sleep(0.15)
        # The fresh episode is untouched by the dead one's failure.
        assert client._last_agg_id["BTCUSDT"] == 20
        assert client._observed_head["BTCUSDT"] == 22
        assert "BTCUSDT" in client._degraded
        assert "BTCUSDT" in client._backfill_running
        assert [t["agg_id"] for t in client._resync_buffers["BTCUSDT"]] == [22]
        assert client._backfill_failures == {}
        assert client._resync_total_failures == {}
        assert client._retry_timers == {}
        assert calls["n"] == 2                       # no extra retry armed

        releases[1].set()                            # fresh backfill fills
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_done"
                        for p in seen.controls()))
        assert client._last_agg_id["BTCUSDT"] == 22
        assert "BTCUSDT" not in client._degraded
        assert [p["agg_id"] for p in seen.ticks()] == [10, 20, 21, 22]
    finally:
        for release in releases:
            release.set()
        await client.stop()


async def test_unsubscribe_with_retry_timer_pending_recreates_nothing():
    """Removal while the backoff retry timer (not a task) is pending:
    timer, buffer and counters are cleared and stay cleared, no retry
    fires, and re-subscribe + first live tick work."""
    calls = {"n": 0}

    async def failing_rest(symbol, from_id, limit):
        calls["n"] += 1
        raise httpx.ConnectTimeout("connect timed out")

    client, seen = _fast_client(rest_get=failing_rest)
    client._BACKFILL_RETRY_SECONDS = 3600  # timer stays pending
    try:
        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=12))
        assert await _wait_for(lambda: "BTCUSDT" in client._retry_timers)
        assert client._backfill_failures["BTCUSDT"] == 1

        await client.update_subscriptions([])
        _assert_no_sync_state(client)
        await asyncio.sleep(0.1)
        assert calls["n"] == 1
        _assert_no_sync_state(client)

        await client.update_subscriptions(["BTCUSDT"])
        await client._route_tick(_tick(price=101.0, agg_id=50))
        assert seen.ticks()[-1]["agg_id"] == 50
        assert client._last_agg_id["BTCUSDT"] == 50
    finally:
        await client.stop()
