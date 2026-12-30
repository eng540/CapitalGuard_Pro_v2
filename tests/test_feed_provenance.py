"""Feed provenance union candidate: venue correctness, stream integrity, fail-closed execution.

Synthetic loads only: no test here asserts anything about Binance's real message
rates or peak capacity. The 10s deployed-host observation is evidence of schema
and reachability, never a sizing bound.
"""
import asyncio
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService, RecommendationStatusEnum
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.market.ws_client import BinanceSpotWSClient, BinanceWSClient
from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
from capitalguard.interfaces.telegram import ui_texts

pytestmark = pytest.mark.asyncio


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

class _Collector:
    def __init__(self):
        self.payloads = []

    async def __call__(self, payload):
        self.payloads.append(payload)


class _FakeCache:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.set_calls = []

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ttl=None):
        self.set_calls.append((key, value, ttl))
        self.values[key] = value


def _tick(symbol="BTCUSDT", price=100.0, agg_id=1, venue_ts=1000):
    return {"symbol": symbol, "price": price, "venue_ts": venue_ts, "agg_id": agg_id}


def _payload(symbol="BTCUSDT", agg_id=1, **kw):
    d = {
        "e": "aggTrade", "s": symbol, "a": agg_id, "p": "100.5", "q": "0.1",
        "T": 1700000000000 + agg_id, "m": False, "f": 1, "l": 2,
    }
    d.update(kw)
    return d


async def _drain(client):
    for _ in range(100):
        if not client._backfill_tasks:
            return
        await asyncio.wait(client._backfill_tasks, timeout=1)


# ─────────────────────────────────────────────────────────────────────────────
# ws_client: venue, parsing, dedupe, backfill
# ─────────────────────────────────────────────────────────────────────────────

async def test_ws_base_is_um_futures_market_stream():
    base = BinanceWSClient.BASE
    assert base.startswith("wss://fstream.binance.com")
    assert not base.startswith("wss://stream.binance.com")  # the old SPOT host is gone
    assert base.endswith("/market/stream")


async def test_parse_valid_aggtrade_with_and_without_optional_st():
    client = BinanceWSClient(rest_get=AsyncMock())
    with_st = client._parse_agg_trade(_payload(st=1))
    without_st = client._parse_agg_trade(_payload())
    for tick in (with_st, without_st):
        assert tick == {"symbol": "BTCUSDT", "price": 100.5, "venue_ts": 1700000000001, "agg_id": 1}
    assert client._rejects == {}


@pytest.mark.parametrize("mutation", [
    {"e": "trade"},          # wrong event type
    {"a": None},             # missing aggregate id
    {"T": None},             # missing trade time
    {"p": "0"},              # non-positive price
    {"p": "-1"},
    {"p": "NaN"},
    {"p": "Infinity"},
    {"p": "not-a-number"},   # unparseable price
    {"s": ""},               # missing symbol
])
async def test_parse_rejects_are_counted_and_never_emitted(mutation):
    client = BinanceWSClient(rest_get=AsyncMock())
    assert client._parse_agg_trade(_payload(**mutation)) is None
    assert sum(client._rejects.values()) == 1


async def test_first_tick_is_live_only_no_backfill():
    rest = AsyncMock(side_effect=AssertionError("backfill must not run for a new symbol"))
    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=5))
    assert [p["agg_id"] for p in seen.payloads if "agg_id" in p] == [5]
    assert seen.payloads[0]["replay"] is False
    rest.assert_not_called()


async def test_dedupe_and_out_of_order_dropped():
    client = BinanceWSClient(rest_get=AsyncMock())
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=10))  # duplicate
    await client._route_tick(_tick(agg_id=9))   # out of order
    await client._route_tick(_tick(agg_id=11))  # contiguous next
    assert [p["agg_id"] for p in seen.payloads] == [10, 11]
    assert client._last_agg_id["BTCUSDT"] == 11


async def test_gap_triggers_backfill_replay_then_resync_done():
    rows = [
        {"a": 11, "p": "101", "T": 1001},
        {"a": 12, "p": "102", "T": 1002},
    ]
    rest = AsyncMock(return_value=rows)
    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen

    await client._route_tick(_tick(agg_id=10))
    # agg 13 arrives while 11-12 are missing: buffered, backfill fills the hole.
    await client._route_tick(_tick(price=103.0, agg_id=13, venue_ts=1003))
    await _drain(client)

    kinds = [("ctl" if "control" in p else ("replay" if p["replay"] else "live"), p.get("control") or p["agg_id"]) for p in seen.payloads]
    assert kinds == [
        ("live", 10),
        ("ctl", "resync_start"),
        ("replay", 11),
        ("replay", 12),
        ("replay", 13),   # buffered live tick: emitted after backfill, snapshot-bounded
        ("ctl", "resync_done"),
    ]
    assert "BTCUSDT" not in client._degraded
    assert client._last_agg_id["BTCUSDT"] == 13
    rest.assert_awaited_once_with("BTCUSDT", 11, BinanceWSClient._BACKFILL_PAGE_LIMIT)


async def test_backfill_failure_keeps_symbol_degraded_and_never_silently_resumes():
    rest = AsyncMock(side_effect=RuntimeError("boom"))
    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen

    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))
    await _drain(client)

    assert "BTCUSDT" in client._degraded
    assert [p.get("control") for p in seen.payloads if "control" in p] == ["resync_start"]
    assert not any(p.get("replay") for p in seen.payloads if "agg_id" in p)
    assert client._backfill_not_before.get("BTCUSDT", 0) > 0


async def test_flush_verifies_continuity_not_pagination():
    """A backfill whose rows do not reach the buffered live head must fail and
    keep the symbol degraded — a short page is not proof of catching up."""
    rest = AsyncMock(return_value=[{"a": 11, "p": "101", "T": 1001}])  # id 12 missing server-side
    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))  # buffer head 13; backfill stops at 11
    await _drain(client)
    assert "BTCUSDT" in client._degraded
    assert not any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p)
    assert [p["agg_id"] for p in seen.payloads if "agg_id" in p] == [10, 11]


async def test_concurrent_live_ticks_during_flush_leave_no_stuck_buffer():
    rest = AsyncMock(return_value=[{"a": 11, "p": "1", "T": 1}])
    client = BinanceWSClient(rest_get=rest)
    seen = _Collector()

    async def handler(payload):
        seen.payloads.append(payload)
        await asyncio.sleep(0)  # widen the interleaving window

    client.handler = handler
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=12))  # gap -> backfill 11, buffer [12]

    async def live():
        for a in range(13, 40):
            await client._route_tick(_tick(agg_id=a))
            await asyncio.sleep(0)

    await asyncio.gather(live(), *[t for t in list(client._backfill_tasks)])
    await asyncio.sleep(0.1)
    emitted = [p["agg_id"] for p in seen.payloads if "agg_id" in p]
    assert emitted == list(range(10, 40))  # every tick, in chain order, once
    assert "BTCUSDT" not in client._resync_buffers
    assert "BTCUSDT" not in client._degraded


async def test_retry_budget_is_bounded_and_single_timered():
    calls = {"n": 0}

    async def failing_rest(symbol, from_id, limit):
        calls["n"] += 1
        raise RuntimeError("down")

    client = BinanceWSClient(rest_get=failing_rest)
    client._BACKFILL_RETRY_SECONDS = 0.01
    client.handler = _Collector()
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=12))
    for _ in range(10):
        await asyncio.sleep(0.03)
        for a in range(13, 16):
            await client._route_tick(_tick(agg_id=a))
    assert calls["n"] <= BinanceWSClient._BACKFILL_MAX_FAILURES
    assert len(client._retry_timers) <= 1
    assert "BTCUSDT" in client._degraded
    assert not any(p.get("control") == "resync_done" for p in client.handler.payloads if "control" in p)


