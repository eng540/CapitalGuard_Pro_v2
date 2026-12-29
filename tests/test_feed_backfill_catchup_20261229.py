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

from capitalguard.infrastructure.market.aggtrades_budget import (
    aggtrades_budget, configure_aggtrades_budget)
from capitalguard.infrastructure.market.ws_client import (
    BinanceSpotWSClient, BinanceWSClient)
from tests.test_reconcile_independent_session import registry  # noqa: F401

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
    configure_aggtrades_budget("FUTURES", calls_per_minute=600_000,
                               burst_calls=10_000)  # budget not under test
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
    configure_aggtrades_budget("FUTURES", calls_per_minute=600_000,
                               burst_calls=10_000)  # pace under test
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


# ── Reviewer HOLD 2026-12-29, cause 2: shared REST weight budget ──────

async def test_shared_budget_arithmetic_keeps_declared_margin():
    """Per-symbol pace alone spends the whole venue limit with two
    symbols (2 x 60 calls/min x 20 weight = 2400). The shared budget
    caps sustained spend at half the Futures limit and the worst
    rolling minute (burst + refill) at 1300/2400; Spot, a separate
    venue limit (6000/min, weight 4), caps at 160 sustained / 172
    worst minute."""
    for cls, market, sustained, worst in (
            (BinanceWSClient, "FUTURES", 1200, 1300),
            (BinanceSpotWSClient, "SPOT", 160, 172)):
        budget = aggtrades_budget(market)
        assert budget.calls_per_minute * budget.weight == sustained
        assert (budget.calls_per_minute
                + budget.burst_calls) * budget.weight == worst
        assert worst < budget.weight_limit_per_minute
        # The WS client mirrors are the same declared numbers.
        assert cls._REST_BUDGET_CALLS_PER_MINUTE == budget.calls_per_minute
        assert cls._AGGTRADES_WEIGHT == budget.weight
    assert aggtrades_budget("FUTURES").weight_limit_per_minute == 2400
    assert aggtrades_budget("SPOT").weight_limit_per_minute == 6000
    # Third round: the Spot budget splits inside the same totals --
    # bulk 24/min + burst 2 (Spot paging pace alone is 20/min, so
    # backfill is not slowed) and a reserved price-read lane of
    # 16/min + burst 1 bulk callers can never spend. Lane sums are
    # exactly the declared sustained/worst-minute totals above.
    spot = aggtrades_budget("SPOT")
    assert spot.bulk_calls_per_minute == 24.0
    assert spot.bulk_burst_calls == 2
    assert spot.reserved_calls_per_minute == 16.0
    assert spot.reserved_burst_calls == 1
    assert (spot.bulk_calls_per_minute
            + spot.reserved_calls_per_minute) == spot.calls_per_minute
    assert spot.bulk_burst_calls + spot.reserved_burst_calls \
        == spot.burst_calls
    futures = aggtrades_budget("FUTURES")
    assert futures.reserved_calls_per_minute == 0.0
    assert futures.bulk_calls_per_minute == futures.calls_per_minute


async def test_two_symbols_share_one_rest_budget():
    """Two symbols paging concurrently draw from ONE budget: combined
    admissions never exceed burst + refill, so elapsed time proves
    sharing (a per-symbol budget would finish roughly twice as fast)."""
    starts = []

    async def rest(symbol, from_id, limit):
        starts.append((symbol, time.monotonic()))
        return [{"a": i, "p": str(BTC_PRICE), "T": 1_700_000_000_000 + i}
                for i in range(from_id, from_id + limit)]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_PAGE_LIMIT = 10
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    # Shrunk budget, same shape: burst 2, refill 10 calls/s shared.
    configure_aggtrades_budget("FUTURES", calls_per_minute=600.0,
                               burst_calls=2)
    seen = _Collector()
    client.handler = seen
    try:
        t0 = time.monotonic()
        for symbol in ("BTCUSDT", "ETHUSDT"):
            await client._route_tick(
                {"symbol": symbol, "price": BTC_PRICE,
                 "venue_ts": 1_700_000_000_000, "agg_id": 10})
            await client._route_tick(
                {"symbol": symbol, "price": BTC_PRICE,
                 "venue_ts": 1_700_000_000_100, "agg_id": 100})
        assert await _wait_for(
            lambda: sum(1 for p in seen.controls()
                        if p.get("control") == "resync_done") == 2)
        elapsed = time.monotonic() - t0
        # 9 pages per symbol (ids 11..100 at 10/page, target 99) = 18
        # calls; burst 2 + 10/s refill => last admission >= 1.5s out.
        # Per-symbol budgets would admit the last call by ~0.7s.
        assert len(starts) == 18, starts
        assert {s for s, _ in starts} == {"BTCUSDT", "ETHUSDT"}
        assert elapsed >= 1.4, elapsed
        # No rolling 1s window admits more than burst + refill + 1.
        times = sorted(t for _, t in starts)
        for i, t in enumerate(times):
            in_window = sum(1 for u in times if t <= u < t + 1.0)
            assert in_window <= 2 + 10 + 1, (i, in_window)
    finally:
        await client.stop()


