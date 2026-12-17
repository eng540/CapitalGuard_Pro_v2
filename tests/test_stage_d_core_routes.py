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
async def test_existing_correction_routes_show_ordered_history_dedup_and_reject_other_actor(app, db_session, monkeypatch):
    owner, rival = [_analyst(db_session, chat) for chat in (791220, 791221)]
    monkeypatch.setattr(webapp.settings, "TELEGRAM_ADMIN_CHAT_ID", owner.telegram_user_id)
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
                    "fields": {"entry": value, "market": "FUTURES"}, "note": f"fixture note {index}"}
        assert (await c.post(correction, json=body(owner.telegram_user_id, 1, 102))).status_code == 200
        payload = body(owner.telegram_user_id, 2, 103)
        assert (await c.post(correction, json=payload)).status_code == 200
        assert (await c.post(correction, json=payload)).status_code == 200
        mismatch = await c.post(correction, json={**payload, "note": "changed note"})
        assert mismatch.status_code == 409 and "different details" in mismatch.json()["detail"]
        unauthorized = await c.post(correction, json=body(rival.telegram_user_id, 3, 105))
        assert unauthorized.status_code == 404 and unauthorized.json() == {"detail": "Historical batch not found"}
        assert (await c.get(path, params={"actor_telegram_id": rival.telegram_user_id})).status_code == 404
        review = await c.get(f"/api/webapp/owner/review-batches/{before['id']}/preview", params={"actor_telegram_id": owner.telegram_user_id})
        assert review.status_code == 200 and review.json()["batch"]["can_approve"] is True
        approved = await c.post("/api/webapp/owner/review-batches", json={"actor_telegram_id": owner.telegram_user_id,
            "approved": True, "batch_id": before["id"], "reviewed_snapshot": review.json()["batch"]["snapshot"],
            "idempotency_key": "stage-d-approve-fixture"})
        assert approved.status_code == 200 and approved.json()["status"] == "VALIDATED"
        frozen = await c.post(correction, json=body(owner.telegram_user_id, 3, 105))
        assert frozen.status_code == 409 and "closed after batch review" in frozen.json()["detail"]
        assert (await c.post(correction, json=payload)).status_code == 200  # read-only replay after approval
        after = (await c.get(path, params={"actor_telegram_id": owner.telegram_user_id})).json()["batch"]
    assert len(after["items"]) == after["total_records"] == 1
    row = after["items"][0]
    assert row["raw_text"] == raw and row["content_hash"] == item["content_hash"] and row["canonical"]["entry"] == "103"
    assert [e["changes"]["entry"]["after"] for e in row["correction_history"]] == ["102", "103"]
    assert all(datetime.fromisoformat(e["at"]).tzinfo is not None for e in row["correction_history"])
    assert [e["note"] for e in row["correction_history"]] == ["fixture note 1", "fixture note 2"]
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