async def test_stop_cancels_listeners_and_backfill_tasks():
    started = asyncio.Event()

    async def hanging_rest(symbol, from_id, limit):
        started.set()
        await asyncio.Event().wait()

    client = BinanceWSClient(rest_get=hanging_rest)
    client.handler = _Collector()
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))
    await asyncio.wait_for(started.wait(), 2)
    assert client._backfill_tasks
    await client.stop()
    assert not client._backfill_tasks


async def test_unsubscribe_clears_symbol_state_and_emits_control():
    client = BinanceWSClient(rest_get=AsyncMock())
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    client.current_symbols = {"btcusdt"}
    assert client._last_agg_id.get("BTCUSDT") == 10
    await client.update_subscriptions([])  # not connected: queued path
    assert "BTCUSDT" not in client._last_agg_id
    assert {p.get("control") for p in seen.payloads if "control" in p} == {"unsubscribed"}


async def test_subscriptions_use_aggtrade_streams():
    client = BinanceWSClient(rest_get=AsyncMock())
    client.handler = _Collector()
    ws = AsyncMock()
    client.ws = ws
    client._connected = True
    await client.update_subscriptions(["BTCUSDT"])
    sent = ws.send.call_args_list[0].args[0]
    assert "btcusdt@aggTrade" in sent
    assert "kline" not in sent


# ─────────────────────────────────────────────────────────────────────────────
# price_service: single-venue reads, CG display-only, fail-closed execution
# ─────────────────────────────────────────────────────────────────────────────

async def test_ws_cache_read_never_crosses_venue(monkeypatch):
    fake = _FakeCache({"price:SPOT:BTCUSDT": 99.0})
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", fake)
    svc = PriceService()
    assert await svc._get_from_ws_cache("BTCUSDT", "Futures") is None  # no SPOT fallback
    assert await svc._get_from_ws_cache("BTCUSDT", "Spot") == 99.0


async def test_coingecko_price_never_written_to_venue_l1_key(monkeypatch):
    fake = _FakeCache()
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", fake)
    monkeypatch.setattr(
        "capitalguard.application.services.price_service.BinancePricing.get_price",
        AsyncMock(side_effect=RuntimeError("blocked")),
    )
    cg = SimpleNamespace(get_price=AsyncMock(return_value=123.0))
    monkeypatch.setattr(
        "capitalguard.application.services.price_service.CoinGeckoClient",
        lambda: cg,
    )
    svc = PriceService()
    price = await svc.get_cached_price("BTCUSDT", "Futures", force_refresh=True)
    assert price == 123.0
    # Display-only: L0 holds it; the L1 venue key must not.
    assert not any(call[0].startswith("price:FUTURES:") for call in fake.set_calls)
    assert svc._l0_key("BTCUSDT", "Futures") not in {c[0] for c in fake.set_calls}


async def test_execution_path_is_fail_closed_without_coingecko(monkeypatch):
    monkeypatch.setattr(
        "capitalguard.application.services.price_service.BinancePricing.get_price",
        AsyncMock(side_effect=RuntimeError("blocked")),
    )
    cg_cls = SimpleNamespace(side_effect=AssertionError("CoinGecko must not be consulted for execution"))
    monkeypatch.setattr(
        "capitalguard.application.services.price_service.CoinGeckoClient", cg_cls,
    )
    svc = PriceService()
    price = await svc.get_cached_price("BTCUSDT", "Futures", force_refresh=True, allow_coingecko=False)
    assert price is None


async def test_binance_rest_write_back_marks_venue_l1(monkeypatch):
    fake = _FakeCache()
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", fake)
    monkeypatch.setattr(
        "capitalguard.application.services.price_service.BinancePricing.get_price",
        AsyncMock(return_value=64000.0),
    )
    svc = PriceService()
    price = await svc.get_cached_price("BTCUSDT", "Futures", force_refresh=True)
    assert price == 64000.0
    assert ("price:FUTURES:BTCUSDT", 64000.0, 10) in fake.set_calls
    assert not any(call[0].startswith("price:SPOT:") for call in fake.set_calls)


# ─────────────────────────────────────────────────────────────────────────────
# AlertService router: control messages, degraded gate, snapshot replay
# ─────────────────────────────────────────────────────────────────────────────

class _Life:
    async def close_recommendation_async(self, **kw):
        return None