async def test_named_aggtrades_paths_share_the_one_venue_budget(monkeypatch):
    """Cause 2, second + third rounds: the budget used to live on
    each WS client, while BinancePricing.get_timed_spot_price and
    BinanceClient.fetch_agg_trades (IntraCandleResolver) called
    aggTrades REST outside it; then the price read queued unbounded
    behind bulk reservations. Now every named path draws from the
    one Spot budget, split into a bulk lane (backfill paging +
    fetch_agg_trades) and a reserved price-read lane bulk cannot
    spend. Shrunk budget, same shape: total 15 calls/s burst 3,
    reserved 5/s burst 1, bulk 10/s burst 2. Bulk paths wait on
    each other; the price read does not wait on bulk, only on its
    own lane. Futures is a separate venue limit."""
    from datetime import datetime, timedelta, timezone

    import capitalguard.infrastructure.market.binance_client as bc_module
    from capitalguard.infrastructure.market.binance_client import BinanceClient
    from capitalguard.infrastructure.pricing.binance import BinancePricing

    class _Response:
        status_code = 200
        headers = {}
        is_success = True

        def __init__(self, rows):
            self._rows = rows

        def json(self):
            return self._rows

        def raise_for_status(self):
            return None

    now_ms = int(time.time() * 1000)
    row = {"a": 7, "p": "100.5", "T": now_ms}

    class _PricingClient:
        is_closed = False

        async def get(self, url, params=None, timeout=None):
            assert "aggTrades" in url
            return _Response([row])

    monkeypatch.setattr(BinancePricing, "_client", _PricingClient())

    class _Gate:
        def remaining_seconds(self):
            return None

    monkeypatch.setattr(bc_module, "_throttle_store", lambda: _Gate())
    monkeypatch.setattr(
        BinanceClient, "_get_with_deadline",
        classmethod(lambda cls, url, **kw: _Response([row])))

    start = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    end = start + timedelta(seconds=30)
    client = BinanceClient()

    async def timed_spot():
        t0 = time.monotonic()
        quote = await BinancePricing.get_timed_spot_price("BTCUSDT")
        assert quote is not None
        return time.monotonic() - t0

    async def fetch(market):
        t0 = time.monotonic()
        trades = await asyncio.to_thread(
            client.fetch_agg_trades, symbol="BTCUSDT", start=start,
            end=end, market=market)
        assert len(trades) == 1
        return time.monotonic() - t0

    def shrunk_spot():
        configure_aggtrades_budget(
            "SPOT", calls_per_minute=900.0, burst_calls=3,
            reserved_calls_per_minute=300.0, reserved_burst_calls=1)

    # fetch_agg_trades drains the bulk burst; the next bulk call
    # waits for the bulk refill, the price read does not wait at
    # all -- its reserved lane was never bulk's to spend.
    shrunk_spot()
    assert await fetch("SPOT") < 0.1
    assert await fetch("SPOT") < 0.1
    assert await fetch("SPOT") >= 0.08
    assert await timed_spot() < 0.1
    # A second price read waits on its OWN lane's refill (5/s).
    assert await timed_spot() >= 0.15
    # Futures does not wait on the drained Spot budget.
    assert await fetch("FUTURES") < 0.1

    # The Spot WS client's backfill admission is the same bulk lane:
    # two admissions drain it and fetch_agg_trades waits, while the
    # price read still goes straight through.
    shrunk_spot()
    await BinanceSpotWSClient()._acquire_rest_budget()
    await BinanceSpotWSClient()._acquire_rest_budget()
    assert await fetch("SPOT") >= 0.08
    assert await timed_spot() < 0.1


