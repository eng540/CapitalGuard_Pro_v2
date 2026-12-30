"""Recovery stall 2026-12-30: replay evidence must never be dropped by a
full symbol queue, one symbol's backlog must not block routing for the
rest, and a cancelled aggTrades budget reservation must not burn the
shared venue budget.

Live evidence (owner face): ETH backfill succeeded repeatedly while the
symbol stayed degraded and running; BTC ran ~22 min without completing;
routed ticks then stopped for ~9.5 min (feed blind) until both attempts
failed continuity in the same second.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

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


async def _stop_workers(svc):
    workers = list(svc._symbol_workers.values())
    for worker in workers:
        worker.cancel()
    await asyncio.gather(*workers, return_exceptions=True)


async def test_replay_tick_into_full_symbol_queue_is_never_dropped():
    """A replay tick meeting a full symbol queue parks in order; it is
    not saturation-dropped and no resync is requested for it (the drop
    lowered the transport watermark mid-attempt and failed continuity
    live)."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        # Must not raise QueueFull and must not request a resync.
        await asyncio.wait_for(svc._dispatch_to_symbol(KEY, _replay(42)), 2)
        client.request_resync.assert_not_called()
        assert svc.degraded_symbols() == []
        # Parked payload is delivered in order once the queue drains.
        assert q.get_nowait()["agg_id"] == 41
        q.task_done()
        svc._flush_dispatch_pending()
        assert q.get_nowait()["agg_id"] == 42
        q.task_done()
    finally:
        await _stop_workers(svc)


async def test_parked_symbol_does_not_block_other_symbol_dispatch():
    """While BTC replay is parked behind a full queue, ETH dispatch
    proceeds immediately (one symbol must not disable the rest).

    CI 19067: asserting the ETH tick still sits in its queue raced
    the ETH worker (Python 3.11 scheduling let it consume and
    evaluate the tick before get_nowait -> QueueEmpty). The proven
    outcome is evaluation itself, with BTC still parked."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()], ETH_KEY: [_trig("ETHUSDT")]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        await asyncio.wait_for(svc._dispatch_to_symbol(KEY, _replay(42)), 2)
        await asyncio.wait_for(
            svc._dispatch_to_symbol(ETH_KEY, _replay(7, "ETHUSDT")), 2)
        deadline = asyncio.get_running_loop().time() + 5
        while not any(c[0].get("asset") == "ETHUSDT"
                      for c in svc.core_eval_calls):
            assert asyncio.get_running_loop().time() < deadline, \
                "ETH tick was not evaluated while BTC was parked"
            await asyncio.sleep(0.01)
        # BTC evidence is still parked behind its full queue, in order.
        assert [p["agg_id"] for p in svc._dispatch_parked()[KEY]] == [42]
        assert q.qsize() == 1
    finally:
        await _stop_workers(svc)


async def test_live_tick_saturation_still_drops_and_requests_resync():
    """Live ticks keep the existing self-healing saturation contract."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99,
                "high": 99, "close": 99, "agg_id": 42}
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(KEY, live)
        client.request_resync.assert_called_once_with("BTCUSDT", 42)
    finally:
        await _stop_workers(svc)


async def test_replay_burst_through_router_all_evaluated_in_order(monkeypatch):
    """Exact-page burst (2500 replay ticks) through the real router and
    worker with a slow evaluator: every tick is evaluated in agg-id
    order, none saturation-dropped, symbol never degraded."""
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = SimpleNamespace(replay_snapshot={KEY: frozenset({1})})
    evaluated = []

    async def slow_eval(trig, high, low, close=None, **kw):
        await asyncio.sleep(0)
        evaluated.append(high)
        return []

    svc._evaluate_core_triggers = AsyncMock(side_effect=slow_eval)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        n = 2500
        for agg_id in range(1, n + 1):
            payload = _replay(agg_id)
            payload.pop("_routed_replay_horizon")
            payload["low"] = payload["high"] = payload["close"] = agg_id
            await svc.price_queue.put(payload)
        await asyncio.wait_for(svc.price_queue.join(), 10)
        queue = svc._symbol_queues[KEY]
        await asyncio.wait_for(queue.join(), 10)
        # Parked remainder flushes through the router loop.
        deadline = asyncio.get_running_loop().time() + 10
        while len(evaluated) < n and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        assert evaluated == list(range(1, n + 1))
        assert svc.degraded_symbols() == []
    finally:
        router.cancel()
        await asyncio.gather(router, return_exceptions=True)
        await _stop_workers(svc)