def _svc():
    svc = AlertService(_Life(), None, None, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc.core_eval_calls = []
    svc._evaluate_core_triggers = AsyncMock(side_effect=lambda *a, **k: svc.core_eval_calls.append(a) or [])
    return svc


def _trig(i=1):
    return {"id": i, "item_type": "recommendation", "user_id": "111", "status": "ACTIVE",
            "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("95"),
            "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
            "asset": "BTCUSDT", "market": "Futures", "processed_events": {"ACTIVATED"},
            "profit_stop_mode": "NONE", "profit_stop_active": False}


async def _run_router(svc, payloads, key="BTCUSDT:Futures", drain_workers=True):
    task = asyncio.ensure_future(svc._route_ticks())
    for p in payloads:
        await svc.price_queue.put(p)
    await asyncio.wait_for(svc.price_queue.join(), 5)
    if drain_workers and key in svc._symbol_queues:
        await asyncio.wait_for(svc._symbol_queues[key].join(), 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_router_writes_single_venue_cache_key_with_short_ttl(monkeypatch):
    fake = _FakeCache()
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", fake)
    svc = _svc()
    await _run_router(svc, [{"symbol": "BTCUSDT", "market": "Futures", "low": 1, "high": 1, "close": 1}])
    # The router only records the latest price; the flush loop owns the Redis write (same key, value and ttl as before).
    assert svc._price_cache_pending == {"price:FUTURES:BTCUSDT": 1.0}
    import capitalguard.application.services.alert_service as mod
    mod.PRICE_CACHE_FLUSH_INTERVAL_S, _old = 0.01, mod.PRICE_CACHE_FLUSH_INTERVAL_S
    try:
        flusher = asyncio.ensure_future(svc._price_cache_flush_loop())
        await asyncio.sleep(0.1)
        flusher.cancel()
        try:
            await flusher
        except asyncio.CancelledError:
            pass
    finally:
        mod.PRICE_CACHE_FLUSH_INTERVAL_S = _old
    assert fake.set_calls == [("price:FUTURES:BTCUSDT", 1.0, 10)]
    assert "BTCUSDT:Futures" in svc.symbol_tick_ages()


async def test_degraded_symbol_skips_evaluation_until_resync_done(monkeypatch):
    """Ordered gating: resync_start/resync_done travel through the worker queue
    in FIFO with the ticks they delimit; a live tick behind a resync_start is
    suspended until the worker consumes resync_done."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig()]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    tick = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    await _run_router(svc, [
        dict(tick),  # creates the worker; evaluated
        {"control": "resync_start", "symbol": "BTCUSDT", "gap_started_mono": 1.0},
        dict(tick),  # suspended: behind resync_start in the worker queue
    ])
    assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
    assert len(svc.core_eval_calls) == 1
    assert svc.streamer.replay_snapshot.get("BTCUSDT:Futures") == {1}  # horizon id set

    await _run_router(svc, [
        {"control": "resync_done", "symbol": "BTCUSDT"},
        dict(tick),
    ])
    assert svc.degraded_symbols() == []
    assert svc.streamer.replay_snapshot == {}
    assert len(svc.core_eval_calls) == 2


async def test_queued_replay_cycles_keep_their_own_horizon_until_worker_catches_up(monkeypatch, caplog):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    # Ordinary evaluation runs off-loop in a worker thread (its own loop),
    # so the gate must be thread-safe: an asyncio.Event set from the test
    # loop does not wake a waiter registered on the worker loop.
    entered, release = threading.Event(), threading.Event()
    evaluated = []
    svc.streamer = SimpleNamespace(replay_snapshot={})
    svc.active_triggers = {key: [_trig(i) for i in (1, 2, 3)]}
    svc._trigger_loaded = {("recommendation", i): (1, "fixture", stamp) for i, stamp in [(1, 1), (2, 20), (3, 40)]}

    async def evaluate(trigger, *args, **kwargs):
        if not entered.is_set():
            entered.set()
            await asyncio.to_thread(release.wait)
        evaluated.append((trigger["id"], args[0], svc.degraded_symbols()))
        return []

    svc._evaluate_core_triggers.side_effect = evaluate
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    first = {"control": "resync_start", "symbol": "BTCUSDT", "gap_started_mono": 10}
    second = {**first, "gap_started_mono": 30}
    done = {"control": "resync_done", "symbol": "BTCUSDT"}

    def replay(agg_id, price):
        return {**live, "replay": True, "venue_ts": 100, "agg_id": agg_id, "low": price, "high": price, "close": price}

    try:
        await _run_router(svc, [live], drain_workers=False)
        assert await asyncio.to_thread(entered.wait, 2)
        # A chain-checked straggler can arrive after completion and before the
        # next start. It stays out-of-band even while both episodes are queued.
        await _run_router(svc, [first, replay(11, 91), done, replay(12, 93),
                                second, replay(13, 92), done], drain_workers=False)
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        release.set()
        await _run_router(svc, [])
        assert [(i, price) for i, price, _ in evaluated[3:]] == [
            (1, 91), (1, 93), (2, 93), (3, 93), (1, 92), (2, 92),
        ]
        assert all(symbols == ["BTCUSDT"] for _, _, symbols in evaluated[3:])
        assert sum("without a horizon entry" in r.message for r in caplog.records) == 1  # straggler only
        assert svc.degraded_symbols() == []
    finally:
        release.set()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


@pytest.mark.parametrize(("market", "market_key"), [("Futures", "Futures"), ("Spot", "Spot"), ("Futures", "")])
async def test_open_resync_freezes_an_empty_horizon_for_a_key_loaded_later(monkeypatch, caplog, market, market_key):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = f"BTCUSDT:{market_key}"
    tick = {"symbol": "BTCUSDT", "market": market_key, "low": 99, "high": 99, "close": 99}
    replay = {**tick, "replay": True, "venue_ts": 100, "agg_id": 11}
    try:
        await _run_router(svc, [{**tick, "market": market, "control": "resync_start", "gap_started_mono": 10}], key=key)
        svc.active_triggers[key] = [dict(_trig(), market=market)]
        svc._trigger_loaded[("recommendation", 1)] = (1, "fixture", 20)
        await _run_router(svc, [replay], key=key)
        assert not svc.core_eval_calls
        assert not any("without a horizon entry" in r.message for r in caplog.records)
        await _run_router(svc, [{**tick, "market": market, "control": "resync_done"}, dict(replay, agg_id=12)], key=key)
        assert len(svc.core_eval_calls) == 1
        assert sum("without a horizon entry" in r.message for r in caplog.records) == 1
        assert svc.degraded_symbols() == []
    finally:
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_worker_with_no_remaining_triggers_drains_queued_resync_ack(monkeypatch):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    entered, release = threading.Event(), threading.Event()

    async def evaluate(*args, **kwargs):
        entered.set()
        await asyncio.to_thread(release.wait)
        return []

    svc._evaluate_core_triggers.side_effect = evaluate
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    try:
        await _run_router(svc, [live], drain_workers=False)
        assert await asyncio.to_thread(entered.wait, 2)
        queue = svc._symbol_queues[key]
        task = svc._symbol_workers[key]
        # A second ordinary tick reaches the queue before either control.
        # Its recommendation disappears before that tick reaches the worker.
        await _run_router(svc, [live, {**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}], drain_workers=False)
        svc.active_triggers.clear()
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        release.set()
        joined = asyncio.create_task(queue.join())
        done, _ = await asyncio.wait({task, joined}, return_when=asyncio.FIRST_COMPLETED, timeout=2)
        assert joined in done, "worker exited leaving ordered resync controls unconsumed"
        assert svc.degraded_symbols() == []
        assert not svc._pending_resync_completion
    finally:
        release.set()
        workers = list(svc._symbol_workers.values())
        if 'joined' in locals():
            workers.append(joined)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


@pytest.mark.parametrize("completion_already_routed", [False, True])
async def test_cancelled_waiting_worker_transfers_queued_resync_ack_to_new_worker(monkeypatch, completion_already_routed):
    from capitalguard.application.services import alert_service as alerts

    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    waiting = asyncio.Event()
    original_get = alerts._SymbolQueue.get

    async def first_get(q):
        if not waiting.is_set():
            waiting.set()
            await asyncio.Future()  # safely cancel before the queue pops a payload
        return await original_get(q)

    monkeypatch.setattr(alerts._SymbolQueue, "get", first_get)
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    try:
        await _run_router(svc, [live], drain_workers=False)
        await asyncio.wait_for(waiting.wait(), 2)
        queue = svc._symbol_queues[key]
        retired = svc._symbol_workers[key]
        earlier = {**live, "control": "resync_start"}
        done = {**live, "control": "resync_done"}
        queued = [earlier, done, earlier, {**live, "replay": True, "venue_ts": 100, "agg_id": 42}]
        if completion_already_routed:
            queued.append(done)
        await _run_router(svc, queued, drain_workers=False)
        assert bool(svc._pending_resync_completion) is completion_already_routed
        states = []
        svc._evaluate_core_triggers.side_effect = lambda *args, **kwargs: states.append(svc.degraded_symbols()) or []
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        retired.cancel()
        await asyncio.gather(retired, return_exceptions=True)
        assert svc._symbol_workers[key] is not retired
        assert svc._symbol_queues[key] is queue
        if not completion_already_routed:
            assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
            await _run_router(svc, [done])
        await asyncio.wait_for(queue.join(), 2)
        assert states == [["BTCUSDT"], ["BTCUSDT"]]  # only the latest ack may clear
        assert svc.degraded_symbols() == []
        assert not svc._pending_resync_completion
    finally:
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


@pytest.mark.parametrize("completion_already_routed", [False, True])
async def test_cancelled_inflight_worker_does_not_ack_or_repeat_uncertain_evaluation(monkeypatch, completion_already_routed):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    stop = MagicMock()
    svc._bg_loop = SimpleNamespace(is_running=lambda: True, stop=stop)

    async def evaluate(*args, **kwargs):
        started.set()
        try:
            # Evaluation started; its durable outcome is unproven while held.
            await asyncio.to_thread(release.wait)
        finally:
            finished.set()

    svc._evaluate_core_triggers.side_effect = evaluate
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    await _run_router(svc, [live], drain_workers=False)
    assert await asyncio.to_thread(started.wait, 2)
    controls = [{**live, "control": "resync_start"}]
    if completion_already_routed:
        controls.append({**live, "control": "resync_done"})
    await _run_router(svc, controls, drain_workers=False)
    worker = svc._symbol_workers[key]
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert str(worker.exception()) == "RESYNC_WORKER_OBSERVATION_UNSETTLED"
    stop.assert_called_once_with()
    assert svc._symbol_workers[key] is worker
    assert svc._evaluate_core_triggers.await_count == 1
    assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
    assert svc._pending_resync_completion == ({"BTCUSDT": {key}} if completion_already_routed else {})
    # Let the off-loop evaluation thread finish so teardown does not wait on it.
    release.set()
    assert await asyncio.to_thread(finished.wait, 2)


async def test_replay_evaluates_current_index_entries_for_horizon_ids(monkeypatch):
    """The horizon is a set of ids; evaluation uses the CURRENT committed index
    entry (stale copies would re-open the MON race the review caught)."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    current_trig = _trig(1)
    svc.active_triggers = {"BTCUSDT:Futures": [current_trig]}
    stale_copy = dict(_trig(1))
    stale_copy["status"] = "PENDING"  # pre-gap state, must NOT be evaluated
    svc.streamer = SimpleNamespace(replay_snapshot={"BTCUSDT:Futures": [stale_copy]})
    replay_tick = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99,
                   "close": 99, "replay": True, "venue_ts": 123, "agg_id": 7}
    await _run_router(svc, [replay_tick])
    assert len(svc.core_eval_calls) == 1
    evaluated_trig = svc.core_eval_calls[0][0]
    assert evaluated_trig is current_trig  # current committed state, not the stale copy


async def test_replay_outside_horizon_and_missing_horizon(monkeypatch):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    replay_tick = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99,
                   "close": 99, "replay": True, "venue_ts": 123, "agg_id": 7}
    # Trigger created during the gap: outside the horizon id set -> not evaluated
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig(2)]}
    svc.streamer = SimpleNamespace(replay_snapshot={"BTCUSDT:Futures": {1}})
    await _run_router(svc, [replay_tick])
    assert svc.core_eval_calls == []
    # No horizon information at all (out-of-band replay): never silently drop
    svc2 = _svc()
    svc2.active_triggers = {"BTCUSDT:Futures": [_trig(2)]}
    svc2.streamer = SimpleNamespace(replay_snapshot={})
    await _run_router(svc2, [replay_tick])
    assert len(svc2.core_eval_calls) == 1