async def test_price_read_not_starved_by_backfill_reservations(monkeypatch):
    """Cause 2, third round, contention: a running Spot backfill
    reserves bulk tokens far into the future (the reservation queue
    is unbounded), and the timed price read used to queue behind
    all of them before its 4s timeout even started. With the
    reserved lane it answers immediately despite a deep bulk
    backlog; and when its own lane is drained, its wait is bounded
    by its timeout -- it refuses fast, sends nothing, and spends
    no token doing so."""
    from capitalguard.infrastructure.pricing.binance import BinancePricing

    now_ms = int(time.time() * 1000)
    row = {"a": 7, "p": "100.5", "T": now_ms}
    http_calls = {"n": 0}

    class _Response:
        is_success = True

        def json(self):
            return [row]

    class _PricingClient:
        is_closed = False

        async def get(self, url, params=None, timeout=None):
            http_calls["n"] += 1
            return _Response()

    monkeypatch.setattr(BinancePricing, "_client", _PricingClient())

    # Shrunk shape: bulk 6/s burst 2, reserved 4/s burst 1.
    configure_aggtrades_budget(
        "SPOT", calls_per_minute=600.0, burst_calls=3,
        reserved_calls_per_minute=240.0, reserved_burst_calls=1)
    budget = aggtrades_budget("SPOT")
    # A backfill backlog: 30 bulk reservations, the last ~4.7s out.
    backlog = [asyncio.ensure_future(budget.acquire())
               for _ in range(30)]
    try:
        await asyncio.sleep(0.05)  # let every reservation land
        t0 = time.monotonic()
        quote = await BinancePricing.get_timed_spot_price("BTCUSDT")
        elapsed = time.monotonic() - t0
        assert quote is not None
        assert elapsed < 0.5, elapsed  # not queued behind the backlog
        assert not all(task.done() for task in backlog)
    finally:
        for task in backlog:
            task.cancel()
        await asyncio.gather(*backlog, return_exceptions=True)

    # Own lane drained (reserved refill 2/s): a read whose bound
    # (half its 0.6s timeout) is shorter than the refill wait
    # refuses immediately, sends no HTTP call, and spends no token
    # -- after the refill the next read goes straight through.
    configure_aggtrades_budget(
        "SPOT", calls_per_minute=600.0, burst_calls=3,
        reserved_calls_per_minute=120.0, reserved_burst_calls=1)
    assert await BinancePricing.get_timed_spot_price("BTCUSDT") is not None
    calls_before = http_calls["n"]
    t0 = time.monotonic()
    refused = await BinancePricing.get_timed_spot_price(
        "BTCUSDT", timeout=0.6)
    assert refused is None
    assert time.monotonic() - t0 < 0.3
    assert http_calls["n"] == calls_before  # nothing was sent
    await asyncio.sleep(0.55)  # reserved refill (2/s) lands
    t0 = time.monotonic()
    assert await BinancePricing.get_timed_spot_price("BTCUSDT") is not None
    assert time.monotonic() - t0 < 0.2  # refusal spent no token


