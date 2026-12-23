from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat, Message, Update
from telegram.error import TimedOut
from telegram.ext import Application, ExtBot

from capitalguard.application.services import channel_post_edit_audit as audit
from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import Channel, PublicationDelivery, PublishedMessage
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.interfaces.telegram import handlers
from tests.test_publication_outbox import _recommendation

CHANNEL = -10012345
POST = 71
AUTHOR = 811701
ADMIN = 811702
T = 1797500000


def ack(text, timestamp, *, edited=False):
    when = datetime.fromtimestamp(timestamp, timezone.utc)
    return SimpleNamespace(chat=SimpleNamespace(id=CHANNEL), message_id=POST, text=text,
                           date=when, edit_date=when if edited else None)


@pytest.fixture
def scene(monkeypatch, db_session):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(ADMIN))
    monkeypatch.setattr(pub, "session_scope", lambda: nullcontext(db_session))
    owner = UserRepository(db_session).find_or_create(AUTHOR, is_active=True, user_type=UserType.ANALYST)
    rec = _recommendation(db_session)
    rec.analyst_id = owner.id
    db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=CHANNEL, is_active=True))
    db_session.flush()
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier._bot_username = "FixtureBot"
    notifier.render_trade_card = AsyncMock(return_value="rendered HTML, not proof")
    notifier.bot = SimpleNamespace(send_message=AsyncMock(return_value=ack("Original & <text>", T)),
                                   edit_message_text=AsyncMock(return_value=ack("System refresh", T + 3, edited=True)))
    outbox = pub.PublicationOutboxService(RecommendationRepository(), notifier)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL], wake_worker=False)
    return db_session, rec, outbox, notifier, create


def observe(scene, text, timestamp, *, channel=CHANNEL, post=POST):
    db, _, outbox, _, _ = scene
    return audit.observe_edit(db, outbox, channel_id=channel, message_id=post, timestamp=timestamp, text=text)


def alerts(db):
    return db.query(PublicationDelivery).filter_by(operation=audit.ALERT).order_by(PublicationDelivery.telegram_channel_id).all()


async def deliver_create(scene):
    _, rec, outbox, _, create = scene
    assert (await outbox._deliver_one(create.id, outbox.repo._to_entity(rec)))["bucket"] == "success"
    assert audit._state(create)["system_text"] == "Original & <text>"


@pytest.mark.asyncio
async def test_material_edit_alert_and_redelivery_dedupe_one_per_author_and_admin(scene):
    await deliver_create(scene)
    db, _, _, notifier, _ = scene
    assert observe(scene, "  Original  & <text>\n", T + 1) == "UNCHANGED"
    assert observe(scene, "Edited <i>attacker</i>", T + 2) == "MATERIAL_EDIT"
    assert observe(scene, "Edited <i>attacker</i>", T + 2) == "UNCHANGED"
    assert observe(scene, "Edited   <i>attacker</i>", T + 3) == "UNCHANGED"
    assert observe(scene, "out of order", T + 1) == "STALE"
    rows = alerts(db)
    assert [row.telegram_channel_id for row in rows] == [AUTHOR, ADMIN]
    for row in rows:
        text = row.payload_json["text"]
        assert "قبل" in text and "بعد" in text
        assert "Original &amp; &lt;text&gt;" in text and "Edited &lt;i&gt;attacker&lt;/i&gt;" in text
        assert "UTC" in text and f"https://t.me/c/12345/{POST}" in text
    assert notifier.bot.send_message.await_count == 1  # only the initial channel publication, no inline send


@pytest.mark.asyncio
async def test_new_system_ack_refreshes_baseline_and_suppresses_racing_matching_edit(scene):
    await deliver_create(scene)
    db, rec, outbox, notifier, create = scene
    edit, = outbox.enqueue_operation(db, rec.id, [CHANNEL], "UPDATE", "system-refresh", wake_worker=False)

    async def edit_during_ack(**kwargs):
        assert observe(scene, "System refresh", T + 3) == "AWAITING_SYSTEM_ACK"
        return ack("System refresh", T + 3, edited=True)

    notifier.bot.edit_message_text.side_effect = edit_during_ack
    assert (await outbox._deliver_one(edit.id, outbox.repo._to_entity(rec)))["bucket"] == "success"
    assert not alerts(db)
    assert audit._state(create)["system_text"] == "System refresh"
    assert observe(scene, "System  refresh", T + 4) == "UNCHANGED"
    assert observe(scene, "Externally changed", T + 5) == "MATERIAL_EDIT"
    assert all("System refresh" in row.payload_json["text"] for row in alerts(db))


@pytest.mark.asyncio
async def test_unknown_post_and_no_baseline_have_distinct_honest_outcomes(scene, caplog):
    db, rec, _, _, create = scene
    create.status, create.telegram_message_id = "SENT", POST
    create.sent_at = datetime.fromtimestamp(T, timezone.utc)
    db.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=POST))
    with caplog.at_level("INFO", logger=audit.__name__):
        assert observe(scene, "unknown private text", T + 1, post=999) == "UNKNOWN_POST"
    assert "UNKNOWN_OR_AMBIGUOUS_POST" in caplog.text and "unknown private text" not in caplog.text
    assert not alerts(db)
    assert observe(scene, "new without old", T + 2) == "NO_BASELINE"
    assert observe(scene, "new without old", T + 2) == "UNCHANGED"
    assert observe(scene, "another unprovable change", T + 3) == "REDELIVERY"
    assert len(alerts(db)) == 2
    assert all("لا خط أساس" in row.payload_json["text"] and "new without old" not in row.payload_json["text"] for row in alerts(db))