async def test_queue_saturation_marks_symbol_degraded():
    svc = _svc()
    key = "BTCUSDT:Futures"
    q = asyncio.Queue(maxsize=1)
    q.put_nowait({"symbol": "BTCUSDT", "market": "Futures", "low": 1, "high": 1, "close": 1})
    svc._symbol_queues[key] = q
    with pytest.raises(asyncio.QueueFull):
        await svc._dispatch_to_symbol(key, {"symbol": "BTCUSDT", "market": "Futures", "low": 1, "high": 1, "close": 1})
    assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]


async def test_queue_saturation_requests_stream_resync_from_dropped_id():
    svc = _svc()
    key = "BTCUSDT:Futures"
    q = asyncio.Queue(maxsize=1)
    q.put_nowait({"symbol": "BTCUSDT", "market": "Futures", "low": 1, "high": 1, "close": 1})
    svc._symbol_queues[key] = q
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    with pytest.raises(asyncio.QueueFull):
        await svc._dispatch_to_symbol(key, {"symbol": "BTCUSDT", "market": "Futures", "low": 1,
                                            "high": 1, "close": 1, "agg_id": 42})
    client.request_resync.assert_called_once_with("BTCUSDT", 42)


async def test_repeated_saturation_keeps_pending_completion_and_covers_later_drops(monkeypatch):
    """Reviewer HOLD on dae70802: repeated overflow while a resync_done is
    queued must not delete the completion token, the recovery window
    must include the later dropped ids, and it must end with degraded
    lifted."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    client = SimpleNamespace(request_resync=MagicMock(return_value="launched"))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    entered, release = threading.Event(), threading.Event()
    calls = []

    async def evaluate(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            await asyncio.to_thread(release.wait)
        return []

    svc._evaluate_core_triggers.side_effect = evaluate
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    try:
        await _run_router(svc, [live], drain_workers=False)
        assert await asyncio.to_thread(entered.wait, 2)
        await _run_router(svc, [{**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}], drain_workers=False)
        completion = svc._pending_resync_completion["BTCUSDT"]
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        queue = svc._symbol_queues[key]
        while not queue.full():
            queue.put_nowait(live)
        for agg_id in (42, 43):
            with pytest.raises(asyncio.QueueFull):
                await svc._dispatch_to_symbol(key, {**live, "agg_id": agg_id})
            # The queued resync_done's token survives every overflow.
            assert svc._pending_resync_completion["BTCUSDT"] is completion
        # One launched cycle from the earliest drop; the later drop is
        # recorded into the same pending entry, and the cycle's success
        # gate must reach the observed head, which includes it.
        assert [c.args for c in client.request_resync.call_args_list] == [
            ("BTCUSDT", 42)]
        assert svc._saturation_pending()["BTCUSDT"][1] == 42
        release.set()
        await asyncio.wait_for(queue.join(), 5)
        # The stream answers the new requests with a fresh episode; its
        # resync_done lifts degraded for good.
        await _run_router(svc, [{**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == []
        assert not svc._pending_resync_completion
    finally:
        release.set()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_saturation_first_request_failure_is_retried_and_lifts_degraded(monkeypatch):
    """Reviewer HOLD on dae70802: if the first saturation resync request
    raises, the next overflow retries it from the earliest dropped id
    (window includes later drops) and degraded eventually lifts."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    client = SimpleNamespace(request_resync=MagicMock(
        side_effect=[RuntimeError("stream client down"), "launched"]))
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(live)
    svc._symbol_queues[key] = q
    try:
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(key, {**live, "agg_id": 42})
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        assert svc._saturation_pending()["BTCUSDT"][1] == 42
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(key, {**live, "agg_id": 43})
        # Retried from the earliest dropped id on the next dispatch and
        # launched; the later drop is recorded into the pending entry
        # (earliest stays 42) and the launched cycle's gate must reach
        # the observed head, which includes it. The pending entry
        # remains until that cycle's resync_start is routed.
        assert [c.args for c in client.request_resync.call_args_list] == [
            ("BTCUSDT", 42), ("BTCUSDT", 42)]
        assert svc._saturation_pending()["BTCUSDT"][1] == 42
        assert svc._saturation_pending()["BTCUSDT"][3] is True
        # The retried request's episode completes and lifts degraded.
        del svc._symbol_queues[key]
        await _run_router(svc, [live, {**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == []
        assert not svc._pending_resync_completion
    finally:
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_saturation_pending_until_real_client_explicitly_accepts(monkeypatch):
    """Reviewer HOLD on 9ff4c0a0: request_resync returning without an
    exception is not acceptance. With the real client, a removed symbol
    and a symbol with no watermark both refuse; the drop stays pending,
    an old resync_done does not lift degraded early, and only explicit
    acceptance plus its episode lifts it."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    for setup in ("removed", "no_watermark"):
        client = BinanceWSClient(rest_get=AsyncMock(return_value=[]))
        client.handler = _Collector()
        if setup == "removed":
            await client._route_tick(_tick(agg_id=10))
            client._removed_symbols.add("BTCUSDT")
        svc = _svc()
        key = "BTCUSDT:Futures"
        svc.active_triggers[key] = [_trig()]
        svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
        q = asyncio.Queue(maxsize=1)
        q.put_nowait(live)
        svc._symbol_queues[key] = q
        try:
            with pytest.raises(asyncio.QueueFull):
                await svc._dispatch_to_symbol(key, {**live, "agg_id": 42})
            # No exception, but no acceptance either: still pending.
            assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"], setup
            assert svc._saturation_pending()["BTCUSDT"][1] == 42, setup
            # An old episode's resync_done must not lift degraded early.
            del svc._symbol_queues[key]
            await _run_router(svc, [live, {**live, "control": "resync_start"},
                                    {**live, "control": "resync_done"}])
            assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"], setup
            assert svc._saturation_pending()["BTCUSDT"][1] == 42, setup
            # The client becomes able to accept; the next dispatch retries
            # and launches a covering cycle. The pending drop remains,
            # awaiting that cycle's resync_start.
            if setup == "removed":
                client._removed_symbols.discard("BTCUSDT")
            else:
                await client._route_tick(_tick(agg_id=41))
            await svc._dispatch_to_symbol(key, {**live, "agg_id": 43})
            assert svc._saturation_pending()["BTCUSDT"][3] is True, setup
            await _drain(client)
            await _run_router(svc, [{**live, "control": "resync_start"},
                                    {**live, "control": "resync_done"}])
            assert svc.degraded_symbols() == [], setup
            assert not svc._saturation_pending(), setup
        finally:
            workers = list(svc._symbol_workers.values())
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


async def test_saturation_drop_covered_by_running_backfill_without_new_start():
    """Real client, backfill already running: a saturation drop below the
    watermark lowers it, the running cycle cannot silently pass the
    lowered point (continuity failure), and its retry replays the
    dropped id. Acceptance is explicit and no new resync_start is
    emitted for the drop itself."""
    entered, release = threading.Event(), threading.Event()

    async def rest(symbol, from_id, limit):
        entered.set()
        await asyncio.to_thread(release.wait)
        return [{"a": i, "p": "100", "T": 1000 + i} for i in range(from_id, 16)]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_RETRY_SECONDS = 0.05
    seen = _Collector()
    client.handler = seen
    for agg_id in (10, 11, 12):
        await client._route_tick(_tick(agg_id=agg_id))
    await client._route_tick(_tick(agg_id=15))  # gap: backfill from 13, buffer [15]
    assert await asyncio.to_thread(entered.wait, 2)
    assert [p.get("control") for p in seen.payloads if "control" in p] == ["resync_start"]

    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(live)
    svc._symbol_queues[key] = q
    with pytest.raises(asyncio.QueueFull):
        await svc._dispatch_to_symbol(key, {**live, "agg_id": 12})
    # Explicit acceptance from the running cycle; nothing left pending,
    # and the drop emitted no second resync_start.
    assert not svc._saturation_pending()
    assert [p.get("control") for p in seen.payloads if "control" in p] == ["resync_start"]
    release.set()
    for _ in range(100):
        if any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p):
            break
        await asyncio.sleep(0.05)
    replayed = [p["agg_id"] for p in seen.payloads if p.get("replay")]
    assert 12 in replayed  # the saturation-dropped id was recovered
    assert client._last_agg_id["BTCUSDT"] == 15
    assert "BTCUSDT" not in client._degraded


async def test_saturation_drop_without_id_retried_on_next_dispatch_with_id(monkeypatch):
    """A drop carrying no agg id stays pending, then the next ordinary
    dispatch carrying an id retries the request from that id; explicit
    acceptance clears it and degraded lifts after the episode."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    client = BinanceWSClient(rest_get=AsyncMock(
        return_value=[{"a": 42, "p": "100", "T": 1042}]))
    client.handler = _Collector()
    await client._route_tick(_tick(agg_id=41))
    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(live)
    svc._symbol_queues[key] = q
    try:
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(key, live)  # no agg_id
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        assert svc._saturation_pending()["BTCUSDT"][1] is None
        del svc._symbol_queues[key]
        await svc._dispatch_to_symbol(key, {**live, "agg_id": 42})
        # Launched: pending remains until the cycle's resync_start routes.
        assert svc._saturation_pending()["BTCUSDT"][3] is True
        await _drain(client)
        await _run_router(svc, [{**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == []
        assert not svc._saturation_pending()
    finally:
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_saturation_drop_during_resync_done_emit_stays_pending(monkeypatch):
    """Reviewer HOLD on d735b6e7: after the success gate, while the
    resync_done emit is still held (full consumer queue), a saturation
    drop below the watermark must not be accepted by the finishing
    episode. It stays pending, the queued resync_done does not lift
    degraded, and a fresh cycle replays the drop before lifting."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    entered, release = threading.Event(), threading.Event()
    seen = _Collector()
    held = {"done": False}

    async def handler(payload):
        seen.payloads.append(payload)
        if payload.get("control") == "resync_done" and not held["done"]:
            held["done"] = True
            entered.set()
            await asyncio.to_thread(release.wait)

    async def rest(symbol, from_id, limit):
        return [{"a": i, "p": "100", "T": 1000 + i} for i in range(from_id, 14)]

    client = BinanceWSClient(rest_get=rest)
    client.handler = handler
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))  # gap: backfill 11-12, buffer [13]
    assert await asyncio.to_thread(entered.wait, 2)  # gate passed, done emit held
    assert client._last_agg_id["BTCUSDT"] == 13

    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(live)
    svc._symbol_queues[key] = q
    try:
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(key, {**live, "agg_id": 12})
        # Not accepted by the finishing episode: still pending.
        assert svc._saturation_pending()["BTCUSDT"][1] == 12
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        release.set()
        await _drain(client)
        # The queued resync_done must not lift degraded over the drop.
        # (FIFO order: the old done routes before the fresh cycle's
        # resync_start, which the retry on the live dispatch launched.)
        del svc._symbol_queues[key]
        marker = len(seen.payloads)
        await _run_router(svc, [live, {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        assert svc._saturation_pending()["BTCUSDT"][1] == 12
        # Next dispatch retries; a fresh cycle accepts and replays 12.
        await svc._dispatch_to_symbol(key, {**live, "agg_id": 14})
        # Fresh cycle launched; pending remains awaiting its start, so
        # degraded cannot lift before the replay below.
        assert svc._saturation_pending()["BTCUSDT"][3] is True
        await _drain(client)
        assert 12 in [p["agg_id"] for p in seen.payloads[marker:] if p.get("replay")]
        await _run_router(svc, [{**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == []
        assert not svc._saturation_pending()
    finally:
        release.set()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_saturation_drop_after_unrecovered_head_stays_pending(monkeypatch):
    """Reviewer HOLD on 4a67537: resync_gap_unrecovered covers only
    through its observed head. A saturation drop newer than that bound,
    dropped while the notice emit was held, stays pending with degraded
    held until a cycle covering it starts and completes."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    entered, release = threading.Event(), threading.Event()
    seen = _Collector()
    held = {"done": False}

    async def handler(payload):
        seen.payloads.append(payload)
        if payload.get("control") == "resync_gap_unrecovered" and not held["done"]:
            held["done"] = True
            entered.set()
            await asyncio.to_thread(release.wait)

    attempts = {"n": 0}

    async def rest(symbol, from_id, limit):
        attempts["n"] += 1
        if attempts["n"] <= 3:
            # Venue-proven missing evidence (owner 2026-12-30): the
            # first available row is past the watermark, three times.
            return [{"a": 500, "p": "100", "T": 1500}]
        return [{"a": i, "p": "100", "T": 1000 + i} for i in range(from_id, 16)]

    client = BinanceWSClient(rest_get=rest)
    client.handler = handler
    client._BACKFILL_RETRY_SECONDS = 0.01
    client._BACKFILL_COOLDOWN_SECONDS = 0.01
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))  # gap; failure declares head 13
    assert await asyncio.to_thread(entered.wait, 5)
    notice = next(p for p in seen.payloads if p.get("control") == "resync_gap_unrecovered")
    assert notice["observed_head_agg_id"] == 13

    svc = _svc()
    key = "BTCUSDT:Futures"
    svc.active_triggers[key] = [_trig()]
    svc.streamer = SimpleNamespace(client=client, replay_snapshot={})
    live = {"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99}
    q = asyncio.Queue(maxsize=1)
    q.put_nowait(live)
    svc._symbol_queues[key] = q
    try:
        with pytest.raises(asyncio.QueueFull):
            await svc._dispatch_to_symbol(key, {**live, "agg_id": 14})
        assert svc._saturation_pending()["BTCUSDT"][1] == 14
        release.set()
        await _drain(client)
        # The old notice routes: its bound (13) does not cover drop 14.
        del svc._symbol_queues[key]
        marker = len(seen.payloads)
        await _run_router(svc, [live, {**live, "control": "resync_gap_unrecovered",
                                       "observed_head_agg_id": 13}])
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]
        assert svc._saturation_pending()["BTCUSDT"][1] == 14
        # A fresh cycle covering 14 starts and completes; only then lift.
        await svc._dispatch_to_symbol(key, {**live, "agg_id": 15})
        assert svc._saturation_pending()["BTCUSDT"][3] is True
        await _drain(client)
        assert 14 in [p["agg_id"] for p in seen.payloads[marker:] if p.get("replay")]
        await _run_router(svc, [{**live, "control": "resync_start"},
                                {**live, "control": "resync_done"}])
        assert svc.degraded_symbols() == []
        assert not svc._saturation_pending()
    finally:
        release.set()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_router_synthetic_burst_no_silent_drop(monkeypatch):
    """Synthetic burst load: every queued tick is consumed and accounted for.
    This proves queue mechanics under a synthetic load only; it says nothing
    about real Binance message rates."""
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()  # no triggers: every payload routed and dropped-by-design at the trigger check
    n = 3000
    task = asyncio.ensure_future(svc._route_ticks())
    for i in range(n):
        await svc.price_queue.put({"symbol": "BTCUSDT", "market": "Futures", "low": i, "high": i, "close": i})
    await asyncio.wait_for(svc.price_queue.join(), 15)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert svc.price_queue.empty()
    assert svc._symbol_last_tick["BTCUSDT:Futures"] > 0


# ─────────────────────────────────────────────────────────────────────────────
# ui_texts: single-venue display reads
# ─────────────────────────────────────────────────────────────────────────────

async def test_get_live_price_never_falls_back_across_venues(monkeypatch):
    fake = _FakeCache({"price:SPOT:BTCUSDT": 55.0})
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", fake)
    assert await ui_texts.get_live_price("BTCUSDT", "Futures") is None
    assert await ui_texts.get_live_price("BTCUSDT", "Spot") == 55.0


async def test_observed_head_gate_blocks_false_resync_done_after_failed_cycle():
    """Mutation M2 killer: a failed cycle POPS the live buffer — those ticks
    were observed but are lost. A later cycle that sees an empty page and no
    buffer must NOT emit resync_done, because the watermark (10) does not cover
    the observed head (15). Without the observed-head gate this scenario emits
    a false resync_done and the symbol silently reports healthy over a hole."""
    responses = [
        RuntimeError("cycle1 down"),  # cycle 1: fails; buffer [12..15] popped
        [],                           # cycle 2: server has nothing new, no buffer
        [{"a": a, "p": "1", "T": 1000 + a} for a in (11, 12, 13, 14, 15)],
    ]
    calls = {"n": 0}

    async def rest(symbol, from_id, limit):
        calls["n"] += 1
        r = responses[min(calls["n"] - 1, len(responses) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_RETRY_SECONDS = 3600  # no auto retry: cycles are driven manually
    seen = _Collector()
    client.handler = seen

    await client._route_tick(_tick(agg_id=10))
    for a in range(12, 16):
        await client._route_tick(_tick(agg_id=a))  # gap: buffer [12..15], observed head 15
    await asyncio.sleep(0.02)  # cycle 1 runs and raises
    assert calls["n"] == 1
    assert "BTCUSDT" in client._degraded

    client._backfill_not_before.pop("BTCUSDT", None)
    client._start_resync("BTCUSDT")
    await asyncio.sleep(0.02)  # cycle 2: empty page, no buffer — gate must refuse
    assert calls["n"] == 2
    assert not any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p)
    assert "BTCUSDT" in client._degraded

    client._backfill_not_before.pop("BTCUSDT", None)
    client._start_resync("BTCUSDT")
    await asyncio.sleep(0.02)  # cycle 3: full fill covers the observed head
    assert calls["n"] == 3
    assert any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p)
    assert "BTCUSDT" not in client._degraded
    assert [p["agg_id"] for p in seen.payloads if "agg_id" in p] == [10, 11, 12, 13, 14, 15]


@pytest.mark.parametrize("client_class", [BinanceWSClient, BinanceSpotWSClient])
@pytest.mark.parametrize("collapsed", [False, True])
@pytest.mark.parametrize("bad_price", ["0", "-1", "NaN", "Infinity"])
async def test_bad_price_is_logged_between_ordered_recovery_points(client_class, collapsed, bad_price, caplog):
    rows = [{"a": 11, "p": "101", "T": 1001}, {"a": 12, "p": bad_price, "T": 1002},
            {"a": 13, "p": "103", "T": 1003}]
    rest = AsyncMock(return_value=rows)
    client = client_class(rest_get=rest)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0 if collapsed else 3
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    seen = _Collector()
    client.handler = seen
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(price=104, agg_id=14))
        await _drain(client)
        # Reviewer HOLD 2026-12-30: the invalid print may be the one
        # that crossed the stop, so the watermark never advances past
        # it, later points are not emitted, and no resync_done is
        # claimed; the period stays unresolved (degraded) until valid
        # evidence from the same source arrives or repeated venue
        # proof declares the gap and holds the recommendations.
        assert [p["agg_id"] for p in seen.payloads if "agg_id" in p] == [10, 11]
        replayed = [p for p in seen.payloads if p.get("replay")]
        assert [p["price"] for p in replayed] == [101]
        if collapsed:
            assert [(p["low"], p["high"], p["window"]) for p in replayed if "window" in p] == [(101, 101, 1)]
        assert client._last_agg_id["BTCUSDT"] == 11
        assert client._recovery_price_rejects["BTCUSDT"] == 1
        assert f"market={client.MARKET} symbol=BTCUSDT agg_id=12 venue_ts=1002 total=1" in caplog.text
        assert "BTCUSDT" in client._degraded
        assert not any(p.get("control") == "resync_done" for p in seen.payloads)
    finally:
        await client.stop()


@pytest.mark.parametrize("fault", ["absent_id", "emit_failed"])
async def test_recovery_watermark_cannot_cross_unprocessed_id(fault):
    row = {"a": 12 if fault == "absent_id" else 11, "p": "94", "T": 1001}
    client = BinanceWSClient(rest_get=AsyncMock(return_value=[row]))
    client._BACKFILL_RETRY_SECONDS = 3600
    seen = _Collector()

    async def handler(payload):
        if fault == "emit_failed" and payload.get("replay"):
            raise RuntimeError("queue rejected the delivery")
        await seen(payload)

    client.handler = handler
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=13))
        await _drain(client)
        assert client._last_agg_id["BTCUSDT"] == 10
        assert "BTCUSDT" in client._degraded
        assert not any(p.get("control") == "resync_done" for p in seen.payloads)
        assert not client._recovery_price_rejects
    finally:
        await client.stop()