async def test_reserved_admission_reports_wait_and_keeps_timeout(
        monkeypatch):
    """CI on 126a94c: a no-wait reserved admission still deducted
    its own scheduling jitter from the HTTP timeout, breaking the
    caller's exact-timeout contract (3.99999... instead of 4.0).
    acquire_reserved now reports the seconds waited: 0.0 immediate,
    None refused, >0 queued -- and the price read passes its
    timeout through unchanged when nothing waited."""
    from capitalguard.infrastructure.pricing.binance import BinancePricing

    configure_aggtrades_budget(
        "SPOT", calls_per_minute=1200.0, burst_calls=3,
        reserved_calls_per_minute=600.0, reserved_burst_calls=1)
    budget = aggtrades_budget("SPOT")
    assert await budget.acquire_reserved(max_wait=1.0) == 0.0
    # Lane drained (refill 10/s): a bound below the refill wait is
    # refused as None; a bound above it waits and reports >0.
    assert await budget.acquire_reserved(max_wait=0.01) is None
    assert await budget.acquire_reserved(max_wait=1.0) > 0

    now_ms = int(time.time() * 1000)
    seen_timeouts = []

    class _Response:
        is_success = True

        def json(self):
            return [{"a": 7, "p": "100.5", "T": now_ms}]

    class _PricingClient:
        is_closed = False

        async def get(self, url, params=None, timeout=None):
            seen_timeouts.append(timeout)
            return _Response()

    monkeypatch.setattr(BinancePricing, "_client", _PricingClient())
    configure_aggtrades_budget(
        "SPOT", calls_per_minute=1200.0, burst_calls=3,
        reserved_calls_per_minute=600.0, reserved_burst_calls=1)
    assert await BinancePricing.get_timed_spot_price("BTCUSDT") is not None
    assert seen_timeouts == [4.0]  # unchanged: nothing waited


# ── Reviewer HOLD 2026-12-29, cause 3: window order preserved ─────────

class _Life:
    async def close_recommendation_async(self, **kw):
        return None


async def _collapsed_window_payload(prices):
    """One collapsed REST page carrying `prices` (ids 11..), emitted by
    the real client; returns its window payload."""
    base_ts = int(time.time() * 1000)

    async def rest(symbol, from_id, limit):
        return [{"a": 11 + i, "p": str(p), "T": base_ts + i}
                for i, p in enumerate(prices)]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(
            {"symbol": "BTCUSDT", "price": 100.0, "venue_ts": base_ts - 1,
             "agg_id": 10})
        await client._route_tick(
            {"symbol": "BTCUSDT", "price": 100.0,
             "venue_ts": base_ts + len(prices), "agg_id": 11 + len(prices)})
        assert await _wait_for(
            lambda: any(p.get("control") == "resync_done"
                        for p in seen.controls()))
        windows = [p for p in seen.ticks() if p.get("window")]
        assert len(windows) == 1
        return windows[0]
    finally:
        await client.stop()


async def _evaluate_window(window):
    """Feed the window through the real AlertService router/worker with
    a LONG trigger (entry 100, stop 95, target 105); return the
    (high, low) of every core evaluation in order."""
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    calls = []
    svc._evaluate_core_triggers = AsyncMock(
        side_effect=lambda *a, **k: calls.append(a) or [])
    svc.active_triggers = {"BTCUSDT:Futures": [{
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
        "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "processed_events": {"ACTIVATED"},
        "profit_stop_mode": "NONE", "profit_stop_active": False}]}
    svc.streamer = SimpleNamespace(
        replay_snapshot={"BTCUSDT:Futures": {1}})
    payload = {**window, "market": "Futures"}
    task = asyncio.ensure_future(svc._route_ticks())
    try:
        await svc.price_queue.put(payload)
        await asyncio.wait_for(svc.price_queue.join(), 5)
        await asyncio.wait_for(
            svc._symbol_queues["BTCUSDT:Futures"].join(), 5)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return [(a[1], a[2]) for a in calls]  # (high, low) per evaluation


async def _feed_window_to_real_lifecycle(
        registry, window, *, side="LONG", entry="100", stop="95",
        targets=None, trailing_distance=None):
    """One collapsed window through the REAL router/worker, trigger
    index, core evaluator and lifecycle (SQLite rows); defaults LONG
    entry 100, stop 95, one 100% target at 105. Returns (event
    types+reasons, closed exit price). Nothing in the evaluation
    path is replaced."""
    from decimal import Decimal

    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)
    from tests.test_alert_loop_lifecycle_e2e import _Env

    env = _Env(registry, side, RecommendationStatusEnum.ACTIVE,
               entry, stop,
               targets or [{"price": "105", "close_percent": 100}], True)
    if trailing_distance is not None:
        rec = env.rec()
        rec.profit_stop_mode = "TRAILING"
        rec.profit_stop_active = True
        rec.profit_stop_trailing_value = Decimal(str(trailing_distance))
        rec.profit_stop_trailing_unit = "price_distance"
        env.s.commit()
    await env.start()
    try:
        await env.svc.price_queue.put({**window, "market": "Futures"})
        await asyncio.wait_for(env.svc.price_queue.join(), 5)
        queue = env.svc._symbol_queues.get("BTCUSDT:Futures")
        if queue is not None:
            await asyncio.wait_for(queue.join(), 5)
        for task in list(env.rebuild_tasks):
            await asyncio.wait_for(task, 5)
        rec = env.rec()
        assert rec.status == RecommendationStatusEnum.CLOSED, env.events()
        return env.events(), Decimal(str(rec.exit_price))
    finally:
        await env.stop()


