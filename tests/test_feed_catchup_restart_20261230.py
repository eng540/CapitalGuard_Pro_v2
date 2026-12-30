"""Live catch-up vs hourly restart (2026-12-30 evening).

Measured live on ce1e41a: BTC recovery distance fell ~410 ids/s
19:11-19:49 Aden while ETH barely moved, then the process was
restarted after ~61 minutes (planned shutdown documented) and
the distance jumped back BTC 908,929 -> 1,989,821, ETH
402,844 -> 960,131. The transport watermark had run ~1M ids
ahead of the evaluated frontier: replay payloads were parked in
memory unevaluated, the durable saved mark is capped at the
evaluated frontier, so a restart loses the parked replay and
the catch-up starts again from the frontier. If the platform
recycles hourly, a catch-up needing ~67 minutes never lands.

The fetch must therefore be backpressured by the evaluated
frontier: recovery delivery may not run more than a bounded
number of ids ahead of what was evaluated, so parked memory is
bounded and a restart mid-catch-up regresses by at most that
bound, never by the whole fetched distance.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.market.ws_client import BinanceWSClient

pytestmark = pytest.mark.asyncio


def _rows(start, count):
    return [{"a": start + i, "T": 1000 + start + i, "p": "100"}
            for i in range(count)]


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_backfill_never_runs_far_ahead_of_evaluated_frontier():
    frontier = {"value": 0}
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._REPLAY_UNEVALUATED_MAX_IDS = 2500
    client.set_evaluated_frontier_provider(
        lambda symbol, market: frontier["value"])
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 20000
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    try:
        # Fetching races ahead only to the bound, then waits for
        # evaluation instead of parking the whole distance.
        assert await _wait_for(
            lambda: client._last_agg_id["BTCUSDT"] >= 2000)
        await asyncio.sleep(0.3)
        assert client._last_agg_id["BTCUSDT"] <= 3500, (
            client._last_agg_id["BTCUSDT"])
        assert not task.done()
        # Evaluation advances; delivery resumes and completes.
        frontier["value"] = 20000
        await asyncio.wait_for(task, timeout=5)
        assert client._last_agg_id["BTCUSDT"] == 20000
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_restart_mid_catchup_regresses_at_most_the_bound():
    """Saved mark = evaluated frontier; with fetch backpressured
    the distance after a restart is bounded by the same bound."""
    frontier = {"value": 0}
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._REPLAY_UNEVALUATED_MAX_IDS = 2500
    client.set_evaluated_frontier_provider(
        lambda symbol, market: frontier["value"])
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 20000
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    try:
        assert await _wait_for(
            lambda: client._last_agg_id["BTCUSDT"] >= 2000)
        await asyncio.sleep(0.3)
        # What a restart would restore: the evaluated frontier.
        saved = frontier["value"]
        distance_after_restart = 20000 - saved
        distance_before = 20000 - client._last_agg_id["BTCUSDT"]
        assert distance_after_restart - distance_before <= 3500
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
