"""Reviewer HOLD 19065 (2026-12-30) + CI 19067 regression tests.

1. The single router must never wait behind one key's parked evidence,
   even beyond the per-key parking bound (no silent evidence drop).
2. The durable (saved) feed watermark must never exceed what was
   actually evaluated: ticks merely accepted into a queue / parked in
   memory are not evaluated, so a process crash must replay them.
3. A cancelled aggTrades budget reservation refund must shift later
   waiters into the freed slot; a new caller must never take the same
   appointment as an already-waiting caller (declared rate).
"""
import asyncio
import threading
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import alert_service as alert_mod
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.market.aggtrades_budget import (
    AggTradesBudget,
)

pytestmark = pytest.mark.asyncio

KEY = "BTCUSDT:Futures"
ETH_KEY = "ETHUSDT:Futures"


class _Life:
    async def close_recommendation_async(self, **kw):
        return None


def _svc():
    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc.core_eval_calls = []
    svc._evaluate_core_triggers = AsyncMock(
        side_effect=lambda *a, **k: svc.core_eval_calls.append(a) or [])
    return svc


def _trig(asset="BTCUSDT"):
    return {"id": 1, "item_type": "recommendation", "user_id": "111",
            "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
            "stop_loss": Decimal("95"),
            "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
            "asset": asset, "market": "Futures",
            "processed_events": {"ACTIVATED"},
            "profit_stop_mode": "NONE", "profit_stop_active": False}


def _replay(agg_id, symbol="BTCUSDT"):
    return {"symbol": symbol, "market": "Futures", "low": 99, "high": 99,
            "close": 99, "agg_id": agg_id, "replay": True,
            "_routed_replay_horizon": frozenset({1})}


def _live(agg_id, symbol="BTCUSDT"):
    return {"symbol": symbol, "market": "Futures", "low": 99, "high": 99,
            "close": 99, "agg_id": agg_id}


async def _stop_workers(svc):
    workers = list(svc._symbol_workers.values())
    for worker in workers:
        worker.cancel()
    await asyncio.gather(*workers, return_exceptions=True)


async def _wait_until(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


# ── Blocker 1: router never waits behind one key, even over the cap ──

async def test_evidence_beyond_parked_cap_never_blocks_router(monkeypatch):
    monkeypatch.setattr(alert_mod, "DISPATCH_PARKED_MAX_PER_KEY", 3)
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()], ETH_KEY: [_trig("ETHUSDT")]}
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        for agg_id in (42, 43, 44):  # fills the parking bound
            await asyncio.wait_for(
                svc._dispatch_to_symbol(KEY, _replay(agg_id)), 2)
        # Evidence beyond the bound: must park, never block the router
        # and never drop.
        await asyncio.wait_for(
            svc._dispatch_to_symbol(KEY, _replay(45)), 2)
        await asyncio.wait_for(
            svc._dispatch_to_symbol(
                KEY, {"control": "resync_done", "symbol": "BTCUSDT",
                      "market": "Futures"}), 2)
        # Another symbol still dispatches and evaluates meanwhile.
        await asyncio.wait_for(
            svc._dispatch_to_symbol(ETH_KEY, _replay(7, "ETHUSDT")), 2)
        assert await _wait_until(lambda: any(
            c[0].get("asset") == "ETHUSDT" for c in svc.core_eval_calls))
        # Parked BTC evidence drains in exact FIFO once slots free.
        drained = []
        while True:
            svc._flush_dispatch_pending()
            if q.empty():
                break
            item = q.get_nowait()
            q.task_done()
            drained.append(item.get("agg_id") or item.get("control"))
        assert drained == [41, 42, 43, 44, 45, "resync_done"]
        client.request_resync.assert_not_called()
    finally:
        await _stop_workers(svc)


async def test_live_tick_beyond_parked_cap_keeps_saturation_contract(
        monkeypatch):
    """Live ticks (not evidence) beyond the bound keep the existing
    saturation-drop + resync contract; only evidence parks unbounded."""
    monkeypatch.setattr(alert_mod, "DISPATCH_PARKED_MAX_PER_KEY", 2)
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        await svc._dispatch_to_symbol(KEY, _replay(42))
        await svc._dispatch_to_symbol(KEY, _replay(43))
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(KEY, _live(44))
        client.request_resync.assert_called_once_with("BTCUSDT", 44)
    finally:
        await _stop_workers(svc)


