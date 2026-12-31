"""Long catch-up vs the live-tick resync buffer (2026-12-31).

Live acceptance on 99316143 stayed open: BTC recovery distance
regressed net ~109 ids/s and ETH ~13 ids/s, and BTC REST fill
kept failing with a continuity break despite a healthy socket
and proven subscription.

Cause by construction: one backfill attempt fixes its REST
target at the first buffered live tick, then pages -- for a
million-id catch-up that takes far longer than the live stream
needs to fill the 50,000-tick resync buffer. The buffer then
overflows and is dropped whole; later live ticks start a fresh
buffer whose first id is far past the fixed target. When paging
reaches the target, flushing that buffer must jump the dropped
span, so the strict chain check raises continuity, the attempt
counts as a failure, and after three such failures the symbol
sits in the 60s exhausted cooldown while the live head keeps
advancing. Every long attempt therefore ends in a manufactured
continuity failure instead of filling the dropped span.

The dropped span is ordinary REST-recoverable evidence: the
same attempt must page to the new buffer start and flush, in
phases, until the watermark covers the observed head -- never
fail, never jump, never invent.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.market.ws_client import BinanceWSClient

pytestmark = pytest.mark.asyncio


def _rows(start, end):
    return [{"a": i, "T": 1000 + i, "p": "100"}
            for i in range(start, end + 1)]


def _tick(agg_id):
    return {"symbol": "BTCUSDT", "price": 100.0,
            "venue_ts": 1000 + agg_id, "agg_id": agg_id}


def _intervals(emitted):
    spans = []
    for payload in emitted:
        if not isinstance(payload, dict) or payload.get("control"):
            continue
        end = payload["agg_id"]
        spans.append((end - payload.get("window", 1) + 1, end))
    return spans


def _assert_contiguous(emitted, head):
    covered = 0
    for start, end in _intervals(emitted):
        if end <= covered:
            continue
        assert start == covered + 1, (start, end, covered)
        covered = end
    assert covered == head


async def _run(client):
    client._backfill_running.add("BTCUSDT")
    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    client._backfill_task_by_symbol["BTCUSDT"] = task
    client._backfill_tasks.add(task)
    try:
        await asyncio.wait_for(task, timeout=5)
    finally:
        for handle in client._retry_timers.values():
            handle.cancel()
        client._retry_timers.clear()


async def test_buffer_overflow_during_long_backfill_fills_dropped_span():
    head = 5010
    emitted = []
    injected = {"done": False}

    async def handler(payload):
        emitted.append(payload)

    client = BinanceWSClient(rest_get=None)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._MAX_RESYNC_BUFFER = 5
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 5001
    client._resync_buffers["BTCUSDT"] = [_tick(5001)]
    client._degraded.add("BTCUSDT")

    async def rest_get(symbol, from_id, limit):
        if not injected["done"]:
            injected["done"] = True
            # Live ticks keep arriving while REST pages toward the
            # fixed target 5000: the 5-tick buffer overflows and
            # is dropped, and a fresh buffer starts at 5007.
            for agg_id in range(5002, head + 1):
                await client._route_tick(_tick(agg_id))
            assert client._resync_buffers["BTCUSDT"][0]["agg_id"] == 5007
        return _rows(from_id, min(from_id + limit - 1, head))

    client._rest_get = rest_get
    await _run(client)

    controls = [p.get("control") for p in emitted
                if isinstance(p, dict) and p.get("control")]
    assert controls == ["resync_start", "resync_done"], controls
    assert client._last_agg_id["BTCUSDT"] == head
    assert "BTCUSDT" not in client._degraded
    assert client._backfill_failures.get("BTCUSDT", 0) == 0
    _assert_contiguous(emitted, head)


async def test_gap_inside_buffered_live_ticks_filled_by_rest_same_attempt():
    head = 103
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, min(from_id + limit - 1, head))

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._BACKFILL_PAGE_LIMIT = 100
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = head
    # 102 never arrived on the socket while buffering.
    client._resync_buffers["BTCUSDT"] = [_tick(101), _tick(103)]
    client._degraded.add("BTCUSDT")

    await _run(client)

    controls = [p.get("control") for p in emitted
                if isinstance(p, dict) and p.get("control")]
    assert controls == ["resync_start", "resync_done"], controls
    assert client._last_agg_id["BTCUSDT"] == head
    assert "BTCUSDT" not in client._degraded
    _assert_contiguous(emitted, head)
