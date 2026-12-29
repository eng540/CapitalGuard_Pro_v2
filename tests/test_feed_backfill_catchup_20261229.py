"""Backfill that progresses but never catches up (live 2026-12-29).

Live evidence: after a process restart /ready went green, then
BTCUSDT alone was degraded again with the last REST backfill
SUCCEEDED and another backfill running for the same symbol, WS
connected, no unrecovered gap and no consecutive failures visible --
a backfill advancing page by page without catching the live head,
while /ready stayed 503 on alert_degraded_symbols alone.

Mechanism in the old code: collapsed pages slept a fixed pace AFTER
REST latency (throughput below a busy symbol's agg rate), the REST
loop paged until a short page (the moving live head) instead of the
fixed distance to the buffered live ticks, the buffered backlog then
flushed tick-by-tick into the consumer queues, and the escalation
cap judged only failed attempts, so a progressing chase had no exit.

Fix under test: fixed REST target (buffer start), pace as a minimum
interval between page starts, large buffered backlogs flush as
collapsed windows, and an announced episode bound (300s age /
page-cap distance) that declares the gap unrecovered and resumes
from the observed live head even while progressing.

Sizes are BTC-scale simulations (pages of 1000 agg ids, backlogs of
tens of thousands, live head advancing 2000 ids per REST page --
faster than the 1000-id page), declared as simulation: no live agg
rate was measurable from the test environment (Binance REST answers
451 from its egress), so no live rate is claimed.
"""
import asyncio
import time

import pytest

from capitalguard.infrastructure.market.ws_client import (
    BinanceSpotWSClient, BinanceWSClient)

pytestmark = pytest.mark.asyncio

BTC_PRICE = 87_000.0  # simulation price level only, not a live quote


class _Collector:
    def __init__(self):
        self.payloads = []

    async def __call__(self, payload):
        self.payloads.append(payload)

    def controls(self):
        return [p for p in self.payloads if "control" in p]

    def ticks(self):
        return [p for p in self.payloads if "agg_id" in p]


def _tick(agg_id, price=BTC_PRICE):
    return {"symbol": "BTCUSDT", "price": price,
            "venue_ts": 1_700_000_000_000 + agg_id, "agg_id": agg_id}


async def _wait_for(predicate, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


async def test_fixed_target_catches_up_while_live_head_outruns_pages():
    """Live head advances 2000 ids per REST page (page = 1000): the
    old short-page loop could never terminate. With the fixed buffer
    target, 20 pages cover the 19,999-id distance, the ~40k buffered
    backlog flushes as collapsed windows, and resync_done verifies
    continuity to the observed head."""
    client = BinanceWSClient(rest_get=None)
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0.001
    seen = _Collector()
    client.handler = seen
    calls = {"n": 0}
    live_next = {"id": 20_011}

    async def rest(symbol, from_id, limit):
        calls["n"] += 1
        # Live stream keeps running faster than paging: 2000 new
        # buffered ticks per page fetched.
        for _ in range(2000):
            await client._route_tick(_tick(live_next["id"]))
            live_next["id"] += 1
        return [{"a": i, "p": str(BTC_PRICE + (i % 50)),
                 "T": 1_700_000_000_000 + i}
                for i in range(from_id, from_id + limit)]

    client._rest_get = rest
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(20_010))  # gap; buffer starts here
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_done"
                        for p in seen.controls()))
        assert calls["n"] == 20  # fixed distance only, no head chase
        assert "BTCUSDT" not in client._degraded
        head = live_next["id"] - 1
        assert client._last_agg_id["BTCUSDT"] == head
        assert client._observed_head["BTCUSDT"] == head
        assert not any(p.get("control") == "resync_gap_unrecovered"
                       for p in seen.controls())
        # Backlog flushed collapsed: far fewer payloads than ticks,
        # windows account for the buffered ids, extremes kept.
        windows = [p for p in seen.ticks() if p.get("window")]
        assert windows
        assert sum(p["window"] for p in windows) >= 40_000
        # 5 exact pages (5000) + collapsed windows for the rest of
        # the ~60k ids covered: not tick-by-tick.
        assert len(seen.ticks()) < 5_200
        # Next live tick passes live, chain intact.
        await client._route_tick(_tick(head + 1))
        assert seen.ticks()[-1]["agg_id"] == head + 1
        assert seen.ticks()[-1]["replay"] is False
    finally:
        await client.stop()


