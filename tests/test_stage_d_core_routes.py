from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WatchedChannel, WebCommandAudit
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service


@pytest.fixture
def app(monkeypatch, db_session):
    monkeypatch.setattr(webapp.settings, "API_KEY", "stage-d-fixture-key")
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    monkeypatch.setattr(webapp, "independent_read_session", lambda: nullcontext(db_session))
    application = FastAPI()
    application.include_router(webapp.router)
    return application


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid",
                             headers={"Authorization": "Bearer stage-d-fixture-key"})


def _analyst(db_session, chat):
    return UserRepository(db_session).find_or_create(telegram_id=chat, user_type=UserType.ANALYST, is_active=True)


@pytest.mark.asyncio
async def test_existing_correction_routes_show_ordered_history_dedup_and_reject_other_actor(app, db_session):
    owner, rival = [_analyst(db_session, chat) for chat in (791220, 791221)]
    raw = "BTCUSDT LONG Entry: 100\nSL: 90\nTP1: 120"
    async with _client(app) as c:
        created = await c.post("/api/webapp/historical/intake", json={"actor_telegram_id": owner.telegram_user_id,
            "idempotency_key": "stage-d-intake-fixture", "source_kind": "MANUAL_ADMIN_IMPORT", "input_mode": "PASTE",
            "items": [{"item_key": "fixture", "raw_text": raw}]})
        assert created.status_code == 200, created.text
        before = created.json()["batch"]
        path = f"/api/webapp/historical/intake/{before['id']}"
        item = before["items"][0]
        correction = f"{path}/items/{item['id']}/correction"
        def body(telegram_id, index, value):
            return {"actor_telegram_id": telegram_id, "item_id": item["id"], "idempotency_key": f"stage-d-correction-{index}",
                    "fields": {"entry": value, "market": "FUTURES"}}
        assert (await c.post(correction, json=body(owner.telegram_user_id, 1, 102))).status_code == 200
        payload = body(owner.telegram_user_id, 2, 103)
        assert (await c.post(correction, json=payload)).status_code == 200
        assert (await c.post(correction, json=payload)).status_code == 200
        unauthorized = await c.post(correction, json=body(rival.telegram_user_id, 3, 105))
        assert unauthorized.status_code == 404 and unauthorized.json() == {"detail": "Historical batch not found"}
        assert (await c.get(path, params={"actor_telegram_id": rival.telegram_user_id})).status_code == 404
        after = (await c.get(path, params={"actor_telegram_id": owner.telegram_user_id})).json()["batch"]
    assert len(after["items"]) == after["total_records"] == 1
    row = after["items"][0]
    assert row["raw_text"] == raw and row["content_hash"] == item["content_hash"] and row["canonical"]["entry"] == "103"
    assert [e["changes"]["entry"]["after"] for e in row["correction_history"]] == ["102", "103"]
    assert all(datetime.fromisoformat(e["at"]).tzinfo is not None for e in row["correction_history"])
    assert db_session.execute(select(WebCommandAudit.actor_user_id).where(WebCommandAudit.command_type == "HISTORICAL_ITEM_CORRECTION")).scalars().all() == [owner.id, owner.id]


@pytest.mark.asyncio
async def test_pause_resume_is_private_and_existing_trade_stays_in_actual_alert_index(app, db_session):
    owner, rival = [_analyst(db_session, chat) for chat in (791222, 791223)]
    watch = WatchedChannel(user_id=owner.id, telegram_channel_id=-100771, channel_title="Fixture Channel", is_active=True)
    db_session.add(watch)
    db_session.flush()
    active = UserTrade(user_id=owner.id, watched_channel_id=watch.id, asset="ETHUSDT", side="LONG", market="Spot",
                       status=UserTradeStatusEnum.ACTIVATED, activated_at=datetime.now(timezone.utc), entry=Decimal(100),
                       stop_loss=Decimal(95), targets=[{"price": "110", "close_percent": 100}])
    db_session.add(active)
    db_session.flush()
    creation = _forward_service()
    path = "/api/webapp/channel-following"
    params = {"actor_telegram_id": owner.telegram_user_id}
    async with _client(app) as c:
        start = (await c.get(path, params=params)).json()["items"][0]
        command = {**params, "following": False, "expected_version": start["version"]}
        outsider = await c.post(f"{path}/{watch.id}", json={**command, "actor_telegram_id": rival.telegram_user_id})
        assert outsider.status_code == 404 and outsider.json() == {"detail": "Channel following not found"}
        paused = (await c.post(f"{path}/{watch.id}", json=command)).json()["item"]
        assert paused["following"] is False and paused["id"] == start["id"]
        blocked = await creation.create_trade_from_forwarding_async(
            user_id=str(owner.telegram_user_id), trade_data=dict(_FWD_DATA), original_text="fixture", db_session=db_session,
            status_to_set="WATCHLIST", original_published_at=None, channel_info={"id": watch.telegram_channel_id, "title": "Fixture"})
        assert blocked["success"] is False and "متوقفة" in blocked["error"]
        creation.dedup_service.check_and_record.assert_not_called()
        assert db_session.query(UserTrade).count() == 1
        triggers = RecommendationRepository().list_all_active_triggers_data(db_session)
        assert any(t["item_type"] == "user_trade" and t["id"] == active.id for t in triggers)
        assert RecommendationRepository().get_watched_channels_summary(db_session, owner.id)[0]["count"] == 1
        stale = await c.post(f"{path}/{watch.id}", json={**command, "following": True})
        assert stale.status_code == 409
        resume = {**command, "following": True, "expected_version": paused["version"]}
        assert (await c.post(f"{path}/{watch.id}", json=resume)).json()["item"]["following"] is True
        assert (await c.post(f"{path}/{watch.id}", json=resume)).json()["item"]["following"] is True
        assert (await c.get(path, params=params)).json()["items"][0]["id"] == start["id"]
    assert db_session.query(WatchedChannel).count() == 1 and db_session.query(UserTrade).count() == 1
    assert active.status == UserTradeStatusEnum.ACTIVATED and active.watched_channel_id == watch.id
