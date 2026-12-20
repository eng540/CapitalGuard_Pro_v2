"""Historical outcome load must not take the workers needed by readiness."""
import asyncio
from contextlib import contextmanager
from threading import Event, Lock, get_ident
from types import SimpleNamespace

import httpx
import pytest
from anyio import CapacityLimiter
from fastapi import FastAPI

from capitalguard.interfaces.api import main
from capitalguard.interfaces.api.routers import webapp


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(webapp.settings, "API_KEY", "fixture-key")
    monkeypatch.setattr(main, "spot_feed_enabled", lambda: False)
    monkeypatch.setattr(main, "_alert_feed_blind", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main, "_stuck_receipt_count", lambda: 0)
    monkeypatch.setattr(main, "_plan_meter_lock_timeouts", lambda: 0)
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "outcome-isolation-fixture")
    instance = FastAPI()
    instance.include_router(webapp.router)
    instance.get("/health")(main.health_check)
    instance.get("/ready")(main.readiness_check)
    instance.state.ready = True
    instance.state.ptb_app = True
    instance.state.runtime_status = "ready"
    instance.state.degraded_tasks = set()
    instance.state.services = {"alert_service": SimpleNamespace(is_running=lambda: True, last_tick_age_seconds=lambda: 0,
                                                                 degraded_symbols=list, symbol_tick_ages=dict,
                                                                 scalar_spot_trigger_count=lambda: 0, other_spot_trigger_count=lambda: 0)}
    monkeypatch.setattr(main, "app", instance)
    return instance


