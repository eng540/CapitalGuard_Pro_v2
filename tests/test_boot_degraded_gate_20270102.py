"""Boot-degraded scope gate (reviewer 20914, 2027-01-02).

Literal defect: ``degraded_scopes`` was stored in
``app.state.boot_progress_resume`` and logged only -- AlertService
never read it and never set ``_degraded_symbols`` /
``_worker_degraded`` -- so after ``completed`` the finisher started
observers and a Futures ``gap`` scope received live ticks, with
evaluation and sending proceeding over the hole.

Contract proven here, literally:
- the finisher hands degraded scopes to AlertService BEFORE start
  (and fails closed if a scope cannot be gated);
- a gated scope facing live ticks and ordinary replay produces no
  result and no send, while a healthy scope evaluates;
- ``resync_done`` alone never lifts the gate;
- the gate lifts only on documented verified recovery (named
  evidence; selective-recovery CLOSED + proven live resync), and
  UNPROVABLE never lifts it.
"""
import asyncio

import pytest

from capitalguard.infrastructure.db.models import (
    RecommendationStatusEnum)
from tests.test_alert_loop_lifecycle_e2e import _Env
from tests.test_reconcile_independent_session import registry  # noqa: F401

pytestmark = pytest.mark.asyncio

KEY = "BTCUSDT:Futures"
TARGETS = [{"price": "105", "close_percent": 100}]


async def _drain(env):
    await asyncio.wait_for(env.svc.price_queue.join(), 5)
    queue = env.svc._symbol_queues.get(KEY)
    if queue is not None:
        await asyncio.wait_for(queue.join(), 5)
    for task in list(env.rebuild_tasks):
        await asyncio.wait_for(task, 5)
    env.rebuild_tasks.clear()


async def test_gap_scope_no_result_no_send_until_verified_recovery(
        registry):
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", TARGETS, True)
    # Gate applied before start, exactly as the finisher does.
    applied = env.svc.apply_boot_degraded_scopes(
        {"binance:Futures:BTCUSDT": ["gap"]})
    assert applied == ["BTCUSDT"]
    assert "BTCUSDT" in env.svc.degraded_symbols()
    await env.start()
    try:
        # Evaluation marker before gated ticks (reviewer 20922:
        # assert it literally, not only structurally).
        from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
            EvaluationCheckpoint)

        def marker():
            env.s.expire_all()
            row = (env.s.query(EvaluationCheckpoint)
                   .filter_by(venue="binance", market="Futures",
                              symbol="BTCUSDT").first())
            return None if row is None else (
                row.last_evaluated_agg_id, row.batch_seq)

        marker_before = marker()
        # Live tick through the target: no result, no send.
        await env.feed(106, 106, 106)
        assert env.events() == []
        assert env.deliveries() == []
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert marker() == marker_before
        # Ordinary replay through the stop: still nothing.
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures", "low": 94,
            "high": 94, "close": 94, "replay": True, "agg_id": 7})
        await _drain(env)
        assert env.events() == []
        assert env.deliveries() == []
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        assert marker() == marker_before
        # A resync_done alone never lifts the boot gate.
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures",
            "control": "resync_done"})
        await _drain(env)
        assert "BTCUSDT" in env.svc.boot_gap_scopes()
        assert "BTCUSDT" in env.svc.degraded_symbols()
        await env.feed(106, 106, 106)
        assert env.events() == []
        # Lift without named evidence is refused.
        assert env.svc.clear_boot_degraded_scope(
            "BTCUSDT", evidence="") is False
        assert "BTCUSDT" in env.svc.boot_gap_scopes()
        # Documented verified recovery lifts it; evaluation resumes.
        assert env.svc.clear_boot_degraded_scope(
            "BTCUSDT",
            evidence="selective_recovery_closed:gap-1:verified"
                     "+live_resync_proven") is True
        assert env.svc.boot_gap_scopes() == {}
        await env.feed(106, 106, 106)
        assert "TP1_HIT" in env.types()
    finally:
        await env.stop()


async def test_healthy_scope_evaluates_while_gap_scope_gated(registry):
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", TARGETS, True)
    # A different scope is gated; BTCUSDT itself is healthy.
    env.svc.apply_boot_degraded_scopes(
        {("binance", "Futures", "ETHUSDT"): ("gap",)})
    assert env.svc.degraded_symbols() == ["ETHUSDT"]
    await env.start()
    try:
        await env.feed(106, 106, 106)
        assert "TP1_HIT" in env.types()
        assert "ETHUSDT" in env.svc.boot_gap_scopes()
    finally:
        await env.stop()


async def test_settlement_lift_requires_closed_and_live_resync(
        registry):
    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", TARGETS, True)
    env.svc.apply_boot_degraded_scopes(
        {"binance:Futures:BTCUSDT": ["gap"]})
    report = {"status": "unprovable",
              "gap": {"gap_id": "g1", "symbol": "BTCUSDT",
                      "market": "futures",
                      "start_time_ms": 1, "end_time_ms_exclusive": 2}}
    env.svc._live_resync_proven = lambda symbol, market: True
    env.svc._settle_selective_recovery_reports([report])
    assert "BTCUSDT" in env.svc.boot_gap_scopes()  # never lifts
    report["status"] = "closed"
    report["disposition"] = "evaluated_by_existing_engine_true_order"
    env.svc._live_resync_proven = lambda symbol, market: False
    env.svc._settle_selective_recovery_reports([report])
    assert "BTCUSDT" in env.svc.boot_gap_scopes()  # resync unproven
    env.svc._live_resync_proven = lambda symbol, market: True
    env.svc._settle_selective_recovery_reports([report])
    assert env.svc.boot_gap_scopes() == {}


