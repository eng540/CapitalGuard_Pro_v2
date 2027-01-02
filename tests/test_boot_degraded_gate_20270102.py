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
        # Live tick through the target: no result, no send.
        await env.feed(106, 106, 106)
        assert env.events() == []
        assert env.deliveries() == []
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
        # Ordinary replay through the stop: still nothing.
        await env.svc.price_queue.put({
            "symbol": "BTCUSDT", "market": "Futures", "low": 94,
            "high": 94, "close": 94, "replay": True, "agg_id": 7})
        await _drain(env)
        assert env.events() == []
        assert env.deliveries() == []
        assert env.rec().status == RecommendationStatusEnum.ACTIVE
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
