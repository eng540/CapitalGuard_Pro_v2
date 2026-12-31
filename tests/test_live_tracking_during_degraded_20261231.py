"""Live tracking while a symbol is degraded (2026-12-31 comparison, 5/8 live
mismatches): evaluation was suspended symbol-wide until resync_done, so
recommendations CREATED during the degradation (BTC MARKET targets,
weighted BTC entries/targets) never recorded live crossings that the
connected stream itself proved, while pre-gap recommendations correctly
stay held for ordered replay. A trigger created after the gap start has
its whole lifecycle inside the live stream's evidence: live ticks must
evaluate it even while the symbol stays degraded for the gap horizon,
without advancing the evaluated frontier over the unevaluated gap.
"""
import asyncio
import time

import pytest

from tests.test_alert_loop_lifecycle_e2e import _Env, KEY, registry  # noqa
from capitalguard.infrastructure.db.models import RecommendationStatusEnum

pytestmark = pytest.mark.asyncio


async def _resync_start(e, gap_started_mono):
    sym, mkt = KEY.split(":")
    await e.svc.price_queue.put(
        {"control": "resync_start", "symbol": sym,
         "gap_started_mono": gap_started_mono})
    await asyncio.wait_for(e.svc.price_queue.join(), 5)
    q = e.svc._symbol_queues.get(KEY)
    if q is not None:
        await asyncio.wait_for(q.join(), 5)


async def test_created_during_degradation_evaluates_live_targets(registry):
    # Recommendation created now; the symbol gap started an hour ago and
    # resync never completes (no resync_done is ever sent).
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 50},
              {"price": "120", "close_percent": 100}],
             True, created_active=True)
    await e.start()
    try:
        await _resync_start(e, time.monotonic() - 3600)
        assert "BTCUSDT" in e.svc.degraded_symbols()
        await e.feed("111", "111", close="111")   # TP1 crossed live
        await e.feed("121", "121", close="121")   # TP2 crossed live
        types = e.types()
        assert "TP1_HIT" in types, types
        assert e.rec().status == RecommendationStatusEnum.CLOSED, types
        # Symbol stays degraded for the gap horizon; live evaluation of
        # the post-gap trigger must not clear it.
        assert "BTCUSDT" in e.svc.degraded_symbols()
    finally:
        await e.stop()


async def test_created_during_degradation_pending_activates_live(registry):
    e = _Env(registry, "LONG", RecommendationStatusEnum.PENDING,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True)
    await e.start()
    try:
        await _resync_start(e, time.monotonic() - 3600)
        await e.feed("101", "101", close="101")   # reference above entry
        await e.feed("99.5", "99.5", close="99.5")  # entry touch
        await e.feed("111", "111", close="111")   # target
        types = e.types()
        assert "ACTIVATED" in types, types
        assert e.rec().status == RecommendationStatusEnum.CLOSED, types
    finally:
        await e.stop()


async def test_pre_gap_trigger_stays_held_during_degradation(registry):
    # Created two days ago, gap starts now: a live stop crossing must NOT
    # close it on the post-gap price; ordered replay decides.
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True, created_days_ago=2)
    await e.start()
    try:
        await _resync_start(e, time.monotonic())
        await e.feed("88", "88", close="88")      # stop crossed live
        assert e.types() == ["CREATED_ACTIVE"], e.types()
        assert e.rec().status == RecommendationStatusEnum.ACTIVE
    finally:
        await e.stop()
