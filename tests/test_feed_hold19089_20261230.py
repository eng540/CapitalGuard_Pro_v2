"""Reviewer HOLD 19089 (2026-12-30) regression tests.

1. A refused resync request (False: no watermark, finishing
   episode, exhausted budget) was asked once: the symbol stayed
   degraded with /ready red and no later attempt, while gated
   live ticks were consumed with no replay record. Refusal must
   record a debt that is re-asked on its own (not only when a
   later tick happens to dispatch) until explicit acceptance,
   and the gated ticks must be covered by the eventual replay.

2. An unsequenced evaluation failure (no agg id) merged into a
   sequenced interval kept a non-empty end, so reaching that
   frontier lifted the gate although the unsequenced failure has
   no frontier proof. It must never be cleared by a sequenced
   range.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.test_feed_hold19080_20261230 import (
    KEY, _live, _saved, _stop_all, _streamer, _svc, _trig,
    _wait_until)

pytestmark = pytest.mark.asyncio


async def test_refused_resync_is_reasked_until_accepted(monkeypatch):
    monkeypatch.setattr(
        "capitalguard.infrastructure.price_cache.core_cache",
        SimpleNamespace(get=AsyncMock(return_value=None),
                        set=AsyncMock(return_value=None)))
    svc = _svc()
    svc.active_triggers = {KEY: [_trig()]}
    svc.__dict__["_resync_retry_seconds"] = 0.05
    client = SimpleNamespace(
        request_resync=MagicMock(return_value=False))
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
        assert svc.degraded_symbols() == ["BTCUSDT"]
        # Gated live tick: consumed unevaluated behind the failure.
        await svc.price_queue.put(_live(11))
        await asyncio.sleep(0.1)
        assert len(svc.core_eval_calls) == 1
        assert _saved(svc) == 9, _saved(svc)
        calls_so_far = client.request_resync.call_count
        # The stream can accept now, but no further tick arrives:
        # the recorded debt must re-ask on its own.
        client.request_resync.return_value = "launched"
        assert await _wait_until(
            lambda: client.request_resync.call_count > calls_so_far)
        client.request_resync.assert_called_with("BTCUSDT", 10)
        # The stream answers; replay covers the failed interval
        # and the gated tick, so neither is lost.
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
    finally:
        await _stop_all(svc, router)
        for task in list(svc.__dict__.get(
                "_resync_retry_tasks", {}).values()):
            task.cancel()


async def test_unsequenced_failure_not_cleared_by_sequenced_range(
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
        if len(svc.core_eval_calls) <= 2:
            raise RuntimeError("lifecycle write failed")
        return []

    svc._evaluate_core_triggers = AsyncMock(side_effect=flaky_eval)
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc.price_queue.put(_live(10))  # sequenced failure
        assert await _wait_until(
            lambda: client.request_resync.called)
        assert svc.degraded_symbols() == ["BTCUSDT"]
        # Resync episode: an unsequenced replay tick fails too,
        # then the sequenced interval is covered by replay.
        await svc.price_queue.put({
            "control": "resync_start", "symbol": "BTCUSDT",
            "market": "Futures"})
        unsequenced = _live(10)
        del unsequenced["agg_id"]
        await svc.price_queue.put({**unsequenced, "replay": True})
        assert await _wait_until(
            lambda: len(svc.core_eval_calls) == 2)
        await svc.price_queue.put({**_live(10), "replay": True})
        await svc.price_queue.put({
            "control": "resync_done", "symbol": "BTCUSDT",
            "market": "Futures"})
        await asyncio.sleep(0.2)
        # Frontier reached the sequenced end, but the unsequenced
        # failure has no frontier proof: gate and degradation stay.
        assert svc.degraded_symbols() == ["BTCUSDT"]
        assert svc.feed_diagnostics()["eval_failure_pending"]
        await svc.price_queue.put(_live(11))
        await asyncio.sleep(0.1)
        assert len(svc.core_eval_calls) == 3
    finally:
        await _stop_all(svc, router)
