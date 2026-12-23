"""Blocking Core workspace reads must leave lightweight health available."""
import asyncio
from contextlib import contextmanager
from threading import Event, Timer, get_ident

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from capitalguard.interfaces.api.routers import webapp


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/identity/workspace-role",
    "/owner/review-batches",
    "/owner/review-batches/42/preview",
    "/owner/operations-feed",
    "/owner/r5-readiness",
    "/owner/historical-quality",
    "/owner/historical-trust-readiness",
])
async def test_slow_workspace_sql_cannot_hold_the_event_loop(path, monkeypatch):
    entered, release = Event(), Event()
    monkeypatch.setattr(webapp.settings, "API_KEY", "fixture-key")

    @contextmanager
    def slow_database():
        entered.set()
        # Test-only fallback. A blocked event loop cannot run the probe that releases this.
        release.wait(10)
        raise HTTPException(status_code=503, detail="Synthetic database unavailable")
        yield

    monkeypatch.setattr(webapp, "session_scope", slow_database)
    monkeypatch.setattr(webapp, "independent_read_session", slow_database)
    app = FastAPI()
    app.include_router(webapp.router)

    @app.get("/health-probe")
    async def health():
        return {"entered": entered.is_set()}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        url = "/api/webapp" + path
        assert (await client.get(url, params={"actor_telegram_id": 42})).status_code in (401, 403)
        assert not entered.is_set()
        # This independent wall-clock release keeps the old implementation's red run bounded.
        falls_back = Event()

        def rescue():
            falls_back.set()
            release.set()

        timer = Timer(10, rescue)
        timer.start()
        slow = asyncio.create_task(client.get(url, params={"actor_telegram_id": 42}, headers={"Authorization": "Bearer fixture-key"}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            probe = await asyncio.wait_for(client.get("/health-probe"), timeout=5)
            assert probe.json() == {"entered": True}
            assert not falls_back.is_set(), "A DB-bound workspace read blocked the health route until the DB was released"
            assert not slow.done()
        finally:
            release.set()
            timer.cancel()
            assert (await slow).status_code == 503


@pytest.mark.asyncio
async def test_concurrent_role_reads_leave_actual_ready_route_responsive(monkeypatch, capsys):
    from time import perf_counter
    from types import SimpleNamespace
    from threading import Lock
    from capitalguard.interfaces.api import main

    monkeypatch.setattr(webapp.settings, "API_KEY", "fixture-key")
    monkeypatch.setattr(main, "spot_feed_enabled", lambda: False)
    monkeypatch.setattr(main, "_alert_feed_blind", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(main, "_stuck_receipt_count", lambda: 0)
    monkeypatch.setattr(main, "_plan_meter_lock_timeouts", lambda: 0)
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "d" * 40)
    app = FastAPI()
    app.include_router(webapp.router)
    app.get("/ready")(main.readiness_check)
    app.state.ready = True
    app.state.ptb_app = True
    app.state.runtime_status = "ready"
    app.state.degraded_tasks = set()
    app.state.services = {"alert_service": SimpleNamespace(is_running=lambda: True, last_tick_age_seconds=lambda: 0,
                                                               degraded_symbols=list, symbol_tick_ages=dict,
                                                               scalar_spot_trigger_count=lambda: 0, other_spot_trigger_count=lambda: 0)}
    monkeypatch.setattr(main, "app", app)
    keeps_running, first = Event(), Event()
    tally_lock = Lock()
    active = peak = 0

    @contextmanager
    def slow_database():
        nonlocal active, peak
        with tally_lock:
            active += 1
            peak = max(active, peak)
        first.set()
        try:
            keeps_running.wait(10)
            raise HTTPException(status_code=503, detail="Synthetic DB delay")
        finally:
            with tally_lock:
                active -= 1
        yield

    monkeypatch.setattr(webapp, "session_scope", slow_database)
    # Backstop only bounds a genuinely blocked /ready; the probe must return
    # while the DB is still held, not within a tight wall-clock budget that
    # loaded CI runners miss (822ms observed against the old 0.5s budget).
    backstop = Timer(10, keeps_running.set)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        backstop.start()
        start = perf_counter()
        calls = [asyncio.create_task(client.get("/api/webapp/identity/workspace-role", params={"actor_telegram_id": 42 + idx},
                                               headers={"Authorization": "Bearer fixture-key"})) for idx in range(8)]
        try:
            assert await asyncio.to_thread(first.wait, 5)
            probe = await asyncio.wait_for(client.get("/ready"), timeout=5)
            latency_ms = (perf_counter() - start) * 1000
            with capsys.disabled():
                print(f"Concurrent role requests=8; real /ready={probe.status_code}; elapsed_ms={latency_ms:.1f}; slow_db_released={keeps_running.is_set()}")
            assert probe.status_code == 200
            assert probe.json()["build_commit"] == "d" * 40
            assert not keeps_running.is_set(), "/ready waited for the artificial database delay"
            assert sum(call.done() for call in calls) == 0
        finally:
            keeps_running.set()
            backstop.cancel()
            assert [response.status_code for response in await asyncio.gather(*calls)] == [503] * len(calls)
    assert peak <= 4


@pytest.mark.asyncio
async def test_registered_legacy_channels_reads_only_verified_analyst_off_loop(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from capitalguard.domain.entities import UserType

    root_thread = get_ident()
    checked = []

    def authenticate(data, _):
        if data != "fixture-signed-envelope":
            raise ValueError("unsigned fixture")
        return {"id": 42}

    def find_user(telegram_id):
        checked.append((telegram_id, get_ident()))
        return SimpleNamespace(id=7, telegram_user_id=42, is_active=True, user_type=UserType.ANALYST)

    monkeypatch.setattr(webapp, "validate_telegram_data", authenticate)
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(object()))
    monkeypatch.setattr(webapp, "UserRepository", lambda _: SimpleNamespace(find_by_telegram_id=find_user))
    channel = SimpleNamespace(telegram_channel_id=-99, title="Test only", is_active=True)
    monkeypatch.setattr(webapp, "ChannelRepository", lambda _: SimpleNamespace(list_by_analyst=lambda actor, only_active: [channel]))
    app = FastAPI()
    app.include_router(webapp.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        endpoint = "/api/webapp/channels"
        unsigned = await client.get(endpoint, params={"initData": "unsigned"})
        assert unsigned.json()["ok"] is False
        assert checked == []
        allowed = await client.get(endpoint, params={"initData": "fixture-signed-envelope"})
    # paper_breakout_armed rides the initData-authenticated analyst response
    # (stage 4.3), never the public /ready summary; no native-spot owner here.
    assert allowed.json() == {"ok": True, "actor_telegram_id": 42, "paper_breakout_armed": False, "channels": [{"id": -99, "title": "Test only", "is_active": True}]}
    assert len(checked) == 1 and checked[0][0] == 42 and checked[0][1] != root_thread


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/portfolio?initData=fixture", "/read-models/trader/42", "/signal/7?actor_telegram_id=42"])
async def test_mixed_read_routes_dispatch_sql_off_the_api_loop(path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from capitalguard.domain.entities import UserType

    root = get_ident()
    visited = []
    in_sql = False

    @contextmanager
    def sql_scope():
        nonlocal in_sql
        assert get_ident() != root
        visited.append(get_ident())
        in_sql = True
        try:
            yield SimpleNamespace(get=lambda model, key, populate_existing=False: None)
        finally:
            in_sql = False

    def load_positions(*_args, **_kwargs):
        assert in_sql
        return []

    monkeypatch.setattr(webapp.settings, "API_KEY", "synthetic-key")
    monkeypatch.setattr(webapp, "validate_telegram_data", lambda *_: {"id": 42})
    monkeypatch.setattr(webapp, "_require_workspace_actor", lambda *_: SimpleNamespace(id=7, user_type=UserType.TRADER))
    monkeypatch.setattr(webapp, "session_scope", sql_scope)
    app = FastAPI()
    app.include_router(webapp.router)
    app.state.services = {
        "trade_service": SimpleNamespace(get_open_positions_for_user=load_positions),
        "performance_service": SimpleNamespace(get_trader_performance_report=lambda *_: {}, get_trader_funnel_metrics=lambda *_: {}),
        "lifecycle_service": SimpleNamespace(repo=SimpleNamespace(get=lambda *_: None)),
        "price_service": SimpleNamespace(),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                                 headers={"Authorization": "Bearer synthetic-key"}) as client:
        response = await client.get("/api/webapp" + path)
    assert response.status_code == 200
    assert response.json()["ok"] is (not path.startswith("/signal/"))
    assert len(visited) == 1 and not in_sql


@pytest.mark.asyncio
@pytest.mark.parametrize(("has_eligible_row", "expected"), [
    (False, "Signal not found"),
    (True, "Unable to load this data now"),
])
async def test_signal_detail_distinguishes_absence_from_mapper_failure(has_eligible_row, expected, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    # The real mapper returns None when a row has no valid targets. The row
    # itself still passes scalar/native eligibility, so it is not absent.
    row = SimpleNamespace(id=7, analyst_id=17, targets=[]) if has_eligible_row else None
    monkeypatch.setattr(webapp.settings, "API_KEY", "isolated-signal-fixture-key")
    monkeypatch.setattr(webapp, "_require_workspace_actor", lambda _session, _actor: SimpleNamespace(id=17))
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(SimpleNamespace(get=lambda model, key, populate_existing=False: None)))
    app = FastAPI()
    app.include_router(webapp.router)
    app.state.services = {
        "lifecycle_service": SimpleNamespace(repo=SimpleNamespace(
            get=lambda *_: row, _to_entity=RecommendationRepository._to_entity,
        )),
        "price_service": SimpleNamespace(),
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid") as client:
        response = await client.get("/api/webapp/signal/7", params={"actor_telegram_id": 123},
                                    headers={"Authorization": "Bearer isolated-signal-fixture-key"})
    assert response.status_code == 200
    assert response.json() == {"ok": False, "error": expected}
