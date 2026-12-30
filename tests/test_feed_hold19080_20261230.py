"""Reviewer HOLD 19080 (2026-12-30) regression tests.

1. A swallowed core_evaluate failure was safe for the saved mark
   but neither self-healing nor owner-visible: the tick was
   consumed, the worker kept evaluating later live ticks, no resync
   was requested, no degradation was marked, and /ready stayed
   green until a restart or an unrelated resync. The failure must
   itself launch re-simulation (resync from the failed interval)
   and mark the symbol degraded for the owner until the replay
   covers the interval; a replay that fails again must stay
   degraded without a resync loop. These tests drive the
   production path (price_queue -> router -> worker -> stream
   client request) and never inject a replay copy by hand: the
   replay ticks arrive through the router as the stream's answer
   to the service's own request.

2. gap_holds_persisted could be True over a non-durable hold:
   re-declaring the same gap after a failed hold write yields
   new_holds == [] and _persist_evidence_holds([]) returned True
   without checking the standing persistence debt, so the
   frontier passed a hold a restart would never see. The flag
   must not be true while persistence debt stands.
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


def _streamer(transport_watermark, client=None):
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
    return SimpleNamespace(client=client,
                           feed_diagnostics=feed_diagnostics,
                           replay_snapshot={})


def _saved(svc):
    client = svc.feed_diagnostics()["streamer"]["clients"][0]
    return client["watermarks"].get("BTCUSDT")


async def _wait_until(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def _stop_all(svc, router=None):
    tasks = list(svc._symbol_workers.values())
    tasks += list(svc.__dict__.get("_held_replay_tasks", {}).values())
    retry = svc.__dict__.get("_evidence_hold_retry_task")
    if retry is not None:
        tasks.append(retry)
    if router is not None:
        tasks.append(router)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ── Blocker 1: evaluation failure launches re-simulation and is
#    owner-visible until the replay covers the failed interval ────

async def test_core_eval_failure_requests_resync_and_degrades(
        monkeypatch):
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    client = SimpleNamespace(
        request_resync=MagicMock(return_value="launched"))
    svc.streamer = _streamer(12, client=client)

    async def flaky_eval(trig, high, low, close=None, **kw):
        svc.core_eval_calls.append((trig, high))
        if len(svc.core_eval_calls) == 1:
            raise RuntimeError("lifecycle write failed")
        return []

    svc._evaluate_core_triggers = AsyncMock(side_effect=flaky_eval)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc.price_queue.put(_live(10))  # evaluation fails
        assert await _wait_until(
            lambda: client.request_resync.called)
        # The service itself asked the stream to re-simulate from
        # the failed interval, and the symbol is degraded for the
        # owner (/ready) meanwhile -- no manual replay injection.
        client.request_resync.assert_called_once_with("BTCUSDT", 10)
        assert svc.degraded_symbols() == ["BTCUSDT"]
        assert svc.feed_diagnostics()["eval_failure_pending"]
        # A later live tick must not evaluate ahead of the failed
        # interval: it is gated until the replay covers it.
        await svc.price_queue.put(_live(11))
        await asyncio.sleep(0.1)
        assert len(svc.core_eval_calls) == 1
        assert _saved(svc) == 9, _saved(svc)
        # The stream answers the request: resync episode replays
        # the failed interval and the gated live tick in order.
        await svc.price_queue.put({
            "control": "resync_start", "symbol": "BTCUSDT",
            "market": "Futures"})
        await svc.price_queue.put({**_live(10), "replay": True})
        await svc.price_queue.put({**_live(11), "replay": True})
        await svc.price_queue.put({
            "control": "resync_done", "symbol": "BTCUSDT",
            "market": "Futures"})
        assert await _wait_until(
            lambda: svc.degraded_symbols() == [])
        assert _saved(svc) == 11, _saved(svc)
        # Live evaluation resumes after the covering replay.
        await svc.price_queue.put(_live(12))
        assert await _wait_until(
            lambda: len(svc.core_eval_calls) == 4)
        assert await _wait_until(lambda: _saved(svc) == 12)
    finally:
        await _stop_all(svc, router)


async def test_core_eval_failure_replay_fails_stays_degraded(
        monkeypatch):
    """Re-simulation that fails again: the symbol stays degraded
    and gated for the owner, with no resync request loop."""
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    client = SimpleNamespace(
        request_resync=MagicMock(return_value="launched"))
    svc.streamer = _streamer(11, client=client)

    async def always_fails(trig, high, low, close=None, **kw):
        svc.core_eval_calls.append((trig, high))
        raise RuntimeError("lifecycle write failed")

    svc._evaluate_core_triggers = AsyncMock(side_effect=always_fails)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc.price_queue.put(_live(10))
        assert await _wait_until(
            lambda: client.request_resync.called)
        assert svc.degraded_symbols() == ["BTCUSDT"]
        # The stream answers; the replayed tick fails again.
        await svc.price_queue.put({
            "control": "resync_start", "symbol": "BTCUSDT",
            "market": "Futures"})
        await svc.price_queue.put({**_live(10), "replay": True})
        await svc.price_queue.put({
            "control": "resync_done", "symbol": "BTCUSDT",
            "market": "Futures"})
        assert await _wait_until(
            lambda: len(svc.core_eval_calls) == 2)
        await asyncio.sleep(0.1)
        # Still degraded and gated after resync_done, exactly one
        # resync request (no loop), frontier still behind 10.
        assert svc.degraded_symbols() == ["BTCUSDT"]
        client.request_resync.assert_called_once_with("BTCUSDT", 10)
        assert _saved(svc) == 9, _saved(svc)
        await svc.price_queue.put(_live(11))
        await asyncio.sleep(0.1)
        assert len(svc.core_eval_calls) == 2
    finally:
        await _stop_all(svc, router)


# ── Blocker 2: re-declared gap over a failed hold write ──────────

async def test_gap_redeclared_over_failed_hold_write(monkeypatch):
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.streamer = _streamer(20)
    svc.__dict__["_hold_persist_retry_seconds"] = 60.0
    store = AsyncMock(side_effect=RuntimeError("hold store down"))
    svc.__dict__["_evidence_hold_store"] = store
    svc.__dict__["_held_replay_rest"] = AsyncMock(
        side_effect=RuntimeError("held replay unavailable"))
    gap = {"control": "resync_gap_unrecovered",
           "symbol": "BTCUSDT", "market": "Futures",
           "watermark_agg_id": 10, "observed_head_agg_id": 20}
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc.price_queue.put(_live(10))
        assert await _wait_until(lambda: _saved(svc) == 10)
        # First declaration: the hold write fails, debt stands,
        # the frontier stays behind the gap.
        await svc.price_queue.put(dict(gap))
        assert await _wait_until(lambda: store.await_count == 1)
        await asyncio.sleep(0.1)
        assert _saved(svc) == 10, _saved(svc)
        # Re-declaring the same gap (new_holds == []) over the
        # standing debt must not claim the hold persisted: the
        # frontier still may not pass the gap.
        await svc.price_queue.put(dict(gap))
        await asyncio.sleep(0.2)
        assert _saved(svc) == 10, _saved(svc)
        assert svc._hold_persist_debt("BTCUSDT")
        # Once the store recovers, re-declaring the same gap makes
        # the standing hold durable and the frontier may pass.
        store.side_effect = None
        store.return_value = None
        await svc.price_queue.put(dict(gap))
        assert await _wait_until(lambda: _saved(svc) == 20)
        assert not svc._hold_persist_debt("BTCUSDT")
    finally:
        await _stop_all(svc, router)
