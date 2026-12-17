"""Blocking Core workspace reads must leave lightweight health available."""
import asyncio
from contextlib import contextmanager
from threading import Event, Timer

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
        release.wait(0.8)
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

        timer = Timer(0.4, rescue)
        timer.start()
        slow = asyncio.create_task(client.get(url, params={"actor_telegram_id": 42}, headers={"Authorization": "Bearer fixture-key"}))
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            probe = await client.get("/health-probe")
            assert probe.json() == {"entered": True}
            assert not falls_back.is_set(), "A DB-bound workspace read blocked the health route until the DB was released"
            assert not slow.done()
        finally:
            release.set()
            timer.cancel()
            assert (await slow).status_code == 503