async def test_finisher_applies_gate_before_start(monkeypatch):
    from capitalguard.interfaces.api import main as api

    order = []

    class FakeAlert:
        def apply_boot_degraded_scopes(self, degraded):
            order.append(("gate", dict(degraded)))
            return ["BTCUSDT"]

    async def fake_observers(alert_service, native_spot):
        order.append(("observers", None))

    class Outbox:
        async def start(self):
            order.append(("outbox", None))

    async def resume():
        api.app.state.boot_progress_resume = {
            "status": "completed", "scopes": {},
            "degraded_scopes": {"binance:Futures:BTCUSDT": ["gap"]}}

    monkeypatch.setattr(api, "_start_market_observers", fake_observers)
    api.app.state.ready = False
    api.app.state.runtime_status = "starting"
    await api._finish_boot_after_resume(
        asyncio.create_task(resume()), FakeAlert(), None, Outbox())
    assert [name for name, _ in order] == ["gate", "observers",
                                           "outbox"]
    assert order[0][1] == {"binance:Futures:BTCUSDT": ["gap"]}
    assert api.app.state.ready is True


async def test_finisher_fails_closed_when_gate_unapplicable(monkeypatch):
    from capitalguard.interfaces.api import main as api

    order = []

    async def fake_observers(alert_service, native_spot):
        order.append("observers")

    async def resume():
        api.app.state.boot_progress_resume = {
            "status": "completed", "scopes": {},
            "degraded_scopes": {"binance:Futures:BTCUSDT": ["gap"]}}

    monkeypatch.setattr(api, "_start_market_observers", fake_observers)
    api.app.state.ready = False
    api.app.state.runtime_status = "starting"
    # object() has no gate method: observers must not start.
    await api._finish_boot_after_resume(
        asyncio.create_task(resume()), object(), None, None)
    assert order == []
    assert api.app.state.ready is False
    assert api.app.state.runtime_status == "boot_resume_failed"


async def test_boot_hole_seeded_then_gate_lifts_on_closed_coverage(
        registry):
    """2027-01-02: boot holes seed durable gaps; after a verified
    close, a restart re-naming the hole lifts only with resync."""
    import json

    from capitalguard.application.services.selective_recovery_service import (
        SelectiveRecoveryService)
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventLog)
    from capitalguard.infrastructure.db.models.market_gap import (
        MarketGapRow)
    from capitalguard.infrastructure.db.models.progress_checkpoint import (
        PathProgressCheckpoint)

    env = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE,
               "100", "95", TARGETS, True)
    # Progress coverage [1,100] + [201,300]: hole 101-200.
    for point in ("received", "persisted"):
        env.s.add(PathProgressCheckpoint(
            venue="binance", market="Futures", symbol="BTCUSDT",
            point=point, origin_agg_id=1, contiguous_bound=100,
            max_seen_agg_id=300,
            coverage_json=json.dumps([[1, 100], [201, 300]]),
            holes_json=json.dumps(
                [{"start": 101, "end": 200,
                  "reason": f"{point}_gap"}]),
            fingerprint=""))
    for agg_id, stamp in ((100, 1_000_000), (201, 1_600_000)):
        env.s.add(MarketEventLog(
            venue="binance", market="Futures", symbol="BTCUSDT",
            agg_id=agg_id, price="100", qty="1",
            event_time_ms=stamp, receive_time_ms=stamp,
            sources="live", fingerprint="f" * 64,
            batch_seq=agg_id, position=0))
    env.s.commit()
    env.svc.apply_boot_degraded_scopes(
        {"binance:Futures:BTCUSDT": ["hole:received:101-200"]})
    service = SelectiveRecoveryService(
        repository=env.svc._selective_recovery_service().repository,
        enabled=True)
    env.svc._seed_boot_degraded_scopes(service)
    env.s.expire_all()
    rows = env.s.query(MarketGapRow).all()
    assert len(rows) == 1
    assert (rows[0].start_agg_id,
            rows[0].end_agg_id_exclusive) == (101, 201)
    assert (rows[0].start_time_ms,
            rows[0].end_time_ms_exclusive) == (1_000_000, 1_600_001)
    assert "BTCUSDT" in env.svc.boot_gap_scopes()
    # Verified close lands; restart re-names the same hole.
    rows[0].state = "CLOSED_NO_EFFECT"
    env.s.commit()
    env.svc._live_resync_proven = lambda symbol, market: False
    env.svc._seed_boot_degraded_scopes(service)
    assert "BTCUSDT" in env.svc.boot_gap_scopes()  # resync unproven
    assert env.s.query(MarketGapRow).count() == 1  # not re-seeded
    env.svc._live_resync_proven = lambda symbol, market: True
    env.svc._seed_boot_degraded_scopes(service)
    assert env.svc.boot_gap_scopes() == {}
    assert "BTCUSDT" not in env.svc.degraded_symbols()