@pytest.mark.parametrize("client_class", [BinanceWSClient, BinanceSpotWSClient])
@pytest.mark.parametrize("effect", ["stop", "target", "entry"])
async def test_bad_backfill_price_cannot_mutate_a_live_recommendation(monkeypatch, client_class, effect):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    svc.lifecycle_service = SimpleNamespace(
        close_recommendation_async=AsyncMock(),
        process_tp_hit_event=AsyncMock(),
        process_activation_event=AsyncMock(),
    )
    svc._evaluate_core_triggers = AlertService._evaluate_core_triggers.__get__(svc)
    svc._refresh_index_if_mutated = AsyncMock()
    market = client_class.MARKET
    trigger = dict(_trig(), market=market, status=RecommendationStatusEnum.ACTIVE)
    if effect == "target":
        trigger.update(side="SHORT", stop_loss=Decimal("105"), targets=[{"price": Decimal("95")}])
    elif effect == "entry":
        trigger.update(status=RecommendationStatusEnum.PENDING, side="SHORT", order_type="STOP_MARKET",
                       entry=Decimal("95"), stop_loss=Decimal("105"), targets=[{"price": Decimal("90")}],
                       processed_events=set())
    svc.active_triggers = {f"BTCUSDT:{market}": [trigger]}
    svc.streamer = PriceStreamer(svc.price_queue, None)
    rest = AsyncMock(return_value=[{"a": 11, "p": "0", "T": 1001}])
    client = client_class(rest_get=rest)
    svc.streamer.client = client
    client._BACKFILL_RETRY_SECONDS = 3600

    async def send_to_streamer(payload):
        await svc.streamer._handle_price(payload, source_market=market)

    client.handler = send_to_streamer
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=12))
        await _drain(client)
        await _run_router(svc, [], key=f"BTCUSDT:{market}")
        for handler in vars(svc.lifecycle_service).values():
            handler.assert_not_awaited()
        # Reviewer HOLD 2026-12-30: the invalid print may have crossed
        # the level, so the period stays unresolved/degraded -- never
        # documented-and-skipped.
        assert svc.degraded_symbols() == ["BTCUSDT" if market == "Futures" else "BTCUSDT:Spot"]

        # Valid evidence for the same id from the same source resolves it.
        rest.return_value = [{"a": 11, "p": "94", "T": 1001},
                             {"a": 12, "p": "100", "T": 1002}]
        await client._backfill_symbol("BTCUSDT")
        await _drain(client)
        await _run_router(svc, [], key=f"BTCUSDT:{market}")
        assert sum(handler.await_count for handler in vars(svc.lifecycle_service).values()) == 1
        if effect == "stop":
            call = svc.lifecycle_service.close_recommendation_async.await_args
            assert call.kwargs["reason"] == "SL_HIT"
            assert call.kwargs["exit_price"] == Decimal("94")
        elif effect == "target":
            assert svc.lifecycle_service.process_tp_hit_event.await_args.args == (1, 1, Decimal("95"))
        else:
            assert svc.lifecycle_service.process_activation_event.await_args.kwargs["activation_price"] == Decimal("94")

        await client._backfill_symbol("BTCUSDT")  # same provider page, no duplicated action
        await _run_router(svc, [], key=f"BTCUSDT:{market}")
        assert sum(handler.await_count for handler in vars(svc.lifecycle_service).values()) == 1
        assert [call.args[1] for call in rest.call_args_list] == [11, 11, 13]
        assert svc.degraded_symbols() == []
    finally:
        await client.stop()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def test_no_horizon_replay_never_drops_triggers_and_warns_once_per_key(monkeypatch, caplog):
    """Out-of-band replay (no horizon entry) evaluates every current trigger on
    every replayed tick; only the log is rate-limited (once per key per resync)."""
    import logging
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig(1), _trig(2)]}
    svc.streamer = SimpleNamespace(replay_snapshot={})
    ticks = [{"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 99, "close": 99,
              "replay": True, "venue_ts": 100 + i, "agg_id": i} for i in range(5)]
    with caplog.at_level(logging.WARNING):
        await _run_router(svc, ticks)
    assert len(svc.core_eval_calls) == 10         # 5 ticks x 2 triggers: nothing skipped
    assert {c[0]["id"] for c in svc.core_eval_calls} == {1, 2}
    warns = [r for r in caplog.records if "without a horizon entry" in r.getMessage()]
    assert len(warns) == 1                        # noise bounded
    # after resync_done the next out-of-band episode warns again
    await _run_router(svc, [{"control": "resync_done", "symbol": "BTCUSDT"}])
    with caplog.at_level(logging.WARNING):
        await _run_router(svc, ticks[:1])
    assert len([r for r in caplog.records if "without a horizon entry" in r.getMessage()]) == 2


