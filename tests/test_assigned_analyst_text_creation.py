"""Acceptance proof for private typed creation on the existing Telegram path.

Telegram transport, the text reader, and market data are local fixtures. Real
handler registration, role lookup, signed review, Core confirmation and the
transactional publication outbox run against the test database.
"""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from telegram import CallbackQuery, Chat, Message, MessageEntity, MessageOriginChannel, Update, User
from telegram.ext import Application, ExtBot

from capitalguard.application.services import single_truth_eval
from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.application.services.web_command_service import WebCommandService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import Channel, HistoricalForwardReceipt, PublicationDelivery, Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram import conversation_handlers as creation
from capitalguard.interfaces.telegram import historical_forwarding_handler as history
from capitalguard.interfaces.telegram import text_signal_handler as text_signal
from capitalguard.interfaces.telegram import unrecognized_text
from capitalguard.interfaces.telegram.handlers import register_all_handlers


PASTE = "BTCUSDT LONG Futures LIMIT\nEntry: 100\nStop: 95\nTargets: 110@100"
OWNER_ID, ASSIGNED_ID, TRADER_ID = 840101, 840102, 840103
CHANNELS = (-100840111, -100840112)
FORWARD_TEXT = "#BTC long futures entry 100 stop 95 target 110"
FORWARD_READING = {
    "message_kind": "SIGNAL", "asset": {"value": "BTC", "evidence": "#BTC"}, "entry_kind": "SINGLE",
    "side": {"value": "LONG", "source": "STATED", "evidence": "long"},
    "entries": [{"price": "100", "evidence": "100"}], "stop_loss": {"value": "95", "evidence": "95"},
    "targets": [{"price": "110", "evidence": "110"}], "market": {"value": "FUTURES", "evidence": "futures"},
}


class ScriptedTelegram:
    def __init__(self, app, telegram_id):
        self.app = app
        self.chat = Chat(telegram_id, "private")
        self.actor = User(telegram_id, "Fixture analyst", False)
        self.bot_user = User(1, "Fixture bot", True, username="fixture_bot")
        self.sent = []
        self.errors = []
        self.next_id = 0
        self.now = datetime.now(timezone.utc)

    async def post(self, endpoint, data=None):
        payload = dict(data or {})
        self.sent.append((endpoint, payload))
        if endpoint == "getMe":
            return self.bot_user.to_dict()
        if endpoint in ("sendMessage", "editMessageText", "editMessageReplyMarkup"):
            assert payload.get("chat_id") == self.chat.id, "fixture must never post to a channel"
            return {"message_id": int(payload.get("message_id", 1000 + len(self.sent))),
                    "date": int(self.now.timestamp()), "chat": {"id": self.chat.id, "type": "private"}}
        return True

    async def text(self, body, *, forward_origin=None, reply_to=None):
        self.next_id += 1
        entities = [MessageEntity("bot_command", 0, len(body))] if body.startswith("/") else None
        msg = Message(self.next_id, self.now, self.chat, from_user=self.actor,
                      text=body, entities=entities, forward_origin=forward_origin, reply_to_message=reply_to)
        msg.set_bot(self.app.bot)
        await self.app.process_update(Update(self.next_id, message=msg))
        assert not self.errors, self.errors

    async def press(self, action, *, channel_id=None):
        number, payload = next((i, p) for i, (_, p) in reversed(list(enumerate(self.sent, 1)))
                               if p.get("reply_markup") is not None)
        markup = payload["reply_markup"]
        buttons = (markup.inline_keyboard if hasattr(markup, "inline_keyboard") else markup["inline_keyboard"])
        callbacks = [button.callback_data if hasattr(button, "callback_data") else button.get("callback_data")
                     for row in buttons for button in row]
        data = next(cb for cb in callbacks if cb and (cb == action or cb.startswith(action + ":"))
                    and (channel_id is None or str(channel_id) in cb.split(":")))
        self.next_id += 1
        ix = int(payload.get("message_id", 1000 + number))
        msg = Message(ix, self.now, self.chat, from_user=self.bot_user)
        msg.set_bot(self.app.bot)
        query = CallbackQuery(str(self.next_id), self.actor, "fixture-chat", message=msg, data=data)
        query.set_bot(self.app.bot)
        await self.app.process_update(Update(self.next_id, callback_query=query))
        assert not self.errors, self.errors

    def last_text(self):
        return next(p["text"] for _, p in reversed(self.sent) if "text" in p)