# ── Blocker 2: saved watermark never exceeds evaluated ───────────────

def _streamer_stub(transport_watermark):
    def feed_diagnostics():
        return {"clients": [{
            "market": "Futures", "connected": True,
            "desired_symbols": ["BTCUSDT"],
            "verified_symbols": ["BTCUSDT"],
            "pending_subscribe": [], "pending_unsubscribe": [],
            "degraded_symbols": [],
            "watermarks": {"BTCUSDT": transport_watermark},
            "observed_heads": {"BTCUSDT": transport_watermark},
            "backfill_running": [], "backfill_failures": {},
            "resync_total_failures": {}, "last_backfill": None,
        }], "subscribed_futures": ["BTCUSDT"], "subscribed_spot": [],
            "spot_enabled": False}
    return SimpleNamespace(feed_diagnostics=feed_diagnostics,
                           replay_snapshot={KEY: frozenset({1})})


async def test_saved_watermark_never_exceeds_evaluated(monkeypatch):
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer_stub(1000)
    release = asyncio.Event()
    started = asyncio.Event()

    async def blocking_eval(trig, high, low, close=None, **kw):
        svc.core_eval_calls.append((trig, high))
        started.set()
        await release.wait()
        return []

    svc._evaluate_core_triggers = AsyncMock(side_effect=blocking_eval)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        for agg_id in (998, 999, 1000):
            payload = _replay(agg_id)
            payload.pop("_routed_replay_horizon")
            await svc.price_queue.put(payload)
        await asyncio.wait_for(started.wait(), 5)
        # 998 is in-flight in the worker, 999/1000 queued: none evaluated.
        # The durable snapshot must not claim 1000 (crash would skip them).
        snapshot = svc.feed_diagnostics()
        client = snapshot["streamer"]["clients"][0]
        assert client["watermarks"].get("BTCUSDT", 0) <= 997, client
        assert client["transport_watermarks"]["BTCUSDT"] == 1000
        release.set()
        assert await _wait_until(
            lambda: len(svc.core_eval_calls) == 3)
        # Let the worker record completion of the last tick.
        assert await _wait_until(
            lambda: svc.feed_diagnostics()["streamer"]["clients"][0]
            ["watermarks"].get("BTCUSDT") == 1000)
    finally:
        release.set()
        router.cancel()
        await asyncio.gather(router, return_exceptions=True)
        await _stop_workers(svc)