async def test_cancelled_budget_reservation_is_refunded():
    """A caller cancelled while waiting for its aggTrades token never
    sends, so its reservation must not burn the shared budget."""
    budget = AggTradesBudget(
        "FUTURES", calls_per_minute=60.0, burst_calls=1,
        weight=20, weight_limit_per_minute=2400)
    assert await budget.acquire() is True  # spends the burst token
    # Repeated cancelled waiters must not accumulate budget debt: each
    # refund returns the very slot the cancelled caller would have
    # sent in, so the next admission still lands ~1s after the burst
    # spend, not one extra second per cancellation.
    for _ in range(3):
        waiter = asyncio.ensure_future(budget.acquire())
        await asyncio.sleep(0.02)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    started = asyncio.get_running_loop().time()
    assert await asyncio.wait_for(budget.acquire(), 2.0) is True
    assert asyncio.get_running_loop().time() - started < 1.5


async def test_owner_face_names_watermark_distance():
    """Owner face names how far each degraded symbol's watermark trails
    the observed head (owner-only; never on the public /ready)."""
    from capitalguard.application.services.owner_operations import (
        feed_diagnosis_lines)
    feed = {
        "watched_keys": ["BTCUSDT:Futures"],
        "active_trigger_count": 1,
        "degraded_symbols": ["BTCUSDT"],
        "feed_blind": False,
        "feed_blind_state": "no",
        "uptime_seconds": 600,
        "last_tick_age_seconds_by_market": {"Futures": 0},
        "streamer": {"clients": [{
            "market": "Futures", "connected": True,
            "desired_symbols": ["BTCUSDT"],
            "verified_symbols": ["BTCUSDT"],
            "pending_subscribe": [], "pending_unsubscribe": [],
            "degraded_symbols": ["BTCUSDT"],
            "watermarks": {"BTCUSDT": 1000},
            "observed_heads": {"BTCUSDT": 61000},
            "backfill_running": ["BTCUSDT"],
            "backfill_failures": {}, "resync_total_failures": {},
            "last_backfill": None,
        }]},
    }
    lines = feed_diagnosis_lines(feed)
    assert any("60000" in line.replace(",", "").replace("٬", "")
               or "60,000" in line for line in lines), lines


async def test_control_into_full_queue_parks_without_blocking_router():
    """resync_done into a full queue parks in FIFO instead of blocking
    the shared router (the live feed-blind stall)."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(_replay(41))
    svc._symbol_queues[KEY] = q
    try:
        control = {"control": "resync_done", "symbol": "BTCUSDT",
                   "market": "Futures"}
        await asyncio.wait_for(svc._dispatch_to_symbol(KEY, control), 2)
        assert q.get_nowait()["agg_id"] == 41
        q.task_done()
        svc._flush_dispatch_pending()
        assert q.get_nowait()["control"] == "resync_done"
        q.task_done()
    finally:
        await _stop_workers(svc)


async def test_bounded_budget_wait_refuses_without_reserving(monkeypatch):
    """Window-expansion refetch admission is bounded: when the shared
    budget queue is longer than the bound, admission refuses and
    reserves nothing, so the worker falls back to ordered legs."""
    from capitalguard.infrastructure.market import aggtrades_budget as budget_mod
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient

    budget = AggTradesBudget(
        "FUTURES", calls_per_minute=60.0, burst_calls=1,
        weight=20, weight_limit_per_minute=2400)
    monkeypatch.setitem(budget_mod._BUDGETS, "FUTURES", budget)
    assert await budget.acquire() is True  # burst spent; queue is 1s
    client = BinanceWSClient(rest_get=AsyncMock(return_value=[]))
    with pytest.raises(budget_mod.AggTradesBudgetWaitRefused):
        await client.fetch_agg_trades_from("BTCUSDT", 1, 1000, max_wait=0.01)
    # Nothing reserved by the refusal: next admission still lands ~1s
    # after the burst spend, not 2s.
    started = asyncio.get_running_loop().time()
    assert await asyncio.wait_for(budget.acquire(), 2.0) is True
    assert asyncio.get_running_loop().time() - started < 1.5