def harness(monkeypatch, db_session, role):
    monkeypatch.setattr(settings, "API_KEY", "fixture-telegram-preview-key")
    monkeypatch.setattr(settings, "TELEGRAM_WEB_APP_URL", "")
    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_URL", "")
    monkeypatch.setattr(text_signal, "_EDIT_REGISTRY", {})
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", OWNER_ID)
    monkeypatch.setattr(unrecognized_text, "_RATE", {})
    repo = UserRepository(db_session)
    owner = repo.find_or_create(OWNER_ID, is_active=True, user_type=UserType.ANALYST)
    assigned = repo.find_or_create(ASSIGNED_ID, is_active=True)
    trader = repo.find_or_create(TRADER_ID, is_active=True)
    assert assigned.user_type == UserType.TRADER
    result = WebCommandService().assign_analyst(db_session, actor_telegram_id=owner.telegram_user_id,
                                              target_telegram_id=assigned.telegram_user_id,
                                              idempotency_key="assign-telegram-paste-fixture")
    assert result["changed"] and assigned.user_type == UserType.ANALYST
    actor = {"owner": owner, "assigned": assigned, "trader": trader}[role]
    for n, channel_id in enumerate(CHANNELS, 1):
        db_session.add(Channel(analyst_id=actor.id, telegram_channel_id=channel_id,
                               title=f"قناة تجريبية {n}", is_active=True))
    db_session.flush()

    class TestSession:
        def __call__(self):
            return db_session

        def remove(self):
            pass

    monkeypatch.setattr(uow, "SessionScoped", TestSession())
    monkeypatch.setattr(creation, "independent_read_session", lambda: nullcontext(db_session))
    # Stage 5 wrong-side LIMIT guard: a LONG LIMIT entry (100 in these
    # fixtures) must wait at/below the live price, so the fixture live
    # price sits above the entry. STOP_MARKET fixtures override it below.
    price = SimpleNamespace(get_cached_price=AsyncMock(return_value=102.0))
    writer_repo = RecommendationRepository()
    notifier = SimpleNamespace(post_to_channel=AsyncMock(side_effect=AssertionError("external post forbidden")))
    outbox = PublicationOutboxService(writer_repo, notifier)
    writer = CreationService(writer_repo, notifier, Mock(), price, outbox_service=outbox)
    activation = Mock()
    monkeypatch.setattr(writer, "schedule_activation_after_commit", activation)
    trade = SimpleNamespace(get_recent_assets_for_user=Mock(return_value=[]))
    monkeypatch.setattr(creation, "get_service", lambda _ctx, name, _type: {
        "creation_service": writer, "price_service": price, "trade_service": trade,
    }[name])
    reader = AsyncMock(return_value=SimpleNamespace(stage=True, data={
        "asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95",
        # Owner correction 2026-12-27: market/order_type are the AI
        # reading's fields; a correct reading of PASTE is Futures/LIMIT.
        "targets": [{"price": "110", "close_percent": 100}], "market": "Futures", "order_type": "LIMIT",
    }))
    monkeypatch.setattr(text_signal, "read_signal_text", reader)

    app = Application.builder().token("123456:TESTTOKEN").build()
    telegram = ScriptedTelegram(app, actor.telegram_user_id)

    async def post(_bot, endpoint, data=None, *args, **kwargs):
        return await telegram.post(endpoint, data)

    monkeypatch.setattr(ExtBot, "_post", post)
    register_all_handlers(app)
    async def on_error(_update, context):
        telegram.errors.append(context.error)
    app.add_error_handler(on_error)
    return telegram, actor, reader, activation, notifier


def assert_not_published(db_session, activation, notifier):
    assert db_session.scalars(select(Recommendation)).all() == []
    assert db_session.scalars(select(PublicationDelivery)).all() == []
    activation.assert_not_called()
    notifier.post_to_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "assigned"])
@pytest.mark.parametrize("inside", [False, True], ids=["outside-flow", "inside-flow"])
async def test_private_paste_reaches_the_same_review_and_queues_only_the_approved_limit(
    monkeypatch, db_session, role, inside,
):
    tg, actor, reader, activation, notifier = harness(monkeypatch, db_session, role)
    async with tg.app:
        if inside:
            await tg.text("/newrec")
            await tg.press("method_text")
        await tg.text(PASTE)
        preview = tg.app.user_data[tg.chat.id][text_signal.PREVIEW_KEY]
        assert preview["order_type"] == "LIMIT" and not preview.get("order_type_inferred")
        assert "لن يُنشر شيء قبل اعتمادك" in tg.last_text()
        assert "LIMIT" in tg.last_text() and "MARKET" not in tg.last_text()
        reader.assert_awaited_once_with(PASTE, actor.id)
        assert_not_published(db_session, activation, notifier)

        await tg.press("txtrec:ed:values")
        assert "تعديل القيم" in tg.last_text() and "entry=" in tg.last_text()
        prompt = Message(1000 + len(tg.sent), tg.now, tg.chat, from_user=tg.bot_user)
        await tg.text("notes=ملاحظة تجريبية", reply_to=prompt)
        assert preview["notes"] == "ملاحظة تجريبية"
        assert preview["order_type"] == "LIMIT"
        assert_not_published(db_session, activation, notifier)
        await tg.press("txtrec:ok")
        assert "LIMIT" in tg.last_text()
        assert_not_published(db_session, activation, notifier)
        await tg.press("rec:choose_channels")
        assert "اختر القنوات للنشر" in tg.last_text()
        await tg.press("pub:toggle", channel_id=CHANNELS[1])
        await tg.press("pub:toggle", channel_id=CHANNELS[0])
        await tg.press("pub:cf")
        assert "لم تُختر قنوات بعد" in tg.last_text()
        assert_not_published(db_session, activation, notifier)
        await tg.press("pub:toggle", channel_id=CHANNELS[0])
        await tg.press("pub:cf")
        assert "قناة تجريبية 1" in tg.last_text() and "قناة تجريبية 2" not in tg.last_text()
        assert_not_published(db_session, activation, notifier)
        await tg.press("rec:publish")
        assert "اعتُمدت التوصية وحُفظت" in tg.last_text()
        rec = db_session.scalars(select(Recommendation)).one()
        delivery = db_session.scalars(select(PublicationDelivery)).one()
        assert rec.analyst_id == actor.id and rec.order_type.value == "LIMIT" and rec.entry == Decimal("100")
        assert delivery.recommendation_id == rec.id and delivery.telegram_channel_id == CHANNELS[0]
        assert delivery.status == "PENDING"
        activation.assert_called_once()
        notifier.post_to_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role,source", [("trader", "inside"), ("trader", "outside"),
    ("owner", "forward"), ("assigned", "forward"), ("trader", "forward")])