async def test_symbol_recovers_after_capped_backfill_without_reconnect():
    """After the failure budget is exhausted the symbol stays degraded, then a
    cooldown grants a fresh budget and a verified resync clears it. No reconnect."""
    state = {"fail": True}

    async def rest(symbol, from_id, limit):
        if state["fail"]:
            raise RuntimeError("boom")
        # healthy venue REST returns everything from fromId up to the head
        return [{"a": i, "p": "100", "T": 1000 + i} for i in range(from_id, 15)]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_RETRY_SECONDS = 0.01
    client._BACKFILL_EXHAUSTED_COOLDOWN = 0.05
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=13))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if client._backfill_failures.get("BTCUSDT", 0) >= client._BACKFILL_MAX_FAILURES:
            break
    assert "BTCUSDT" in client._degraded          # exhausted: fail-closed, still degraded
    assert not any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p)

    state["fail"] = False                          # venue REST healthy again; WS never reconnects
    await client._route_tick(_tick(agg_id=14))     # live tick keeps flowing into the buffer
    for _ in range(300):
        await asyncio.sleep(0.01)
        if "BTCUSDT" not in client._degraded:
            break
    await _drain(client)
    assert "BTCUSDT" not in client._degraded
    assert any(p.get("control") == "resync_done" for p in seen.payloads if "control" in p)
    replayed = [p["agg_id"] for p in seen.payloads if p.get("replay")]
    assert replayed == sorted(replayed) and replayed[:2] == [11, 12]


