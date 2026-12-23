import asyncio, time, types
import pytest
from tests.test_alert_loop_lifecycle_e2e import _env, KEY, registry  # noqa
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
pytestmark = pytest.mark.asyncio


async def test_H1_rebuild_after_gap_start_empties_horizon(registry):
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        assert await e.svc.build_triggers_index()
        gap = time.monotonic()
        await asyncio.sleep(0.01)
        before = e.svc._compute_symbol_horizon("BTCUSDT", gap)
        assert await e.svc.build_triggers_index()   # any scheduled/inline rebuild or the 600 s sync
        after = e.svc._compute_symbol_horizon("BTCUSDT", gap)
        print("H1 horizon before rebuild", before, "after rebuild", after)
        assert after == before and any(after.values())
    finally:
        await e.stop()


async def test_H1b_replay_after_rebuild_in_gap_is_evaluated(registry):
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        assert await e.svc.build_triggers_index()
        gap = time.monotonic()
        await asyncio.sleep(0.01)
        assert await e.svc.build_triggers_index()
        sym, mkt = KEY.split(":")
        await e.svc.price_queue.put({"control": "resync_start", "symbol": sym, "gap_started_mono": gap})
        for p in ["101", "99.5", "111"]:  # reference above entry, touch, TP1 (activation contract)
            await e.svc.price_queue.put({"symbol": sym, "market": mkt, "low": p, "high": p, "close": p, "replay": True, "venue_ts": int(time.time()*1000)})
        await e.svc.price_queue.put({"control": "resync_done", "symbol": sym})
        await asyncio.wait_for(e.svc.price_queue.join(), 5)
        for _ in range(60): await asyncio.sleep(0.01)
        print("H1b types", e.types())
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()