@pytest.mark.asyncio
async def test_registered_scalar_start_binds_crosspost_and_honors_actual_channel_pause(db_session, monkeypatch):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import (Channel, PublishedMessage, PublicationDelivery, Recommendation,
                                                        RecommendationStatusEnum, UserTradeEvent)
    from capitalguard.interfaces.telegram import commands
    from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard

    publisher, actor = [_analyst(db_session, chat) for chat in (791224, 791225)]
    primary, alternate = -1001711931, -1001711932
    channel = Channel(analyst_id=publisher.id, telegram_channel_id=primary, title="Original")
    db_session.add(channel)
    db_session.flush()
    rec = Recommendation(analyst_id=publisher.id, channel_id=channel.id, asset="BTCUSDT", side="LONG",
                         entry=100, stop_loss=90, targets=[{"price": "120", "close_percent": 100}],
                         market="Futures", status=RecommendationStatusEnum.PENDING)
    db_session.add(rec)
    db_session.flush()
    delivered = []
    for ix, cid in enumerate((primary, alternate), 1):
        post = PublishedMessage(recommendation_id=rec.id, telegram_channel_id=cid, telegram_message_id=ix)
        delivery = PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=cid, telegram_message_id=ix,
                                       operation="CREATE", status="SENT", idempotency_key=f"stage-d-crosspost-{ix}")
        db_session.add_all([post, delivery])
        delivered.append(delivery)
    paused = WatchedChannel(user_id=actor.id, telegram_channel_id=alternate, channel_title="Repost", is_active=False)
    db_session.add(paused)
    db_session.flush()
    handlers = []
    commands.register_commands(NS(add_handler=handlers.append))
    registered = next(handler for handler in handlers if "start" in getattr(handler, "commands", ()))
    class Scoped:
        def __call__(self):
            return db_session
        def remove(self):
            pass
    monkeypatch.setattr(uow, "SessionScoped", Scoped())
    monkeypatch.setattr(commands, "get_service", lambda *_: _forward_service())
    answered = AsyncMock()
    monkeypatch.setattr(commands, "_reply_with_menu", answered)
    monkeypatch.setattr("capitalguard.application.services.creation_service._schedule_arrival_after_commit", lambda *_: None)
    from unittest.mock import call
    updates_channel = -1001711930
    monkeypatch.setattr(commands.settings, "TELEGRAM_CHAT_ID", updates_channel)
    statuses = {updates_channel: "left", alternate: "member"}

    async def member(*, chat_id, user_id):
        return NS(user=NS(id=user_id), status=statuses[chat_id])

    bot = NS(get_chat_member=AsyncMock(side_effect=member))
    message = NS(reply_text=AsyncMock(), reply_html=AsyncMock())
    actor_chat = NS(id=actor.telegram_user_id, type="private")
    update = NS(effective_user=NS(id=actor.telegram_user_id, first_name="Fixture actor", username=None),
                effective_chat=actor_chat, effective_message=message, message=message)
    monkeypatch.setattr(commands.role_menu, "is_test_menu_actor", lambda *_: False)
    actor.is_active = False
    db_session.flush()
    url = public_channel_keyboard(rec.id, "FixtureBot", scalar_delivery_id=delivered[1].id).inline_keyboard[0][0].url
    token = url.split("start=")[-1]
    assert token == f"track_post_{delivered[1].id}"
    general = call(chat_id=updates_channel, user_id=actor.telegram_user_id)
    exact = call(chat_id=alternate, user_id=actor.telegram_user_id)

    async def start(value):
        bot.get_chat_member.reset_mock()
        await registered.callback(update, NS(bot=bot, args=[value], user_data={}))

    await start(token)
    assert bot.get_chat_member.await_args_list == [general]
    assert message.reply_html.await_count == 1 and not actor.is_active and db_session.query(UserTrade).count() == 0
    statuses[updates_channel] = "member"
    statuses[alternate] = "left"
    await start(token)
    assert bot.get_chat_member.await_args_list == [general, exact]
    # Existing onboarding remains: joining the general channel activates the
    # account, but that never confers membership of the publication channel.
    assert actor.is_active and db_session.query(UserTrade).count() == 0
    assert message.reply_text.call_args.args == (commands._SCALAR_TRACK_UNAVAILABLE,)
    await start(f"track_{rec.id}")
    assert bot.get_chat_member.await_args_list == [general]
    assert db_session.query(UserTrade).count() == 0, "a legacy cross-post must not silently track its primary channel"
    assert message.reply_text.call_args.args == (commands._SCALAR_TRACK_UNAVAILABLE,)
    statuses[alternate] = "member"
    await start(token)
    assert bot.get_chat_member.await_args_list == [general, exact]
    assert "متوقفة" in answered.call_args.args[2]
    assert db_session.query(UserTrade).count() == 0
    paused.is_active = True
    db_session.flush()
    await start(token)
    assert bot.get_chat_member.await_args_list == [general, exact]
    tracked = db_session.query(UserTrade).one()
    event = db_session.query(UserTradeEvent).filter_by(user_trade_id=tracked.id, event_type="TRACKING_STARTED").one()
    assert tracked.watched_channel_id == paused.id
    assert event.event_data["scalar_source_delivery_id"] == delivered[1].id
    assert event.event_data["scalar_source_message_id"] == 2