async def test_large_gap_collapses_to_windows_keeping_extremes_and_continuity():
    """Past the exact-replay pages, each REST page becomes ONE window carrying
    the low/high/close of every trade in it; continuity and resync_done are
    unchanged."""
    prices = {i: 100.0 + (i % 7) for i in range(11, 31)}   # ids 11..30
    prices[22] = 50.0     # a deep wick inside a collapsed page
    prices[27] = 200.0

    async def rest(symbol, from_id, limit):
        return [{"a": i, "p": str(prices[i]), "T": 1000 + i} for i in range(from_id, min(from_id + limit, 31))]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_PAGE_LIMIT = 4
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 1
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    seen = _Collector()
    client.handler = seen
    await client._route_tick(_tick(agg_id=10))
    await client._route_tick(_tick(agg_id=30))
    await _drain(client)

    ctl = [p["control"] for p in seen.payloads if "control" in p]
    assert ctl == ["resync_start", "resync_done"]
    assert "BTCUSDT" not in client._degraded
    exact = [p for p in seen.payloads if p.get("replay") and not p.get("window")]
    wins = [p for p in seen.payloads if p.get("window")]
    assert [p["agg_id"] for p in exact][:4] == [11, 12, 13, 14]       # page 1 exact
    assert wins, "later pages must be collapsed"
    assert all(p["low"] <= p["close"] <= p["high"] for p in wins)
    assert min(p["low"] for p in wins) == 50.0 and max(p["high"] for p in wins) == 200.0  # no wick lost
    assert sum(p["window"] for p in wins) + len(exact) >= 19        # every trade accounted for (+ flushed buffer)
    assert all(p["venue_ts"] <= p["venue_ts_end"] for p in wins)