@pytest.mark.asyncio
async def test_private_send_is_once_even_with_ambiguous_ack_and_explicit_retry(scene, monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(AUTHOR))
    await deliver_create(scene)
    db, rec, outbox, notifier, _ = scene
    assert observe(scene, "Edited", T + 2) == "MATERIAL_EDIT"
    row, = alerts(db)
    notifier.bot.send_message.reset_mock()
    notifier.bot.send_message.side_effect = TimedOut("fixture ambiguous acknowledgement")
    entity = outbox.repo._to_entity(rec)
    assert (await outbox._deliver_one(row.id, entity))["bucket"] == "failed"
    assert row.status == "FAILED" and row.last_error == pub.EDIT_SEND_UNCONFIRMED
    assert (await outbox._deliver_one(row.id, entity, allow_failed_retry=True))["bucket"] == "failed"  # unconfirmed: never re-sent
    assert notifier.bot.send_message.await_count == 1
    assert notifier.bot.send_message.await_args.kwargs["chat_id"] == AUTHOR


@pytest.mark.asyncio
async def test_registered_dispatch_only_consumes_edited_channel_posts(scene, monkeypatch):
    await deliver_create(scene)
    db, _, outbox, _, _ = scene
    app = Application.builder().token("123456:FIXTURE").build()
    app.bot_data["services"] = {"publication_outbox_service": outbox}
    async def post(_bot, endpoint, **kwargs):
        assert endpoint == "getMe"
        return {"id":1,"first_name":"Fixture","is_bot":True,"username":"fixture_bot"}
    monkeypatch.setattr(ExtBot, "_post", post)
    class Scope:
        def __call__(self): return db
        def remove(self): pass
    monkeypatch.setattr(uow, "SessionScoped", Scope())
    handlers.register_all_handlers(app)
    when = datetime.fromtimestamp(T + 2, timezone.utc)
    stale = Message(POST, when, Chat(CHANNEL, "channel"), text="New channel post not an edit")
    edited = Message(POST, when, Chat(CHANNEL, "channel"), text="Edited through registered dispatch", edit_date=when)
    async with app:
        await app.process_update(Update(1, channel_post=stale))
        assert not alerts(db)
        await app.process_update(Update(2, edited_channel_post=edited))
        assert len(alerts(db)) == 2


@pytest.mark.asyncio
async def test_no_channel_or_group_recipient_and_exactly_one_acknowledged_private_send(scene, monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "-100987654321")
    await deliver_create(scene)
    db, rec, outbox, notifier, _ = scene
    assert observe(scene, "Private recipients only", T + 1) == "MATERIAL_EDIT"
    row, = alerts(db)
    assert row.telegram_channel_id == AUTHOR
    notifier.bot.send_message.reset_mock()
    notifier.bot.send_message.return_value = SimpleNamespace(chat=SimpleNamespace(id=AUTHOR), message_id=88)
    entity = outbox.repo._to_entity(rec)
    assert (await outbox._deliver_one(row.id, entity))["bucket"] == "success"
    assert (await outbox._deliver_one(row.id, entity))["bucket"] == "skipped"
    assert row.status == "SENT" and notifier.bot.send_message.await_count == 1
    assert notifier.bot.send_message.await_args.kwargs["chat_id"] == AUTHOR


def test_interrupted_alert_processing_is_sealed_without_resend(scene):
    db, rec, outbox, notifier, _ = scene
    row, = outbox.enqueue_operation(db, rec.id, [AUTHOR], audit.ALERT, "recovery:fixture", {"text":"fixture"}, wake_worker=False)
    row.status, row.attempts = "PROCESSING", 1
    row.updated_at = datetime.fromtimestamp(T - 10_000_000, timezone.utc)
    outbox.processing_lease_seconds = 0
    assert outbox.recover_stale_processing() == 1
    assert row.status == "FAILED" and row.last_error == pub.EDIT_SEND_UNCONFIRMED
    notifier.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('competing_post', [POST, POST + 1])
async def test_competing_sent_create_is_diagnostic_only(scene, competing_post, caplog):
    await deliver_create(scene)
    db, rec, outbox, notifier, original = scene
    extra, = outbox.enqueue_operation(db, rec.id, [CHANNEL], 'CREATE', 'fixture-conflict', wake_worker=False)
    extra.status, extra.telegram_message_id = 'SENT', competing_post
    extra.sent_at = datetime.fromtimestamp(T, timezone.utc)
    db.flush()
    before = audit._state(original)
    with caplog.at_level('INFO', logger=audit.__name__):
        assert observe(scene, 'private conflict text', T + 9) == 'AMBIGUOUS_SENT_CREATE'
    assert 'AMBIGUOUS_SENT_CREATE' in caplog.text and 'private conflict text' not in caplog.text
    assert audit._state(original) == before
    assert not alerts(db)
    assert notifier.bot.send_message.await_count == 1  # initial synthetic CREATE only


@pytest.mark.asyncio
async def test_a_conflicting_sent_create_is_not_a_legacy_missing_baseline(scene):
    await deliver_create(scene)
    db, _, _, _, original = scene
    original.telegram_message_id = POST + 1  # Saved message and SENT CREATE disagree.
    db.flush()
    assert observe(scene, 'not attributable to that receipt', T + 9) == 'AMBIGUOUS_SENT_CREATE'
    assert not alerts(db)


@pytest.mark.asyncio
async def test_a_legacy_saved_post_with_no_sent_create_still_gets_a_no_baseline_notice(scene):
    db, rec, _, notifier, _ = scene
    db.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=POST))
    db.flush()
    assert observe(scene, 'known legacy post changed', T + 9) == 'NO_BASELINE'
    assert len(alerts(db)) == 2
    assert all('لا خط أساس' in row.payload_json['text'] for row in alerts(db))
    notifier.bot.send_message.assert_not_awaited()