POST = "/api/webapp/historical/intake/outcome"
BODY = {"actor_telegram_id": 42, "operation_key": "fixture-outcome-0001"}
AUTH = {"Authorization": "Bearer fixture-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize('coverage_known', [True, False], ids=['healthy_empty_coverage', 'unknown_coverage'])
async def test_saturating_outcome_cannot_starve_real_health_or_readiness(app, monkeypatch, coverage_known):
    if not coverage_known:
        monkeypatch.delattr(app.state.services['alert_service'], 'scalar_spot_trigger_count')
    release, four_entered, default_lane_full = Event(), Event(), Event()
    lock = Lock()
    opened = closed = active = peak = 0
    root = get_ident()

    @contextmanager
    def slow_sql():
        nonlocal opened, closed, active, peak
        thread = get_ident()
        assert thread != root
        with lock:
            opened += 1
            active += 1
            peak = max(peak, active)
            if opened == 4:
                four_entered.set()
            if opened == 40:
                default_lane_full.set()
        try:
            # A finite test-only rescue timeout prevents a deadlock on old code.
            release.wait(3)
            yield SimpleNamespace(thread=thread, get=lambda model, key, populate_existing=False: None, get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
        finally:
            assert get_ident() == thread
            with lock:
                closed += 1
                active -= 1

    def authorize(session, actor, *, surface=None):
        assert session.thread == get_ident() != root and actor == 42 and surface == "historical_intake"
        return SimpleNamespace(id=17)

    def outcome(_self, session, *, actor_id, operation_key):
        assert session.thread == get_ident() != root and actor_id == 17 and operation_key == BODY["operation_key"]
        return {"ok": True, "state": "NOT_VISIBLE"}

    monkeypatch.setattr(webapp, "independent_read_session", slow_sql)
    monkeypatch.setattr(webapp, "_require_workspace_actor", authorize)
    monkeypatch.setattr(webapp.HistoricalWebIntakeService, "read_intake_outcome", outcome)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        assert (await client.post(POST, json=BODY)).status_code in (401, 403)
        assert opened == 0
        calls = [asyncio.create_task(client.post(POST, json=BODY, headers=AUTH)) for _ in range(44)]
        try:
            assert await asyncio.to_thread(four_entered.wait, 1)
            # On the old route 40 default workers enter and even health cannot
            # use that pool. On the bounded route excess outcomes finish instead.
            for _ in range(50):
                if default_lane_full.is_set() or sum(task.done() for task in calls) == 40:
                    break
                await asyncio.sleep(0.01)
            probes = await asyncio.wait_for(asyncio.gather(client.get("/health"), client.get("/ready")), 0.8)
            if coverage_known:
                assert [probe.status_code for probe in probes] == [200, 200]
                assert probes[1].json()["build_commit"] == "outcome-isolation-fixture"
            else:
                assert [probe.status_code for probe in probes] == [200, 503]
                details = probes[1].json()["detail"]
                assert details["build_commit"] == "outcome-isolation-fixture"
                assert details["checks"]["alert_scalar_spot_degradation"] == "COVERAGE_UNVERIFIABLE"
            assert not release.is_set() and peak == 4
        finally:
            release.set()
            results = await asyncio.gather(*calls)
    assert opened == closed == 4
    assert [result.status_code for result in results].count(200) == 4
    rejects = [result for result in results if result.status_code == 503]
    assert len(rejects) == 40
    assert all(result.headers["Retry-After"] == "1" and result.headers["Cache-Control"] == "no-store" for result in rejects)


@pytest.mark.asyncio
async def test_outcome_does_not_open_session_while_workspace_lane_is_full(app, monkeypatch):
    limiter = CapacityLimiter(4)
    app.state.workspace_db_read_limiter = limiter
    borrowers = [object() for _ in range(4)]
    for borrower in borrowers:
        limiter.acquire_on_behalf_of_nowait(borrower)
    monkeypatch.setattr(webapp, "independent_read_session", lambda: pytest.fail("DB opened behind saturated workspace lane"))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
            result = await asyncio.wait_for(client.post(POST, json=BODY, headers=AUTH), 1.5)
        assert result.status_code == 503
        assert result.json() == {"detail": {"code": "HISTORICAL_OUTCOME_BUSY"}}
        assert app.state.historical_outcome_db_admission.borrowed_tokens == 0
    finally:
        for borrower in borrowers:
            limiter.release_on_behalf_of(borrower)


@pytest.mark.asyncio
async def test_started_outcome_keeps_success_past_queue_deadline(app, monkeypatch):
    from math import isinf
    from time import perf_counter
    from anyio import current_effective_deadline
    from capitalguard.interfaces.api import workspace_worker

    dispatch_deadlines = []
    entered, unblock = Event(), Event()
    original_dispatch = workspace_worker.to_thread.run_sync

    async def observe_dispatch(*args, **kwargs):
        dispatch_deadlines.append(current_effective_deadline())
        return await original_dispatch(*args, **kwargs)

    @contextmanager
    def sql():
        entered.set()
        assert unblock.wait(2)
        yield SimpleNamespace(get=lambda model, key, populate_existing=False: None, get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))

    monkeypatch.setattr(workspace_worker.to_thread, "run_sync", observe_dispatch)
    monkeypatch.setattr(webapp, "independent_read_session", sql)
    monkeypatch.setattr(webapp, "_require_workspace_actor", lambda *_args, **_kwargs: SimpleNamespace(id=17))
    saved = {"ok": True, "state": "SAVED", "batch_id": 89, "batch_ref": "FIXTURE-89"}
    monkeypatch.setattr(webapp.HistoricalWebIntakeService, "read_intake_outcome", lambda *_args, **_kwargs: saved)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        task = asyncio.create_task(client.post(POST, json=BODY, headers=AUTH))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            started = perf_counter()
            await asyncio.sleep(0.35)
            assert perf_counter() - started > 0.25 and not task.done()
        finally:
            unblock.set()
            response = await task
        assert response.status_code == 200 and response.json() == saved
        assert len(dispatch_deadlines) == 1 and isinf(dispatch_deadlines[0]), "queue deadline was still active at worker dispatch"
        assert app.state.workspace_db_read_limiter.borrowed_tokens == 0
        assert app.state.historical_outcome_db_admission.borrowed_tokens == 0