async def test_non_authoring_sources_never_create(monkeypatch, db_session, role, source):
    # This spy is on the historical reader, not the registration or routing. No real reader or venue is contacted.
    from capitalguard.application.services.historical_ai_routing import PROVIDER_FAILURE, RoutingDecision
    historical_read = AsyncMock(return_value=(RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "fixture", {},
                                                               "AI_PROVIDER_UNAVAILABLE"), []))
    monkeypatch.setenv("AI_SERVICE_URL", "https://fixture.invalid")
    monkeypatch.setattr(history, "single_truth_live", lambda: False)
    monkeypatch.setattr(history, "make_http_ai_call", lambda *a, **k: None)
    monkeypatch.setattr(history, "make_ai_first_call", lambda *_: (None, {}))
    monkeypatch.setattr(history, "route_text_ai_first_verified", historical_read)
    monkeypatch.setattr(history, "defer_provider_failure", AsyncMock(return_value=False))
    if source == "forward":
        monkeypatch.setattr(history, "single_truth_live", lambda: True)
        monkeypatch.setenv("HISTORICAL_AI_ROUTING_MODE", "SINGLE_TRUTH")
        forward_read = AsyncMock(return_value=FORWARD_READING)
        materialize = AsyncMock()
        queue_historical_result = AsyncMock()
        monkeypatch.setattr(single_truth_eval, "call_reader", forward_read)
        monkeypatch.setattr(history, "_materialize_historical_content", materialize)
        monkeypatch.setattr(history, "_queue_direct_intake_result", queue_historical_result)
    tg, actor, reader, activation, notifier = harness(monkeypatch, db_session, role)
    async with tg.app:
        if source == "inside":
            await tg.text("/newrec")
            assert "للمحللين" in tg.last_text()
            historical_read.assert_not_awaited()
        else:
            forward = (MessageOriginChannel(tg.now - timedelta(days=1), Chat(-100840120, "channel", title="مصدر تجريبي"), 77)
                       if source == "forward" else None)
            await tg.text(FORWARD_TEXT if forward else PASTE, forward_origin=forward)
            if forward:
                forward_read.assert_awaited_once()
                historical_read.assert_not_awaited()
                receipt = db_session.scalars(select(HistoricalForwardReceipt)).one()
                assert (receipt.forwarding_user_id, receipt.source_chat_id, receipt.source_message_id) == (actor.id, -100840120, 77)
                assert receipt.source_message_timestamp.replace(tzinfo=timezone.utc) == forward.date
                assert receipt.raw_text == FORWARD_TEXT
                materialize.assert_awaited_once_with(db_session, actor, receipt, image_result=None)
                queue_historical_result.assert_awaited_once()
            else:
                historical_read.assert_awaited_once()
        assert text_signal.PREVIEW_KEY not in tg.app.user_data[tg.chat.id]
        assert creation.DRAFT_KEY not in tg.app.user_data[tg.chat.id]
        reader.assert_not_awaited()
        assert_not_published(db_session, activation, notifier)


def test_wrong_side_limit_rejection_is_named_not_generic():
    # Stage 5 Core message embeds the live price; the review mapping must
    # name the defect (fixed text, no echoed runtime value), never fall
    # through to the generic UNMAPPED_VALIDATION rejection.
    from capitalguard.application.services.creation_service import (
        RecommendationValidationError)
    exc = RecommendationValidationError(
        "سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي "
        "(98): شراء LONG ينتظر عند السعر أو دونه، وبيع SHORT عند السعر أو فوقه. "
        "استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري.")
    code, reason = creation._review_validation_error(exc)
    assert code == "LIMIT_ENTRY_WRONG_SIDE"
    assert "LIMIT" in reason and "STOP_MARKET" in reason and "98" not in reason
