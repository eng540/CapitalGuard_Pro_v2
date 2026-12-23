import pytest
pytestmark = pytest.mark.asyncio
import asyncio, types
import pytest
from unittest.mock import AsyncMock
from tests.test_alert_loop_lifecycle_e2e import _env, KEY, registry  # noqa
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
from capitalguard.infrastructure.market.ws_client import BinanceWSClient


async def _replay(e, ticks):
    sym, mkt = KEY.split(":")
    for p in ticks:
        await e.svc.price_queue.put({"symbol": sym, "market": mkt, "low": p, "high": p, "close": p, "replay": True})
    await asyncio.wait_for(e.svc.price_queue.join(), 5)
    q = e.svc._symbol_queues.get(KEY)
    if q is not None:
        await asyncio.wait_for(q.join(), 5)
    for _ in range(40):
        await asyncio.sleep(0.01)


async def test_P1_replay_after_activation_sees_tp_with_snapshot(registry):
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        e.svc.streamer = types.SimpleNamespace(replay_snapshot={KEY: list(e.svc.active_triggers[KEY])})
        print("P1 keys", list(e.svc.active_triggers), len(e.svc.streamer.replay_snapshot[KEY]), KEY, e.svc.streamer)
        # Activation contract: a first observation below the LONG limit entry
        # is the wrong side and never activates; establish the reference
        # above entry, then the touch at 99.5 activates, then TP1.
        await _replay(e, ["101", "99.5", "111"])
        print("P1 types", e.types())
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()


async def test_P2_replay_with_no_snapshot_entry_connected_gap(registry):
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        e.svc.streamer = types.SimpleNamespace(replay_snapshot={})
        await _replay(e, ["101", "99.5", "111"])
        print("P2 types", e.types())
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()


class C:
    def __init__(self): self.p = []
    async def __call__(self, x):
        self.p.append(x); await asyncio.sleep(0)


async def test_P3_flush_race_leaves_symbol_stuck_buffering():
    rest = AsyncMock(return_value=[{"a": 11, "p": "1", "T": 1}])
    c = BinanceWSClient(rest_get=rest); c.handler = C()
    T = lambda a: {"symbol": "BTCUSDT", "price": float(a), "venue_ts": a, "agg_id": a}
    await c._route_tick(T(10))
    await c._route_tick(T(12))          # gap -> backfill 11, buffer [12]
    # live ticks keep arriving concurrently with the flush
    async def live():
        for a in range(13, 40):
            await c._route_tick(T(a)); await asyncio.sleep(0)
    await asyncio.gather(live(), *[t for t in list(c._backfill_tasks)])
    await asyncio.sleep(0.1)
    emitted = [x["agg_id"] for x in c.handler.p if "agg_id" in x]
    print("P3 emitted", emitted, "buffers", {k: len(v) for k, v in c._resync_buffers.items()}, "degraded", c._degraded, "running", c._backfill_running)
    assert "BTCUSDT" not in c._resync_buffers


async def test_P4_backoff_timers_pile_and_spurious_resync():
    calls = {"n": 0}
    async def rest(sym, fid, lim):
        calls["n"] += 1
        if calls["n"] == 1: raise RuntimeError("x")
        return []
    c = BinanceWSClient(rest_get=rest); c.handler = C()
    c._BACKFILL_RETRY_SECONDS = 0.2
    T = lambda a: {"symbol": "BTCUSDT", "price": float(a), "venue_ts": a, "agg_id": a}
    await c._route_tick(T(10)); await c._route_tick(T(12))
    await asyncio.sleep(0.05)
    for a in range(13, 30):
        await c._route_tick(T(a))
    await asyncio.sleep(0.6)
    ctl = [x["control"] for x in c.handler.p if "control" in x]
    print("P4 rest_calls", calls["n"], "controls", ctl)


async def test_P5_spread_ticks_after_failure_cause_extra_resync_cycles():
    calls = {"n": 0}
    async def rest(sym, fid, lim):
        calls["n"] += 1
        if calls["n"] == 1: raise RuntimeError("x")
        return []
    c = BinanceWSClient(rest_get=rest); c.handler = C()
    c._BACKFILL_RETRY_SECONDS = 0.3
    T = lambda a: {"symbol": "BTCUSDT", "price": float(a), "venue_ts": a, "agg_id": a}
    await c._route_tick(T(10)); await c._route_tick(T(12))
    await asyncio.sleep(0.02)
    for a in range(13, 33):
        await c._route_tick(T(a)); await asyncio.sleep(0.02)
    await asyncio.sleep(0.5)
    ctl = [x["control"] for x in c.handler.p if "control" in x]
    print("P5 rest_calls", calls["n"], "controls", ctl, "replay_ticks", sum(1 for x in c.handler.p if x.get("replay")))