async def test_single_leg_window_target_first_vs_stop_first(registry):
    """Reviewer example, end to end: LONG target 105 / stop 95, ONE
    monotonic leg. Falling 110 -> 90 reaches the target first, so the
    target closes it and no stop is recorded; rising 90 -> 110 reaches
    the stop first. A single-leg window used to skip leg expansion, so
    one (high, low) evaluation chose the stop in both directions."""
    from decimal import Decimal

    falling = await _collapsed_window_payload([110.0, 90.0])
    assert len(falling["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, falling)
    assert exit_price == Decimal("105"), events
    assert not any(reason == "SL_HIT" for _t, reason in events), events
    assert any(t.startswith("TP") or reason == "TP_HIT"
               for t, reason in events), events

    rising = await _collapsed_window_payload([90.0, 110.0])
    assert len(rising["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, rising)
    assert exit_price == Decimal("95"), events
    assert any(reason == "SL_HIT" for _t, reason in events), events
    assert not any(t.startswith("TP") for t, _r in events), events


async def test_multi_leg_window_crossing_order_end_to_end(registry):
    """The two-leg orders from the previous head, now proven on the
    real evaluator/lifecycle instead of a replaced evaluator."""
    from decimal import Decimal

    stop_first = await _collapsed_window_payload([100.0, 90.0, 110.0])
    assert len(stop_first["legs"]) == 2
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, stop_first)
    assert exit_price == Decimal("95"), events
    assert any(reason == "SL_HIT" for _t, reason in events), events
    assert not any(t.startswith("TP") for t, _r in events), events

    target_first = await _collapsed_window_payload([100.0, 110.0, 90.0])
    assert len(target_first["legs"]) == 2
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, target_first)
    assert exit_price == Decimal("105"), events
    assert not any(reason == "SL_HIT" for _t, reason in events), events


async def test_endpoint_level_leg_target_first_vs_stop_first(registry):
    """Reviewer example, third round, end to end: entry 80, target
    110, stop 90, ONE leg falling 110 -> 90. Both levels are leg
    ENDPOINTS, so no strictly-inside split happened and the single
    segment chose the stop; the path reaches the target first, so
    the target closes it. Mirror: LONG entry 100, stop 90, target
    110, rising 90 -> 110 starts on the stop, so the stop closes
    it and no target is recorded."""
    from decimal import Decimal

    falling = await _collapsed_window_payload([110.0, 90.0])
    assert len(falling["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, falling, entry="80", stop="90",
        targets=[{"price": "110", "close_percent": 100}])
    assert exit_price == Decimal("110"), events
    assert not any(reason == "SL_HIT" for _t, reason in events), events
    assert any(t.startswith("TP") or reason == "TP_HIT"
               for t, reason in events), events

    rising = await _collapsed_window_payload([90.0, 110.0])
    assert len(rising["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, rising, entry="100", stop="90",
        targets=[{"price": "110", "close_percent": 100}])
    assert exit_price == Decimal("90"), events
    assert any(reason == "SL_HIT" for _t, reason in events), events
    assert not any(t.startswith("TP") for t, _r in events), events


async def test_trailing_stop_ratchets_at_leg_peak_before_descent(registry):
    """Reviewer example, third round, end to end: LONG entry 100,
    stop 90, trailing distance 10, ONE leg falling 120 -> 100. The
    120 peak raises the stop to 110, but the leg evaluated as one
    segment judged the descent against the old 90 stop, so the
    raised stop never fired inside the window. The peak now
    evaluates first, the strategy ratchets to 110, and the descent
    closes at 110. Mirror SHORT: entry 100, stop 110, distance 10,
    rising 80 -> 100 lowers the stop to 90 at the trough and the
    ascent closes at 90."""
    from decimal import Decimal

    falling = await _collapsed_window_payload([120.0, 100.0])
    assert len(falling["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, falling, entry="100", stop="90",
        targets=[{"price": "130", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("110"), events
    assert any(reason == "SL_HIT" for _t, reason in events), events
    assert not any(t.startswith("TP") for t, _r in events), events

    rising = await _collapsed_window_payload([80.0, 100.0])
    assert len(rising["legs"]) == 1
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, rising, side="SHORT", entry="100", stop="110",
        targets=[{"price": "70", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("90"), events
    assert any(reason == "SL_HIT" for _t, reason in events), events
    assert not any(t.startswith("TP") for t, _r in events), events


async def test_trailing_candidate_is_per_leg_not_window_extreme(registry):
    """Reviewer example, fourth round, end to end: LONG entry 100,
    stop 90, trailing distance 10, path 120 -> 100 -> 130 -> 110.
    The FIRST leg's 120 peak raises the stop to 110 and its descent
    closes there; the later, higher 130 peak must not move the first
    leg's split level to 120 (130 - 10), which closed the first leg
    at its 100 far close. Exactly one SL close, at 110. Mirror
    SHORT: entry 100, stop 110, distance 10, path 80 -> 100 -> 70
    -> 90; the first trough 80 lowers the stop to 90 and the ascent
    closes there, not at 100 via the later 70 trough's candidate."""
    from decimal import Decimal

    path = await _collapsed_window_payload([120.0, 100.0, 130.0, 110.0])
    assert len(path["legs"]) == 3, path["legs"]
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, path, entry="100", stop="90",
        targets=[{"price": "140", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("110"), events
    assert sum(1 for _t, reason in events if reason == "SL_HIT") == 1, events
    assert not any(t.startswith("TP") for t, _r in events), events

    mirror = await _collapsed_window_payload([80.0, 100.0, 70.0, 90.0])
    assert len(mirror["legs"]) == 3, mirror["legs"]
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, mirror, side="SHORT", entry="100", stop="110",
        targets=[{"price": "60", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("90"), events
    assert sum(1 for _t, reason in events if reason == "SL_HIT") == 1, events
    assert not any(t.startswith("TP") for t, _r in events), events


async def test_trailing_candidate_keeps_running_peak_over_lower_peak(
        registry):
    """Sequential running extreme: LONG entry 100, stop 90, distance
    10, path 130 -> 122 -> 125 -> 110. The 130 peak raises the stop
    to 120; the first descent stops at 122, and the later LOWER 125
    peak must not lower the split candidate to 115 -- the final
    descent closes at the ratcheted 120, exactly one SL close.
    Mirror SHORT: 70 -> 78 -> 75 -> 90 closes at 80, not 85."""
    from decimal import Decimal

    path = await _collapsed_window_payload([130.0, 122.0, 125.0, 110.0])
    assert len(path["legs"]) == 3, path["legs"]
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, path, entry="100", stop="90",
        targets=[{"price": "140", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("120"), events
    assert sum(1 for _t, reason in events if reason == "SL_HIT") == 1, events

    mirror = await _collapsed_window_payload([70.0, 78.0, 75.0, 90.0])
    assert len(mirror["legs"]) == 3, mirror["legs"]
    events, exit_price = await _feed_window_to_real_lifecycle(
        registry, mirror, side="SHORT", entry="100", stop="110",
        targets=[{"price": "60", "close_percent": 100}],
        trailing_distance="10")
    assert exit_price == Decimal("80"), events
    assert sum(1 for _t, reason in events if reason == "SL_HIT") == 1, events


async def test_window_without_level_inside_evaluates_once():
    """No live level inside the window range: single window evaluation,
    no leg expansion spent (catch-up speed unchanged)."""
    window = await _collapsed_window_payload([102.0, 103.0, 102.5, 103.5])
    assert len(window["legs"]) >= 2
    evals = await _evaluate_window(window)
    assert len(evals) == 1, evals