async def test_distance_bound_declares_unrecovered_without_paging():
    """A REST distance beyond the announced cap (300 pages x 1000)
    declares the gap unrecovered immediately -- no REST call, no
    minutes of paging toward a declaration -- and live evaluation
    resumes from the observed head."""
    calls = {"n": 0}

    async def rest(symbol, from_id, limit):
        calls["n"] += 1
        return []

    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(400_010))  # distance ~400k ids
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_gap_unrecovered"
                        for p in seen.controls()))
        assert calls["n"] == 0
        assert "BTCUSDT" not in client._degraded
        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["reason_code"] == "BACKFILL_DISTANCE"
        assert record["watermark_agg_id"] == 10
        assert record["observed_head_agg_id"] == 400_010
        assert client._last_agg_id["BTCUSDT"] == 400_010
        assert not any(p.get("control") == "resync_done"
                       for p in seen.controls())
        await client._route_tick(_tick(400_011))
        assert seen.ticks()[-1]["agg_id"] == 400_011
        assert seen.ticks()[-1]["replay"] is False
    finally:
        await client.stop()


async def test_episode_deadline_cuts_progressing_backfill():
    """Pages keep succeeding and the watermark keeps advancing, but
    the episode passes its announced age bound: the gap is declared
    unrecovered instead of chasing on. Bound/pace shrunk on the
    instance, like the existing retry-constant tests."""
    calls = {"n": 0}

    async def rest(symbol, from_id, limit):
        calls["n"] += 1
        return [{"a": i, "p": str(BTC_PRICE), "T": 1_700_000_000_000 + i}
                for i in range(from_id, from_id + limit)]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_PAGE_LIMIT = 100
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0.02
    client._BACKFILL_EPISODE_MAX_SECONDS = 0.05
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(5_010))  # 4,999-id distance, 50 pages
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_gap_unrecovered"
                        for p in seen.controls()))
        assert calls["n"] < 50  # cut while progressing, not completed
        assert "BTCUSDT" not in client._degraded
        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["reason_code"] == "BACKFILL_DEADLINE"
        assert record["observed_head_agg_id"] == 5_010
        assert client._last_agg_id["BTCUSDT"] == 5_010
        assert not any(p.get("control") == "resync_done"
                       for p in seen.controls())
        await client._route_tick(_tick(5_011))
        assert seen.ticks()[-1]["replay"] is False
    finally:
        await client.stop()


async def test_pace_is_min_interval_not_added_after_rest_latency():
    """Collapsed page starts are spaced by the pace, with REST
    latency counting toward it: starts ~pace apart, never
    pace+latency apart."""
    starts = []

    async def rest(symbol, from_id, limit):
        starts.append(time.monotonic())
        await asyncio.sleep(0.05)  # REST latency
        return [{"a": i, "p": str(BTC_PRICE), "T": 1_700_000_000_000 + i}
                for i in range(from_id, min(from_id + limit, 200))]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_PAGE_LIMIT = 10
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 1
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0.08
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(200))
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_done"
                        for p in seen.controls()))
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        collapsed_gaps = gaps[2:]  # after exact + first collapsed page
        assert collapsed_gaps
        assert all(0.075 <= g < 0.115 for g in collapsed_gaps), gaps
    finally:
        await client.stop()


async def test_spot_distance_bound_matches_its_pace():
    """Spot: 100 collapsed pages x 1000 ids at 3s pace is the same
    300s episode bound; a larger distance declares at once."""
    assert (BinanceSpotWSClient._BACKFILL_MAX_PAGES_COLLAPSED
            * BinanceSpotWSClient._BACKFILL_COLLAPSED_PAGE_PACE
            <= BinanceSpotWSClient._BACKFILL_EPISODE_MAX_SECONDS)
    assert (BinanceWSClient._BACKFILL_MAX_PAGES_COLLAPSED
            * BinanceWSClient._BACKFILL_COLLAPSED_PAGE_PACE
            <= BinanceWSClient._BACKFILL_EPISODE_MAX_SECONDS)

    async def rest(symbol, from_id, limit):
        raise AssertionError("REST must not be called past the bound")

    client = BinanceSpotWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(_tick(10))
        await client._route_tick(_tick(150_010))  # > 100k Spot bound
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_gap_unrecovered"
                        for p in seen.controls()))
        record = client.diagnostics()["last_unrecovered_gap"]
        assert record["market"] == "Spot"
        assert record["reason_code"] == "BACKFILL_DISTANCE"
        assert "BTCUSDT" not in client._degraded
    finally:
        await client.stop()
