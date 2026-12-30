"""Reviewer HOLD 19073 (2026-12-30) + CI 19074 regression tests.

The saved watermark could still pass what was never evaluated:

1. A swallowed _evaluate_core_triggers failure still completed the
   tick interval via done(), so the frontier jumped the failed tick.
2. _note_gap_declared jumped the frontier to the declared head with
   no contiguity check against the previous mark, and the result of
   _persist_evidence_holds was ignored: a failed hold write could
   still leave an advanced saved mark, losing the interval on
   restart.
3. The first tick of a new symbol, accepted into the queue but not
   yet routed, carried no cap or seed: a crash left no recovery
   point at all. A minimal seed (first id - 1) must exist from the
   first emission.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine

pytestmark = pytest.mark.asyncio

KEY = "BTCUSDT:Futures"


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


def _trig(trig_id=1):
    return {"id": trig_id, "item_type": "recommendation",
            "user_id": "111", "status": "ACTIVE", "side": "LONG",
            "entry": Decimal("100"), "stop_loss": Decimal("95"),
            "targets": [{"price": Decimal("105"),
                         "close_percent": 100.0}],
            "asset": "BTCUSDT", "market": "Futures",
            "processed_events": {"ACTIVATED"},
            "profit_stop_mode": "NONE", "profit_stop_active": False}


def _live(agg_id):
    return {"symbol": "BTCUSDT", "market": "Futures", "low": 99,
            "high": 99, "close": 99, "agg_id": agg_id}


def _replay(agg_id):
    return {**_live(agg_id), "replay": True,
            "_routed_replay_horizon": frozenset({1})}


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


def _saved(svc):
    client = svc.feed_diagnostics()["streamer"]["clients"][0]
    return client["watermarks"].get("BTCUSDT")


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


# ── Blocker 1: a failed core evaluation never completes the interval ──

async def test_core_eval_failure_does_not_complete_interval():
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer_stub(11)

    async def flaky_eval(trig, high, low, close=None, **kw):
        svc.core_eval_calls.append((trig, high))
        if len(svc.core_eval_calls) == 1:
            raise RuntimeError("lifecycle write failed")
        return []

    svc._evaluate_core_triggers = AsyncMock(side_effect=flaky_eval)
    try:
        await svc._dispatch_to_symbol(KEY, _live(10))  # eval fails
        assert await _wait_until(lambda: len(svc.core_eval_calls) == 1)
        # HOLD 19080: the failure degrades the symbol for the owner
        # and gates later live ticks behind the failed interval
        # until its re-simulation covers it (production path in
        # test_feed_hold19080_20261230.py).
        assert svc.degraded_symbols() == ["BTCUSDT"]
        await svc._dispatch_to_symbol(KEY, _live(11))  # gated
        await asyncio.sleep(0.05)
        assert len(svc.core_eval_calls) == 1
        # 10 was never evaluated: the saved mark must stay below it.
        # Restart replays from 10.
        assert _saved(svc) == 9, _saved(svc)
        # The resync replay closes the interval in order.
        await svc._dispatch_to_symbol(KEY, _replay(10))
        await svc._dispatch_to_symbol(KEY, _replay(11))
        assert await _wait_until(lambda: _saved(svc) == 11)
    finally:
        await _stop_workers(svc)


async def test_core_eval_failure_with_actions_does_not_complete():
    """Same guard on the dispatch-actions completion path: one trigger
    fails while another produces an action that is dispatched."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig(1), _trig(2)]}
    svc.streamer = _streamer_stub(10)
    dispatched = []

    async def eval_one_fails(trig, high, low, close=None, **kw):
        svc.core_eval_calls.append((trig, high))
        if trig.get("id") == 1:
            raise RuntimeError("lifecycle write failed")
        return [MagicMock()]

    svc._evaluate_core_triggers = AsyncMock(side_effect=eval_one_fails)
    svc._dispatch_actions = AsyncMock(
        side_effect=lambda *a, **k: dispatched.append(a))
    try:
        await svc._dispatch_to_symbol(KEY, _live(10))
        assert await _wait_until(lambda: bool(dispatched))
        await asyncio.sleep(0.05)
        assert _saved(svc) == 9, _saved(svc)
    finally:
        await _stop_workers(svc)