async def test_saved_watermark_does_not_jump_gated_drop():
    """A live tick gated-dropped behind resync_start is unevaluated;
    a later evaluated tick must not let the saved watermark jump it.
    Only its replay copy (or a declared-gap control) closes the gap."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer_stub(12)
    try:
        await svc._dispatch_to_symbol(KEY, _live(10))
        assert await _wait_until(lambda: len(svc.core_eval_calls) == 1)
        await svc._dispatch_to_symbol(
            KEY, {"control": "resync_start", "symbol": "BTCUSDT",
                  "market": "Futures"})
        await svc._dispatch_to_symbol(KEY, _live(11))  # gated drop
        await svc._dispatch_to_symbol(
            KEY, {"control": "resync_done", "symbol": "BTCUSDT",
                  "market": "Futures"})
        await svc._dispatch_to_symbol(KEY, _live(12))
        assert await _wait_until(lambda: len(svc.core_eval_calls) == 2)
        await asyncio.sleep(0.05)
        client = svc.feed_diagnostics()["streamer"]["clients"][0]
        assert client["watermarks"].get("BTCUSDT") == 10, client
        # The replay copy of 11 closes the gap; 12 already evaluated.
        await svc._dispatch_to_symbol(KEY, _replay(11))
        assert await _wait_until(
            lambda: svc.feed_diagnostics()["streamer"]["clients"][0]
            ["watermarks"].get("BTCUSDT") == 12)
    finally:
        await _stop_workers(svc)


async def test_saved_watermark_capped_by_emit_inflight():
    """Transport watermark advances on queue acceptance; while the emit
    itself is still in flight (consumer queue full), the saved mark
    must stay below the in-flight tick."""
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    client = BinanceWSClient(rest_get=AsyncMock(return_value=[]))
    release = asyncio.Event()
    entered = asyncio.Event()

    async def handler(payload):
        entered.set()
        await release.wait()

    client.handler = handler
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = SimpleNamespace(
        feed_diagnostics=lambda: {"clients": [client.diagnostics()]},
        replay_snapshot={})
    task = asyncio.ensure_future(client._route_tick(
        {"symbol": "BTCUSDT", "price": 99.0, "venue_ts": 1,
         "agg_id": 100}))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert client.diagnostics()["watermarks"]["BTCUSDT"] == 100
        snapshot_client = svc.feed_diagnostics()["streamer"]["clients"][0]
        assert snapshot_client["watermarks"].get("BTCUSDT", 0) <= 99, \
            snapshot_client
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
        await _stop_workers(svc)


# ── Blocker 3: budget refund shifts later waiters ────────────────────

async def test_budget_refund_shifts_later_waiter_no_double_appointment():
    budget = AggTradesBudget(
        "FUTURES", calls_per_minute=300.0, burst_calls=1,
        weight=20, weight_limit_per_minute=2400)  # one slot / 0.2s
    assert await budget.acquire() is True  # burst spent at t0
    t0 = time.monotonic()
    done = {}

    async def waiter(name):
        await budget.acquire()
        done[name] = time.monotonic() - t0

    first = asyncio.ensure_future(waiter("first"))    # slot ~0.2
    await asyncio.sleep(0.02)
    second = asyncio.ensure_future(waiter("second"))  # slot ~0.4
    await asyncio.sleep(0.02)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    third = asyncio.ensure_future(waiter("third"))
    await asyncio.wait_for(asyncio.gather(second, third), 5)
    # The freed slot goes to the already-waiting second caller; the new
    # caller takes the next slot. No two sends share an appointment.
    assert done["second"] < 0.32, done
    assert done["third"] - done["second"] >= 0.14, done
    assert done["third"] >= 0.34, done


async def test_budget_refund_shifts_reserved_lane_waiter():
    budget = AggTradesBudget(
        "SPOT", calls_per_minute=600.0, burst_calls=2,
        weight=4, weight_limit_per_minute=6000,
        reserved_calls_per_minute=300.0, reserved_burst_calls=1)
    assert await budget.acquire_reserved() == 0.0  # reserved burst spent
    t0 = time.monotonic()
    done = {}

    async def waiter(name):
        await budget.acquire_reserved()
        done[name] = time.monotonic() - t0

    first = asyncio.ensure_future(waiter("first"))
    await asyncio.sleep(0.02)
    second = asyncio.ensure_future(waiter("second"))
    await asyncio.sleep(0.02)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    third = asyncio.ensure_future(waiter("third"))
    await asyncio.wait_for(asyncio.gather(second, third), 5)
    assert done["second"] < 0.32, done
    assert done["third"] - done["second"] >= 0.14, done


async def test_budget_refund_shifts_sync_waiter():
    budget = AggTradesBudget(
        "FUTURES", calls_per_minute=300.0, burst_calls=1,
        weight=20, weight_limit_per_minute=2400)
    assert await budget.acquire() is True
    t0 = time.monotonic()
    done = {}

    def sync_waiter():
        budget.acquire_sync()
        done["sync"] = time.monotonic() - t0

    first = asyncio.ensure_future(budget.acquire())
    await asyncio.sleep(0.02)
    thread = threading.Thread(target=sync_waiter)
    thread.start()
    await asyncio.sleep(0.05)  # sync caller reserved the later slot
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.to_thread(thread.join, 5)
    assert not thread.is_alive()
    # Shifted into the freed ~0.2s slot, not left at ~0.4s.
    assert done["sync"] < 0.32, done