async def test_replay_window_evaluates_extremes_and_skips_window_spanning_a_stop_edit(monkeypatch, caplog):
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _FakeCache())
    win = {"symbol": "BTCUSDT", "market": "Futures", "low": 90, "high": 110, "close": 100,
           "replay": True, "venue_ts": 1000, "venue_ts_end": 2000, "window": 50, "agg_id": 50}
    # no stop edit: the window's extremes reach the evaluator
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig(1)]}
    svc.streamer = SimpleNamespace(replay_snapshot={"BTCUSDT:Futures": {1}})
    await _run_router(svc, [dict(win)])
    assert len(svc.core_eval_calls) == 1
    assert svc.core_eval_calls[0][1:4] == (Decimal("110"), Decimal("90"), Decimal("100")) or \
        (svc.core_eval_calls[0][1], svc.core_eval_calls[0][2]) in ((Decimal("110"), Decimal("90")), (Decimal("90"), Decimal("110")))
    # a stop edit INSIDE the window: that trigger is not judged by either stop
    svc2 = _svc()
    svc2.active_triggers = {"BTCUSDT:Futures": [_trig(1)]}
    svc2.streamer = SimpleNamespace(replay_snapshot={"BTCUSDT:Futures": {1}})
    svc2._stop_edits = {("recommendation", 1): [(0, Decimal("95")), (1500, Decimal("99"))]}
    import logging
    with caplog.at_level(logging.WARNING):
        await _run_router(svc2, [dict(win)])
    assert svc2.core_eval_calls == []
    assert svc2._unverified_windows == 1 and svc2.unverified_windows() == 1
    msgs = [r.getMessage() for r in caplog.records if "UNVERIFIED replay window" in r.getMessage()]
    assert len(msgs) == 1 and "BTCUSDT:Futures" in msgs[0] and "id=1" in msgs[0] and "1000..2000" in msgs[0]
    # an edit OUTSIDE the window still substitutes the stop in force at venue_ts
    svc3 = _svc()
    svc3.active_triggers = {"BTCUSDT:Futures": [_trig(1)]}
    svc3.streamer = SimpleNamespace(replay_snapshot={"BTCUSDT:Futures": {1}})
    svc3._stop_edits = {("recommendation", 1): [(0, Decimal("90")), (500, Decimal("95"))]}
    await _run_router(svc3, [dict(win)])
    assert len(svc3.core_eval_calls) == 1


async def test_collapsed_pages_are_paced_under_the_rest_weight_budget():
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(d, *a, **k):
        sleeps.append(d)
        await real_sleep(0)

    async def rest(symbol, from_id, limit):
        return [{"a": i, "p": "100", "T": 1000 + i} for i in range(from_id, min(from_id + limit, 31))]

    client = BinanceWSClient(rest_get=rest)
    client._BACKFILL_PAGE_LIMIT = 4
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 1
    client._BACKFILL_COLLAPSED_PAGE_PACE = 1.0
    client.handler = _Collector()
    import capitalguard.infrastructure.market.ws_client as wc
    orig = wc.asyncio.sleep
    wc.asyncio.sleep = fake_sleep
    try:
        await client._route_tick(_tick(agg_id=10))
        await client._route_tick(_tick(agg_id=30))
        await _drain(client)
    finally:
        wc.asyncio.sleep = orig
    # Pace is a minimum interval between page starts: REST latency
    # counts toward it, so each wait is at most the pace, never
    # pace+latency added serially.
    pace = [d for d in sleeps if 0.9 < d <= 1.0]
    assert len(pace) >= 3            # every collapsed page waits; the exact page does not
    # 60 calls/min x ~20 weight = 1200 = half of the ~2400/min budget
    assert 60 / client._BACKFILL_COLLAPSED_PAGE_PACE * 20 <= 2400 / 2


async def test_router_never_awaits_redis_and_flush_loop_writes_latest_price_with_timeout(monkeypatch):
    """Redis is off the live path: a hung cache cannot stall the router; the flush loop writes the LATEST price and a hung write times out."""
    import capitalguard.application.services.alert_service as mod
    monkeypatch.setattr(mod, "PRICE_CACHE_FLUSH_INTERVAL_S", 0.02)
    monkeypatch.setattr(mod, "PRICE_CACHE_WRITE_TIMEOUT_S", 0.05)
    writes = []

    class _HungCache:
        async def set(self, key, value, ttl=60):
            writes.append((key, value))
            await asyncio.sleep(5)

    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", _HungCache())
    svc = _svc()
    router = asyncio.ensure_future(svc._route_ticks())
    flusher = asyncio.ensure_future(svc._price_cache_flush_loop())
    for i in range(1, 501):
        await svc.price_queue.put({"symbol": "BTCUSDT", "market": "Futures", "low": i, "high": i, "close": i})
    await asyncio.wait_for(svc.price_queue.join(), 2)  # drains although every cache write hangs
    await asyncio.sleep(0.2)
    for t in (router, flusher):
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    assert writes and writes[0][0] == "price:FUTURES:BTCUSDT"
    assert writes[0][1] <= 500


async def test_flush_loop_writes_last_price_after_burst(monkeypatch):
    import capitalguard.application.services.alert_service as mod
    monkeypatch.setattr(mod, "PRICE_CACHE_FLUSH_INTERVAL_S", 0.02)
    cache = _FakeCache()
    monkeypatch.setattr("capitalguard.infrastructure.price_cache.core_cache", cache)
    svc = _svc()
    router = asyncio.ensure_future(svc._route_ticks())
    flusher = asyncio.ensure_future(svc._price_cache_flush_loop())
    for i in (1, 2, 3):
        await svc.price_queue.put({"symbol": "BTCUSDT", "market": "Futures", "low": i, "high": i, "close": i})
    await asyncio.wait_for(svc.price_queue.join(), 2)
    await asyncio.sleep(0.15)
    for t in (router, flusher):
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    assert cache.set_calls and cache.set_calls[-1][1] == 3.0


def test_health_snapshot_reports_pull_rate_and_samples_loop_thread_only_when_backed_up():
    import threading
    svc = _svc()
    svc._bg_thread = threading.main_thread()
    line = svc._health_snapshot()
    assert "pulls_last_interval=0" in line and "loop_hot" not in line
    svc._router_pulled = 7
    assert "pulls_last_interval=7" in svc._health_snapshot()
    hot = svc._sample_loop_thread(samples=3, interval_s=0.001)
    assert hot.startswith("loop_hot=[(")


def test_trigger_index_counts_are_counts_only_and_logged_hourly():
    svc = _svc()
    svc.active_triggers = {"BTCUSDT:Futures": [_trig(1)], "ADAUSDT:Spot": [_trig(2)]}
    svc.streamer = SimpleNamespace(_subscribed_symbols={"BTCUSDT", "ADAUSDT"}, active_triggers_ref=svc.active_triggers)
    line = svc._health_snapshot()
    assert "TriggerIndex: keys=2 triggers=2" in line and "subscribed_with_futures_trigger=1" in line
    assert "streamer_ref_is_current_index=True" in line
    assert "BTCUSDT" not in line and "100" not in line.split("TriggerIndex")[1].split("|")[0]
    assert "TriggerIndex" not in svc._health_snapshot()  # once per hour