# ── Blocker 2: declared gap advances only over a durable, connected
#    hold; a failed hold write leaves the frontier behind ────────────

async def test_gap_declared_persist_failure_keeps_frontier(monkeypatch):
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer_stub(21)
    svc._persist_evidence_holds = AsyncMock(return_value=False)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc._dispatch_to_symbol(KEY, _live(10))
        assert await _wait_until(lambda: len(svc.core_eval_calls) == 1)
        assert await _wait_until(lambda: _saved(svc) == 10)
        await svc.price_queue.put({
            "control": "resync_gap_unrecovered", "symbol": "BTCUSDT",
            "market": "Futures", "watermark_agg_id": 10,
            "observed_head_agg_id": 20})
        assert await _wait_until(
            lambda: svc._persist_evidence_holds.await_count == 1)
        await asyncio.sleep(0.1)  # worker consumes the control
        await svc._dispatch_to_symbol(KEY, _live(21))
        await asyncio.sleep(0.1)  # held trigger: no live evaluation
        # The hold write failed: neither the declared head (20) nor
        # the clean live tick (21) may be claimed durable.
        assert _saved(svc) == 10, _saved(svc)
        # Once the write lands and the declaration is re-noted over
        # the same connected bounds, the frontier may pass.
        svc._persist_evidence_holds = AsyncMock(return_value=True)
        await svc.price_queue.put({
            "control": "resync_gap_unrecovered", "symbol": "BTCUSDT",
            "market": "Futures", "watermark_agg_id": 10,
            "observed_head_agg_id": 20})
        assert await _wait_until(lambda: _saved(svc) == 21)
    finally:
        router.cancel()
        await asyncio.gather(router, return_exceptions=True)
        await _stop_workers(svc)


async def test_gap_declared_disconnected_bounds_do_not_jump():
    """A persisted declaration whose watermark does not connect to
    the frontier (unevaluated interval before it) must not jump;
    it settles only when that interval is evaluated."""
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer_stub(20)
    try:
        await svc._dispatch_to_symbol(KEY, _live(10))
        assert await _wait_until(lambda: _saved(svc) == 10)
        await svc._dispatch_to_symbol(KEY, {
            "control": "resync_gap_unrecovered", "symbol": "BTCUSDT",
            "market": "Futures", "watermark_agg_id": 15,
            "observed_head_agg_id": 20,
            "_gap_holds_persisted": True})
        await asyncio.sleep(0.1)
        assert _saved(svc) == 10, _saved(svc)
        for agg_id in (11, 12, 13, 14, 15):
            await svc._dispatch_to_symbol(KEY, _replay(agg_id))
        # Interval connected: the declared gap settles through 20.
        assert await _wait_until(lambda: _saved(svc) == 20)
    finally:
        await _stop_workers(svc)


# ── Blocker 3: minimal seed from the first emission ──────────────────

async def test_first_tick_seed_saved_before_routing():
    """First tick of a new symbol accepted into the queue, router has
    not routed it: the durable snapshot must still carry the minimal
    seed (first id - 1) as the recovery point."""
    from capitalguard.infrastructure.market.ws_client import (
        BinanceWSClient)
    client = BinanceWSClient(rest_get=AsyncMock(return_value=[]))
    queued = []
    client.handler = AsyncMock(
        side_effect=lambda payload: queued.append(payload))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = SimpleNamespace(
        feed_diagnostics=lambda: {"clients": [client.diagnostics()]},
        replay_snapshot={})
    try:
        await client._route_tick(
            {"symbol": "BTCUSDT", "price": 99.0, "venue_ts": 1,
             "agg_id": 100})
        assert queued  # accepted into the consumer queue
        assert client.diagnostics()["watermarks"]["BTCUSDT"] == 100
        # Not routed, not evaluated -- but the seed is durable.
        assert _saved(svc) == 99, _saved(svc)
        await client._route_tick(
            {"symbol": "BTCUSDT", "price": 99.0, "venue_ts": 2,
             "agg_id": 105})
        # Later emissions never move the seed forward.
        assert _saved(svc) == 99, _saved(svc)
    finally:
        await _stop_workers(svc)
