"""Live tracking while a symbol is degraded (2026-12-31 comparison, 5/8 live
mismatches): evaluation was suspended symbol-wide until resync_done.
Probable environmental diagnosis (no /ready reference older than
13:32 UTC that day proves the degradation window): recommendations
created during the degradation (BTC MARKET targets, weighted BTC
entries/targets) never recorded live crossings that the connected
stream itself proved, while pre-gap recommendations correctly stay
held for ordered replay. A trigger created after the gap start has
its whole lifecycle inside the live stream's evidence: live ticks must
evaluate it even while the symbol stays degraded for the gap horizon,
without advancing the evaluated frontier over the unevaluated gap.
The creation boundary fails closed: no tolerance passes a pre-gap
creation, and an unknown gap start proves nothing post-gap.
"""
import asyncio
import time

import pytest

from tests.test_alert_loop_lifecycle_e2e import _Env, KEY, registry  # noqa
from capitalguard.infrastructure.db.models import RecommendationStatusEnum

pytestmark = pytest.mark.asyncio


async def _control(e, payload):
    await e.svc.price_queue.put(payload)
    await asyncio.wait_for(e.svc.price_queue.join(), 5)
    q = e.svc._symbol_queues.get(KEY)
    if q is not None:
        await asyncio.wait_for(q.join(), 5)


async def _resync_start(e, gap_started_mono):
    sym, mkt = KEY.split(":")
    await _control(e, {"control": "resync_start", "symbol": sym,
                       "gap_started_mono": gap_started_mono})


async def _feed_agg(e, agg_id, price):
    sym, mkt = KEY.split(":")
    await _control(e, {"symbol": sym, "market": mkt, "low": price,
                       "high": price, "close": price, "agg_id": agg_id})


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


async def test_created_just_before_gap_start_stays_held(registry):
    # Boundary fails closed: created ~1.5s BEFORE the gap start must
    # stay held for ordered replay; no tolerance may pass it as
    # post-gap (reviewer HOLD on e2250650).
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True)
    await e.start()
    try:
        await _resync_start(e, time.monotonic() + 1.5)
        await e.feed("88", "88", close="88")      # stop crossed live
        assert e.types() == ["CREATED_ACTIVE"], e.types()
        assert e.rec().status == RecommendationStatusEnum.ACTIVE
    finally:
        await e.stop()


async def test_created_just_after_gap_start_evaluates_live(registry):
    # Other side of the boundary: gap started 2s before creation, so
    # the whole lifecycle is inside the live stream's evidence.
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True)
    await e.start()
    try:
        await _resync_start(e, time.monotonic() - 2)
        await e.feed("111", "111", close="111")   # target crossed live
        assert e.rec().status == RecommendationStatusEnum.CLOSED, e.types()
    finally:
        await e.stop()


async def test_unknown_gap_start_fails_closed(registry):
    # A resync_start without a gap start (and a stale one from an
    # earlier episode) must never prove a trigger post-gap.
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True)
    await e.start()
    try:
        await _resync_start(e, time.monotonic() - 3600)
        sym, _mkt = KEY.split(":")
        await _control(e, {"control": "resync_start", "symbol": sym})
        assert not e.svc.__dict__.get("_gap_started_wall", {}).get(sym)
        await e.feed("88", "88", close="88")      # stop crossed live
        assert e.types() == ["CREATED_ACTIVE"], e.types()
        assert e.rec().status == RecommendationStatusEnum.ACTIVE
    finally:
        await e.stop()


async def test_partial_live_work_keeps_watermark_behind_gap(registry):
    # The evaluated frontier (durable watermark cap) must not advance
    # over a tick only partially evaluated (post-gap triggers) while
    # the gap horizon stays unevaluated.
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 50},
              {"price": "120", "close_percent": 100}],
             True, created_active=True)
    await e.start()
    try:
        await _feed_agg(e, 100, "105")            # fully evaluated
        assert e.svc._evaluated_frontier(KEY) == 100
        await _resync_start(e, time.monotonic() - 3600)
        await _feed_agg(e, 101, "111")            # TP1, partial only
        assert "TP1_HIT" in e.types(), e.types()
        assert e.svc._evaluated_frontier(KEY) == 100
        assert "BTCUSDT" in e.svc.degraded_symbols()
    finally:
        await e.stop()


async def test_pre_gap_trigger_closes_after_catchup_completes(registry):
    # Held during degradation; once resync_done completes the
    # catch-up, live evaluation resumes and the stop closes it.
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True, created_days_ago=2)
    await e.start()
    try:
        await _resync_start(e, time.monotonic())
        await e.feed("88", "88", close="88")      # held: no close
        assert e.types() == ["CREATED_ACTIVE"], e.types()
        sym, mkt = KEY.split(":")
        await _control(e, {"control": "resync_done", "symbol": sym,
                           "market": mkt})
        assert "BTCUSDT" not in e.svc.degraded_symbols()
        await e.feed("88", "88", close="88")      # now judged live
        assert "FINAL_CLOSE" in e.types(), e.types()
        assert e.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


async def test_post_gap_boundary_is_fail_closed(registry):
    # Deterministic boundary: a trigger outside the replay horizon
    # (e.g. created before the gap, loaded into the index after
    # resync_start) is post-gap only if created at/after the gap
    # start itself. Any tolerance passes pre-gap creations.
    from datetime import datetime, timezone
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
             "100", "90",
             [{"price": "110", "close_percent": 100}],
             True, created_active=True)
    gap_wall = 1_800_000_000.0
    e.svc._replay_snapshot_map()[KEY] = frozenset()
    e.svc.__dict__["_gap_started_wall"] = {"BTCUSDT": gap_wall}
    def trig(tid, offset):
        return {"id": tid,
                "created_at": datetime.fromtimestamp(
                    gap_wall + offset, tz=timezone.utc)}
    ids = e.svc._post_gap_live_ids(
        KEY, [trig(1, -1.5), trig(2, -0.1), trig(3, 0), trig(4, 0.1)])
    assert ids == {3, 4}, ids
