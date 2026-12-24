"""Reviewer HOLD fixes for outputs-C (c2986cb9): publication recovery,
Retry-After on every path, replacement-card A+B binding, durable private
notice atomicity, trailing reference per audience, and the live-event
insertion race. Each test names the branch it proves."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.domain.ports import TelegramRetryAfter, TelegramSendRejected, TelegramSendUnconfirmed
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, Recommendation, RecommendationEvent,
    RecommendationStatusEnum, User, UserTrade, UserTradeEvent, UserTradeStatusEnum)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation

CHANNEL = -100777
CHANNEL2 = -100888
ANALYST_CHAT = 555001
ADMIN_CHAT = 555002


@contextmanager
def _scope(session):
    yield session


@pytest.fixture
def scene(db_session, monkeypatch):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(ADMIN_CHAT))
    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    analyst = User(telegram_user_id=ANALYST_CHAT, is_active=True)
    db_session.add(analyst)
    db_session.flush()
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.asset, rec.side = "BTCUSDT", "LONG"
    rec.entry, rec.stop_loss = Decimal("100000"), Decimal("95000")
    rec.targets = [{"price": "110000", "close_percent": 50.0},
                   {"price": "120000", "close_percent": 50.0}]
    db_session.flush()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 501))
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.delete_channel_message = AsyncMock(return_value=True)
    counter = {"reply": 600, "private": 700}

    async def reply(chat_id, message_id, text, require_reply=False):
        counter["reply"] += 1
        return counter["reply"]

    async def private(chat_id, text):
        counter["private"] += 1
        return (chat_id, counter["private"])

    notifier.post_notification_reply = AsyncMock(side_effect=reply)
    notifier.send_private_text = AsyncMock(side_effect=private)
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    db_session.commit()
    return SimpleNamespace(db=db_session, rec=rec, analyst=analyst, repo=repo,
                           notifier=notifier, outbox=outbox, create=create)


def _entity(scene):
    return scene.repo._to_entity(scene.rec)


async def _publish(scene):
    assert (await scene.outbox._deliver_one(scene.create.id, _entity(scene)))["bucket"] == "success"


# Outputs-D adds one durable publish receipt per confirmed CREATE
# (notice_kind='publish_receipt') in this same box. It is a separate
# private notice from the lifecycle/edit notices these C proofs count
# exactly, so the shared counters below exclude it by name; the
# receipt itself is proven in the D package tests.
def _is_publish_receipt_text(text):
    return str(text).startswith("✅ نُشرت توصية")


def _private_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list
            if not _is_publish_receipt_text(call.args[1])]


def _analyst_notice_rows(scene):
    return [row for row in scene.db.query(PublicationDelivery).filter_by(
        recommendation_id=scene.rec.id, telegram_channel_id=ANALYST_CHAT,
        operation="FOLLOWER_NOTICE").order_by(PublicationDelivery.id).all()
        if (row.payload_json or {}).get("notice_kind") != "publish_receipt"]


def _publish_receipt_texts(scene):
    return [call.args[1] for call in scene.notifier.send_private_text.await_args_list
            if _is_publish_receipt_text(call.args[1])]


def _rows(scene, operation=None):
    # Excludes the D publish receipt (notice_kind='publish_receipt'):
    # a separate private notice from the C lifecycle/edit rows these
    # proofs count exactly; the receipt is proven in the D tests.
    query = scene.db.query(PublicationDelivery).filter_by(recommendation_id=scene.rec.id)
    if operation:
        query = query.filter_by(operation=operation)
    return [row for row in query.order_by(PublicationDelivery.id).all()
            if (row.payload_json or {}).get("notice_kind") != "publish_receipt"]


def _stale(row, **kw):
    row.status, row.attempts = "PROCESSING", 1
    row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=601)
    for key, value in kw.items():
        setattr(row, key, value)


# --- 1) publication recovery: accepted / unconfirmed, CREATE and REPLACE

@pytest.mark.asyncio
async def test_recovery_unaccepted_create_and_replace_sealed_no_second_card(scene):
    await _publish(scene)
    replacement, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLACE", "replace:manual",
        payload={"replace_message_id": 501})
    # A second CREATE row (direct re-publish shape) and the REPLACE both
    # die after Telegram may have accepted, with no acceptance marker.
    create2, = scene.outbox.enqueue_create_deliveries(scene.db, scene.rec.id, [CHANNEL2])
    scene.db.commit()
    _stale(replacement)
    _stale(create2)
    scene.db.commit()
    scene.notifier.post_to_channel.reset_mock()
    scene.outbox.recover_stale_processing()
    assert replacement.status == "FAILED"
    assert replacement.last_error == pub.REPLACE_SEND_UNCONFIRMED
    assert create2.status == "FAILED"
    assert create2.last_error == pub.CREATE_SEND_UNCONFIRMED
    alarms = _rows(scene, "DELIVERY_ALERT")
    assert alarms and all("إسقاط غير مثبت" in a.payload_json["text"] for a in alarms)
    # Neither the scanner nor the direct publish path re-sends.
    await scene.outbox.process_due_once()
    report = await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL2])
    assert scene.notifier.post_to_channel.await_count == 0
    assert report["failed"] or report["skipped"]


@pytest.mark.asyncio
async def test_direct_publish_unconfirmed_create_never_republished(scene):
    scene.notifier.post_to_channel = AsyncMock(
        side_effect=TelegramSendUnconfirmed("NetworkError"))
    report = await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL])
    assert scene.create.status == "FAILED"
    assert scene.create.last_error == pub.CREATE_SEND_UNCONFIRMED
    assert report["failed"]
    report = await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL])
    assert scene.notifier.post_to_channel.await_count == 1  # no second card
    assert report["failed"]


@pytest.mark.asyncio
async def test_recovery_accepted_create_rerecords_binding_no_resend(scene):
    scene.db.commit()
    _stale(scene.create, payload_json={
        **(scene.create.payload_json or {}),
        "telegram_accepted": {"message_id": 501, "reply_message_id": None,
                              "at": datetime.now(timezone.utc).isoformat()}})
    scene.db.commit()
    scene.outbox.recover_stale_processing()
    assert scene.create.status == "SENT" and scene.create.telegram_message_id == 501
    published = scene.db.query(PublishedMessage).filter_by(recommendation_id=scene.rec.id).one()
    assert published.telegram_message_id == 501
    await scene.outbox.process_due_once()
    scene.notifier.post_to_channel.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_ok,outcome", [(True, "deleted"), (False, "containment_declared")])
async def test_recovery_accepted_replace_completes_containment_once(scene, delete_ok, outcome):
    await _publish(scene)
    replacement, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLACE", "replace:manual",
        payload={"replace_message_id": 501, "announce_repost": True})
    scene.db.commit()
    # Telegram accepted the replacement; the process died before SENT and
    # before neutralizing the original.
    _stale(replacement, payload_json={
        **replacement.payload_json,
        "telegram_accepted": {"message_id": 900, "reply_message_id": None,
                              "at": datetime.now(timezone.utc).isoformat()}})
    scene.db.commit()
    scene.notifier.delete_channel_message = AsyncMock(return_value=delete_ok)
    scene.notifier.post_to_channel.reset_mock()
    await scene.outbox.process_due_once()  # recovery + maintenance
    assert replacement.status == "SENT" and replacement.telegram_message_id == 900
    published = scene.db.query(PublishedMessage).filter_by(recommendation_id=scene.rec.id).one()
    assert published.telegram_message_id == 900  # new card keeps the binding
    assert replacement.payload_json["original_neutralization"] == outcome
    scene.notifier.delete_channel_message.assert_awaited_once_with(CHANNEL, 501)
    scene.notifier.post_to_channel.assert_not_awaited()
    alarms = [a for a in _rows(scene, "DELIVERY_ALERT")
              if "احتواء معلن" in a.payload_json["text"]]
    assert bool(alarms) is (outcome == "containment_declared")
    # Exactly once: a later sweep neither deletes nor alarms again.
    await scene.outbox.process_due_once()
    assert scene.notifier.delete_channel_message.await_count == 1
    assert len([a for a in _rows(scene, "DELIVERY_ALERT")
                if "احتواء معلن" in a.payload_json["text"]]) == len(alarms)


# --- 2) Retry-After: zero contacts before due, never consumes the limit

@pytest.mark.asyncio
async def test_retry_after_direct_publish_and_scanner_zero_contacts_before_due(scene):
    scene.notifier.post_to_channel = AsyncMock(
        side_effect=[TelegramRetryAfter(3600), (CHANNEL, 501)])
    await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL])
    assert scene.create.status == "RETRY"
    assert scene.create.last_error == "TELEGRAM_RETRY_AFTER"
    # Direct publish path and scanner alike: zero contacts before due.
    await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL])
    await scene.outbox.process_due_once()
    assert scene.notifier.post_to_channel.await_count == 1
    scene.create.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    await scene.outbox.publish_for_recommendation(scene.db, _entity(scene), [CHANNEL])
    assert scene.create.status == "SENT"
    assert scene.notifier.post_to_channel.await_count == 2


@pytest.mark.asyncio
async def test_retry_after_never_consumes_confirmed_rejection_limit(scene):
    await _publish(scene)
    row, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    limit = pub.ATTEMPT_LIMITS["REPLY"]
    effects = ([TelegramRetryAfter(60)] * (limit + 3)
               + [TelegramSendRejected("BadRequest")] * limit)
    scene.notifier.post_notification_reply = AsyncMock(side_effect=effects)
    for index in range(len(effects)):
        row.next_attempt_at = datetime.now(timezone.utc)
        scene.db.commit()
        result = await scene.outbox._deliver_one(row.id, _entity(scene))
        if index < len(effects) - 1:
            assert result["bucket"] == "retry", index
            assert row.payload_json["confirmed_failures"] == max(0, index - (limit + 2))
    assert row.status == "FAILED"  # only the confirmed rejections exhausted it
    assert row.payload_json["confirmed_failures"] == limit


# --- 3) replacement card keeps A+B binding, per channel, membership intact

def _member_bot(status):
    return SimpleNamespace(get_chat_member=AsyncMock(
        return_value=SimpleNamespace(user=SimpleNamespace(id=777001), status=status)))


@pytest.mark.asyncio
async def test_plan_replacement_binding_per_channel(scene):
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.application.services.plan_source_access import (
        authorize_plan_source, resolve_plan_source)
    rec = scene.rec
    rec.market, rec.side = "Spot", "LONG"
    rec.native_order_kind, rec.native_acceptance_revision = "PLAN", "telegram-plan:review-fixture"
    rec.entry_plan_terms = EntryPlan.from_terms([{"price": 100000}]).as_terms()
    scene.db.flush()
    creates = scene.outbox.enqueue_create_deliveries(scene.db, rec.id, [CHANNEL, CHANNEL2])
    scene.db.commit()
    by_channel = {d.telegram_channel_id: d for d in creates}
    scene.notifier.post_to_channel = AsyncMock(
        side_effect=lambda ch, *a, **k: (ch, 501 if ch == CHANNEL else 601))
    for delivery in creates:
        assert (await scene.outbox._deliver_one(delivery.id, _entity(scene)))["bucket"] == "success"
    replacement, = scene.outbox.enqueue_operation(
        scene.db, rec.id, [CHANNEL], "REPLACE", "replace:manual",
        payload={"replace_message_id": 501})
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 900))
    assert (await scene.outbox._deliver_one(replacement.id, _entity(scene)))["bucket"] == "success"
    # The replacement card's own link is the replacement delivery.
    assert scene.notifier.post_to_channel.await_args.kwargs["plan_delivery_id"] == replacement.id
    # Old CREATE link and old message scope resolve to the standing card.
    for source in (resolve_plan_source(scene.db, by_channel[CHANNEL].id),
                   resolve_plan_source(scene.db, replacement.id),
                   resolve_plan_source(scene.db, message_scope=(rec.id, CHANNEL, 501)),
                   resolve_plan_source(scene.db, message_scope=(rec.id, CHANNEL, 900))):
        assert source is not None
        assert (source.delivery_id, source.channel_id, source.message_id) == (replacement.id, CHANNEL, 900)
    # The other channel is untouched.
    other = resolve_plan_source(scene.db, by_channel[CHANNEL2].id)
    assert (other.delivery_id, other.channel_id, other.message_id) == (by_channel[CHANNEL2].id, CHANNEL2, 601)
    # Membership is still exact-channel: member passes, left is refused.
    grant = await authorize_plan_source(scene.db, _member_bot("member"),
                                        actor_telegram_id=777001, delivery_id=by_channel[CHANNEL].id)
    assert grant is not None and grant.source.channel_id == CHANNEL
    assert await authorize_plan_source(scene.db, _member_bot("left"),
                                       actor_telegram_id=777001,
                                       delivery_id=by_channel[CHANNEL].id) is None
    # Update after replacement works and carries the standing card id.
    update, = scene.outbox.enqueue_operation(scene.db, rec.id, [CHANNEL], "UPDATE", "event:after")
    scene.db.commit()
    assert (await scene.outbox._deliver_one(update.id, _entity(scene)))["bucket"] == "success"
    assert scene.notifier.edit_recommendation_card_by_ids.await_args.kwargs["plan_delivery_id"] == replacement.id


@pytest.mark.asyncio
async def test_scalar_replacement_binding_per_channel(scene):
    from capitalguard.application.services.scalar_source_access import (
        authorize_scalar_source, resolve_scalar_source)
    creates = scene.outbox.enqueue_create_deliveries(scene.db, scene.rec.id, [CHANNEL, CHANNEL2])
    scene.db.commit()
    by_channel = {d.telegram_channel_id: d for d in creates}
    scene.notifier.post_to_channel = AsyncMock(
        side_effect=lambda ch, *a, **k: (ch, 501 if ch == CHANNEL else 601))
    for delivery in creates:
        assert (await scene.outbox._deliver_one(delivery.id, _entity(scene)))["bucket"] == "success"
    replacement, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLACE", "replace:manual",
        payload={"replace_message_id": 501})
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 900))
    assert (await scene.outbox._deliver_one(replacement.id, _entity(scene)))["bucket"] == "success"
    keyboard = scene.notifier.post_to_channel.await_args.args[2]
    urls = [button.url for row in keyboard.inline_keyboard for button in row]
    assert any(f"track_post_{replacement.id}" in url for url in urls), urls
    assert any(f"analysis_post_{replacement.id}" in url for url in urls), urls
    for source in (resolve_scalar_source(scene.db, delivery_id=by_channel[CHANNEL].id),
                   resolve_scalar_source(scene.db, delivery_id=replacement.id),
                   resolve_scalar_source(scene.db, rec_id=scene.rec.id,
                                         channel_id=CHANNEL, message_id=900),
                   resolve_scalar_source(scene.db, rec_id=scene.rec.id,
                                         channel_id=CHANNEL, message_id=501)):
        assert source is not None
        assert (source.delivery_id, source.channel_id, source.message_id) == (replacement.id, CHANNEL, 900)
    other = resolve_scalar_source(scene.db, delivery_id=by_channel[CHANNEL2].id)
    assert (other.delivery_id, other.channel_id, other.message_id) == (by_channel[CHANNEL2].id, CHANNEL2, 601)
    grant = await authorize_scalar_source(scene.db, _member_bot("member"),
                                          actor_telegram_id=777001,
                                          delivery_id=by_channel[CHANNEL].id)
    assert grant is not None and grant.source.channel_id == CHANNEL
    assert await authorize_scalar_source(scene.db, _member_bot("left"),
                                         actor_telegram_id=777001,
                                         delivery_id=by_channel[CHANNEL].id) is None
    update, = scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:after")
    scene.db.commit()
    assert (await scene.outbox._deliver_one(update.id, _entity(scene)))["bucket"] == "success"
    assert scene.notifier.edit_recommendation_card_by_ids.await_args.kwargs["scalar_delivery_id"] == replacement.id


# --- 4) private notice commits with its event, delivered once by a new worker

def _personal_trade(scene, status=UserTradeStatusEnum.PENDING_ACTIVATION):
    trade = UserTrade(user_id=scene.analyst.id, asset="BTCUSDT", side="LONG",
                      entry=Decimal("100000"), stop_loss=Decimal("95000"),
                      targets=[{"price": "110000", "close_percent": 100.0}],
                      status=status, tracking_kind="PERSONAL",
                      open_size_percent=Decimal("100"))
    scene.db.add(trade)
    scene.db.commit()
    return trade


@pytest.mark.asyncio
async def test_private_notice_commits_with_event_new_worker_delivers_once(scene):
    trade = _personal_trade(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    life.alert_service = None
    await life.activate_pending_user_trade_async(
        str(ANALYST_CHAT), trade.id, Decimal("100000"), scene.db)
    # Event and notice row are both durable before any worker runs: a
    # crash here loses neither.
    assert scene.db.query(UserTradeEvent).filter_by(
        user_trade_id=trade.id, event_type="ACTIVATED").count() == 1
    notices = scene.db.query(PublicationDelivery).filter_by(
        user_trade_id=trade.id, operation="FOLLOWER_NOTICE").all()
    assert len(notices) == 1 and notices[0].status == "PENDING"
    scene.notifier.send_private_text.assert_not_awaited()
    fresh = PublicationOutboxService(scene.repo, scene.notifier)  # new worker
    await fresh.process_due_once()
    assert notices[0].status == "SENT"
    assert len(_private_texts(scene)) == 1
    await fresh.process_due_once()
    assert len(_private_texts(scene)) == 1  # exactly once


@pytest.mark.asyncio
async def test_private_notice_rollback_and_commit_failure_leave_no_orphan(scene, monkeypatch):
    trade = _personal_trade(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    life.alert_service = None
    # Rollback of the event transaction leaves no orphan notice row.
    scene.db.add(UserTradeEvent(user_trade_id=trade.id, event_type="ACTIVATED",
                                event_data={"mode": "AUTO"}))
    life._stage_trade_notice(scene.db, trade, "▶️ تفعّلت الصفقة", "الأصل: BTCUSDT", mode="AUTO")
    life._stage_durable_notices(scene.db)
    assert scene.db.query(PublicationDelivery).filter_by(user_trade_id=trade.id).count() == 1
    scene.db.rollback()
    assert scene.db.query(PublicationDelivery).filter_by(user_trade_id=trade.id).count() == 0
    assert scene.db.query(UserTradeEvent).filter_by(user_trade_id=trade.id).count() == 0
    # Commit failure: neither the event nor the notice survives.
    real_commit = scene.db.commit
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise RuntimeError("commit failed")

    monkeypatch.setattr(scene.db, "commit", boom)
    with pytest.raises(RuntimeError):
        await life.activate_pending_user_trade_async(
            str(ANALYST_CHAT), trade.id, Decimal("100000"), scene.db)
    monkeypatch.setattr(scene.db, "commit", real_commit)
    scene.db.rollback()
    assert scene.db.query(PublicationDelivery).filter_by(user_trade_id=trade.id).count() == 0
    assert scene.db.query(UserTradeEvent).filter_by(user_trade_id=trade.id).count() == 0
    scene.notifier.send_private_text.assert_not_awaited()


# --- 5) trailing reference per audience, accumulated, past 200 moves

def _trailing_scene(scene, stop="90000"):
    rec = scene.rec
    rec.status = RecommendationStatusEnum.ACTIVE
    rec.profit_stop_mode, rec.profit_stop_active = "TRAILING", True
    rec.profit_stop_trailing_value, rec.profit_stop_trailing_unit = Decimal("2"), "percentage"
    rec.stop_loss = Decimal(stop)
    scene.db.commit()
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    life.alert_service = None
    return life


@pytest.mark.asyncio
async def test_trailing_follower_small_moves_accumulate_from_baseline(scene):
    await _publish(scene)
    life = _trailing_scene(scene)
    follower = UserTrade(user_id=scene.analyst.id, source_recommendation_id=scene.rec.id,
                         source_type="TRACKED_RECOMMENDATION", asset="BTCUSDT", side="LONG",
                         entry=Decimal("100000"), stop_loss=Decimal("90000"),
                         targets=[{"price": "110000", "close_percent": 100.0}],
                         status=UserTradeStatusEnum.ACTIVATED, open_size_percent=Decimal("100"))
    scene.db.add(follower)
    scene.db.commit()
    stop = Decimal("90000")
    for _ in range(17):  # +1,700 < 1.0x (1,800): follower silent
        stop += Decimal("100")
        await life.update_sl_for_user_async(scene.rec.id, None, stop, scene.db, engine_mode="TRAILING")
    follower_notices = [r for r in _rows(scene, "FOLLOWER_NOTICE")
                        if r.user_trade_id == follower.id]
    assert follower_notices == []
    stop += Decimal("100")  # accumulated advance reaches 1.0x from baseline
    await life.update_sl_for_user_async(scene.rec.id, None, stop, scene.db, engine_mode="TRAILING")
    follower_notices = [r for r in _rows(scene, "FOLLOWER_NOTICE")
                        if r.user_trade_id == follower.id]
    assert len(follower_notices) == 1
    assert "تقدّم الوقف المتحرك" in follower_notices[0].payload_json["text"]


@pytest.mark.asyncio
async def test_trailing_breakeven_once_per_audience(scene):
    await _publish(scene)
    life = _trailing_scene(scene, stop="99000")
    follower = UserTrade(user_id=scene.analyst.id, source_recommendation_id=scene.rec.id,
                         source_type="TRACKED_RECOMMENDATION", asset="BTCUSDT", side="LONG",
                         entry=Decimal("100000"), stop_loss=Decimal("99000"),
                         targets=[{"price": "110000", "close_percent": 100.0}],
                         status=UserTradeStatusEnum.ACTIVATED, open_size_percent=Decimal("100"))
    scene.db.add(follower)
    scene.db.commit()
    stop = Decimal("99000")
    for _ in range(15):  # crosses entry at move 10, then keeps advancing
        stop += Decimal("100")
        await life.update_sl_for_user_async(scene.rec.id, None, stop, scene.db, engine_mode="TRAILING")
    replies = _rows(scene, "REPLY")
    assert len(replies) == 1 and "التعادل" in replies[0].payload_json["text"]
    follower_notices = [r for r in _rows(scene, "FOLLOWER_NOTICE")
                        if r.user_trade_id == follower.id]
    assert len(follower_notices) == 1
    assert "التعادل" in follower_notices[0].payload_json["text"]
    analyst = [r for r in _rows(scene, "FOLLOWER_NOTICE")
               if r.telegram_channel_id == ANALYST_CHAT and r.user_trade_id is None]
    assert len(analyst) == 1


@pytest.mark.asyncio
async def test_trailing_public_reference_survives_over_200_moves(scene):
    await _publish(scene)
    life = _trailing_scene(scene, stop="91700")
    scene.db.add(RecommendationEvent(
        recommendation_id=scene.rec.id, event_type="PROTECTION_UPDATED",
        event_data={"mode": "TRAILING", "trailing_notice": {
            "notified_stop": "90000", "breakeven_notified": False, "kind": "activation"}}))
    for index in range(250):  # small moves bury the reference past 200 rows
        scene.db.add(RecommendationEvent(
            recommendation_id=scene.rec.id, event_type="SL_UPDATED",
            event_data={"new": str(Decimal("90000") + Decimal(index + 1) * Decimal("6.8")),
                        "mode": "TRAILING"}))
    scene.db.commit()
    # Advance from last notified 90,000 reaches exactly 1.0x (1,800).
    await life.update_sl_for_user_async(scene.rec.id, None, Decimal("91800"),
                                        scene.db, engine_mode="TRAILING")
    replies = _rows(scene, "REPLY")
    assert len(replies) == 1 and "تقدّم الوقف المتحرك" in replies[0].payload_json["text"]
    analyst = [r for r in _rows(scene, "FOLLOWER_NOTICE")
               if r.telegram_channel_id == ANALYST_CHAT
               and (r.payload_json or {}).get("notice_kind") != "publish_receipt"]
    assert len(analyst) == 1  # analyst shares the same reference


# --- +) live-event insertion race: B inserted while A is in flight

async def _race_scene(scene):
    await _publish(scene)
    first, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(first.id, _entity(scene))
    first_reply_id = first.payload_json["telegram_reply_message_id"]
    in_flight, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:2",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    # A is claimed and being sent; its message id is not recorded yet.
    in_flight.status, in_flight.attempts = "PROCESSING", 1
    scene.db.commit()
    newer, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:3",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 2 عند 120,000"})
    scene.db.commit()
    return first_reply_id, in_flight, newer


@pytest.mark.asyncio
async def test_live_event_inserted_during_send_deletes_in_flight_predecessor(scene):
    first_reply_id, in_flight, newer = await _race_scene(scene)
    # B counts A (in flight) as its predecessor, not the older post P.
    assert newer.payload_json["previous_live_delivery_id"] == in_flight.id
    assert "previous_live_message_id" not in newer.payload_json
    # B does not overtake A while A is in flight: zero contacts.
    replies_before = scene.notifier.post_notification_reply.await_count
    result = await scene.outbox._deliver_one(newer.id, _entity(scene))
    assert result["bucket"] == "skipped"
    assert scene.notifier.post_notification_reply.await_count == replies_before
    # A lands; then B publishes and deletes A, leaving one live event.
    in_flight.status = "SENT"
    in_flight.sent_at = datetime.now(timezone.utc)
    in_flight.payload_json = {**in_flight.payload_json, "telegram_reply_message_id": 777}
    scene.db.commit()
    assert (await scene.outbox._deliver_one(newer.id, _entity(scene)))["bucket"] == "success"
    scene.notifier.delete_channel_message.assert_awaited_once_with(CHANNEL, 777)
    assert newer.payload_json["previous_live_outcome"] == "deleted"
    assert _rows(scene, "DELIVERY_ALERT") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("age_hours,delete_ok,outcome", [
    (49, True, "kept_over_48h"), (1, False, "kept_delete_refused")])
async def test_live_event_race_48h_bound_and_no_alarm_when_delete_impossible(
        scene, age_hours, delete_ok, outcome):
    first_reply_id, in_flight, newer = await _race_scene(scene)
    in_flight.status = "SENT"
    in_flight.sent_at = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    in_flight.payload_json = {**in_flight.payload_json, "telegram_reply_message_id": 777}
    scene.db.commit()
    scene.notifier.delete_channel_message = AsyncMock(return_value=delete_ok)
    assert (await scene.outbox._deliver_one(newer.id, _entity(scene)))["bucket"] == "success"
    assert newer.payload_json["previous_live_outcome"] == outcome
    if age_hours >= 48:
        scene.notifier.delete_channel_message.assert_not_awaited()
    assert _rows(scene, "DELIVERY_ALERT") == []  # kept naturally, no alarm
