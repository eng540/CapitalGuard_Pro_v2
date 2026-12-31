"""Outputs package C acceptance (vision 2026-12-23 §7 + §9-C).

One live event per recommendation/channel, durable projection with literal
Retry-After, priorities, supersede/grouping, trailing threshold 1.0x,
durable private notices with readable receipts, analyst cycle, WATCH,
tamper repair, exhaustion alarm, and the 1122 zero-share face.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import publication_outbox_service as pub
from capitalguard.application.services.lifecycle_service import (
    LifecycleService, trailing_notice_decision)
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.domain.ports import TelegramRetryAfter, TelegramSendRejected
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum, PublicationDelivery, PublishedMessage, Recommendation,
    RecommendationStatusEnum, User, UserTrade, UserTradeStatusEnum)
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation

CHANNEL = -100777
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
    notifier.send_private_edit_alert_once = AsyncMock(side_effect=private)
    repo = RecommendationRepository()
    outbox = PublicationOutboxService(repo, notifier)
    create, = outbox.enqueue_create_deliveries(db_session, rec.id, [CHANNEL])
    db_session.commit()
    return SimpleNamespace(db=db_session, rec=rec, analyst=analyst, repo=repo,
                           notifier=notifier, outbox=outbox, create=create)


def _entity(scene):
    return scene.repo._to_entity(scene.rec)


async def _publish_card(scene):
    result = await scene.outbox._deliver_one(scene.create.id, _entity(scene))
    assert result["bucket"] == "success"
    return result


def _rows(scene, operation=None):
    # Excludes the D publish receipt (notice_kind='publish_receipt'):
    # a separate private notice from the C lifecycle/edit rows these
    # proofs count exactly; the receipt is proven in the D tests.
    query = scene.db.query(PublicationDelivery).filter_by(recommendation_id=scene.rec.id)
    if operation:
        query = query.filter_by(operation=operation)
    return [row for row in query.order_by(PublicationDelivery.id).all()
            if (row.payload_json or {}).get("notice_kind") != "publish_receipt"]


@pytest.mark.asyncio
async def test_live_event_replaces_previous_and_card_identity_stable(scene):
    await _publish_card(scene)
    first, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    assert (await scene.outbox._deliver_one(first.id, _entity(scene)))["bucket"] == "success"
    first_reply_id = first.payload_json["telegram_reply_message_id"]
    second, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:2",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    assert second.payload_json["previous_live_message_id"] == first_reply_id
    assert (await scene.outbox._deliver_one(second.id, _entity(scene)))["bucket"] == "success"
    scene.notifier.delete_channel_message.assert_awaited_once_with(CHANNEL, first_reply_id)
    assert second.payload_json["previous_live_outcome"] == "deleted"
    # Card identity never moved.
    published = scene.db.query(PublishedMessage).filter_by(recommendation_id=scene.rec.id).one()
    assert published.telegram_message_id == 501


@pytest.mark.asyncio
async def test_previous_over_48h_or_delete_refused_stays_naturally_no_alarm(scene):
    await _publish_card(scene)
    first, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(first.id, _entity(scene))
    first.sent_at = datetime.now(timezone.utc) - timedelta(hours=49)
    scene.db.commit()
    second, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:2",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    assert (await scene.outbox._deliver_one(second.id, _entity(scene)))["bucket"] == "success"
    scene.notifier.delete_channel_message.assert_not_awaited()
    assert second.payload_json["previous_live_outcome"] == "kept_over_48h"
    assert _rows(scene, "DELIVERY_ALERT") == []
    # Delete refused inside the window: stays, no alarm, no blocking.
    scene.notifier.delete_channel_message = AsyncMock(return_value=False)
    third, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:3",
        payload={"text": "🏆 #BTCUSDT LONG — أُغلقت عند الهدف الأخير · النتيجة +15.00%"})
    scene.db.commit()
    assert (await scene.outbox._deliver_one(third.id, _entity(scene)))["bucket"] == "success"
    assert third.payload_json["previous_live_outcome"] == "kept_delete_refused"
    assert _rows(scene, "DELIVERY_ALERT") == []


@pytest.mark.asyncio
async def test_second_recommendation_event_untouched(scene):
    await _publish_card(scene)
    other = _recommendation(scene.db)
    other.analyst_id = scene.analyst.id
    scene.db.flush()
    other_create, = scene.outbox.enqueue_create_deliveries(scene.db, other.id, [CHANNEL])
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 502))
    await scene.outbox._deliver_one(other_create.id, scene.repo._to_entity(other))
    other_reply, = scene.outbox.enqueue_operation(
        scene.db, other.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #ETHUSDT SHORT — تفعّلت التوصية عند 2,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(other_reply.id, scene.repo._to_entity(other))
    other_reply_id = other_reply.payload_json["telegram_reply_message_id"]
    for key in ("event:1", "event:2"):
        row, = scene.outbox.enqueue_operation(
            scene.db, scene.rec.id, [CHANNEL], "REPLY", key,
            payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
        scene.db.commit()
        await scene.outbox._deliver_one(row.id, _entity(scene))
    deleted = [call.args[1] for call in scene.notifier.delete_channel_message.await_args_list]
    assert other_reply_id not in deleted


@pytest.mark.asyncio
async def test_compound_final_target_one_channel_and_private_notice(scene):
    await _publish_card(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    for text, operation in (
            ("✅ #BTCUSDT LONG — تحقّق الهدف 2 عند 120,000", "REPLY"),
            ("✋ #BTCUSDT LONG — أُغلق 50% يدوياً", "REPLY"),
            ("🏆 #BTCUSDT LONG — أُغلقت عند الهدف الأخير · النتيجة +15.00%", "CLOSE")):
        await life.notify_reply(scene.rec.id, text, scene.db, operation=operation)
    channel_rows = [r for r in _rows(scene) if r.operation in ("REPLY", "CLOSE")]
    assert [r.status for r in channel_rows] == ["FAILED", "FAILED", "PENDING"]
    assert all(r.last_error == pub.SUPERSEDED for r in channel_rows[:2])
    analyst_rows = [r for r in _rows(scene, "FOLLOWER_NOTICE")
                    if r.telegram_channel_id == ANALYST_CHAT]
    assert [r.status for r in analyst_rows] == ["FAILED", "FAILED", "PENDING"]
    await scene.outbox.process_due_once()
    assert scene.notifier.post_notification_reply.await_count == 1
    sent_private = [r for r in analyst_rows if r.status == "SENT"]
    assert len(sent_private) == 1
    assert "الهدف الأخير" in sent_private[0].payload_json["text"]


@pytest.mark.asyncio
async def test_retry_after_literal_and_confirmed_rejection_retries(scene):
    await _publish_card(scene)
    row, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    scene.notifier.post_notification_reply = AsyncMock(
        side_effect=[TelegramRetryAfter(37), TelegramSendRejected("BadRequest"), 601])
    before = datetime.now(timezone.utc)
    first = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert first["bucket"] == "retry" and row.status == "RETRY"
    delay = (row.next_attempt_at.replace(tzinfo=timezone.utc) - before).total_seconds()
    assert 36 <= delay <= 38  # literal, not backoff
    # No path contacts Telegram before the Retry-After due time.
    early = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert early["bucket"] == "skipped"
    assert scene.notifier.post_notification_reply.await_count == 1
    row.next_attempt_at = datetime.now(timezone.utc)  # due time reached
    scene.db.commit()
    second = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert second["bucket"] == "retry"  # confirmed not sent: safe to retry
    row.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    third = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert third["bucket"] == "success" and row.status == "SENT"


@pytest.mark.asyncio
async def test_unconfirmed_send_sealed_no_blind_republish_with_alarm(scene):
    await _publish_card(scene)
    row, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    scene.notifier.post_notification_reply = AsyncMock(return_value=False)
    result = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert result["bucket"] == "failed"
    assert row.status == "FAILED" and row.last_error == pub.LIVE_SEND_UNCONFIRMED
    alarms = _rows(scene, "DELIVERY_ALERT")
    assert {a.telegram_channel_id for a in alarms} == {ANALYST_CHAT, ADMIN_CHAT}
    assert all("إسقاط غير مثبت" in a.payload_json["text"] for a in alarms)
    # No blind republish on a later sweep.
    await scene.outbox.process_due_once()
    assert scene.notifier.post_notification_reply.await_count == 1


@pytest.mark.asyncio
async def test_exhaustion_alarms_recipient_and_owner(scene):
    row = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT, text="تنبيه مالي",
        event_key="exhaust:1", recommendation_id=scene.rec.id)
    scene.db.commit()
    scene.notifier.send_private_text = AsyncMock(side_effect=TelegramSendRejected("Forbidden"))
    for _ in range(pub.ATTEMPT_LIMITS["FOLLOWER_NOTICE"]):
        row.next_attempt_at = datetime.now(timezone.utc)  # spacing elapsed
        scene.db.commit()
        result = await scene.outbox._deliver_one(row.id, _entity(scene))
    assert result["bucket"] == "failed" and row.status == "FAILED"
    alarms = [a for a in _rows(scene, "DELIVERY_ALERT")]
    assert {a.telegram_channel_id for a in alarms} == {ANALYST_CHAT, ADMIN_CHAT}
    assert all("استُنفدت محاولات" in a.payload_json["text"] for a in alarms)


@pytest.mark.asyncio
async def test_priority_close_before_target_before_edit(scene):
    await _publish_card(scene)
    other = _recommendation(scene.db)
    other.analyst_id = scene.analyst.id
    scene.db.flush()
    other_create, = scene.outbox.enqueue_create_deliveries(scene.db, other.id, [CHANNEL])
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 502))
    await scene.outbox._deliver_one(other_create.id, scene.repo._to_entity(other))
    # Enqueue in reverse priority order across two recommendations.
    scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:edit",
                                   payload={"text": "✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000",
                                            "notice_kind": "analyst_edit",
                                            "edits": [{"field": "stop_loss", "label": "عُدّل وقف الخسارة",
                                                       "before": "95,000", "after": "96,000"}]})
    scene.outbox.enqueue_operation(scene.db, other.id, [CHANNEL], "REPLY", "event:target",
                                   payload={"text": "✅ #ETHUSDT SHORT — تحقّق الهدف 1 عند 1,950"})
    scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "CLOSE", "event:close",
                                   payload={"text": "🛑 #BTCUSDT LONG — أُغلقت عند الوقف · النتيجة -5.00%"})
    # The grouped edit is not due yet; make it due to prove ordering only.
    for row in _rows(scene, "REPLY"):
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    scene.db.commit()
    work = scene.outbox._collect_due_work(25)
    ops = []
    for delivery_id, _ in work:
        row = scene.db.query(PublicationDelivery).filter_by(id=delivery_id).one()
        ops.append((row.operation, (row.payload_json or {}).get("priority")))
    assert ops[0][0] == "CLOSE"
    assert [priority for _, priority in ops] == sorted(priority for _, priority in ops)


@pytest.mark.asyncio
async def test_analyst_edits_grouped_60s_one_before_after(scene):
    await _publish_card(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    await life.notify_reply(
        scene.rec.id, "✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 95,000 إلى 96,000", scene.db,
        notice_kind="analyst_edit",
        edits=[{"field": "stop_loss", "label": "عُدّل وقف الخسارة", "before": "95,000", "after": "96,000"}])
    await life.notify_reply(
        scene.rec.id, "✏️ #BTCUSDT LONG — عُدّل وقف الخسارة من 96,000 إلى 97,000", scene.db,
        notice_kind="analyst_edit",
        edits=[{"field": "stop_loss", "label": "عُدّل وقف الخسارة", "before": "96,000", "after": "97,000"}])
    channel_edits = [r for r in _rows(scene, "REPLY")]
    assert [r.status for r in channel_edits] == ["FAILED", "PENDING"]
    merged = channel_edits[1]
    assert "من 95,000 إلى 97,000" in merged.payload_json["text"]
    delay = (merged.next_attempt_at.replace(tzinfo=timezone.utc)
             - datetime.now(timezone.utc)).total_seconds()
    assert 50 <= delay <= 61
    merged.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    for row in _rows(scene, "FOLLOWER_NOTICE"):
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    scene.db.commit()
    await scene.outbox.process_due_once()
    assert scene.notifier.post_notification_reply.await_count == 1
    analyst_sent = [r for r in _rows(scene, "FOLLOWER_NOTICE") if r.status == "SENT"]
    assert len(analyst_sent) == 1
    assert "من 95,000 إلى 97,000" in analyst_sent[0].payload_json["text"]


def test_trailing_threshold_100_moves_zero_then_crossing_and_breakeven_once():
    # LONG entry 100,000; trailing distance 2% of last notified stop.
    last_notified, be = Decimal("90000"), False
    stop = Decimal("90000")
    notices = []
    for index in range(100):  # +100 each: total +10,000 crosses 2% (=1,800) repeatedly if unthrottled
        stop += Decimal("100")
        decision = trailing_notice_decision("LONG", "100000", last_notified, stop, "2", "percentage", be)
        if decision:
            notices.append((index, decision, stop))
            last_notified = stop
            be = be or decision == "breakeven"
    # First notice only after a full 1.0x advance from last notified.
    assert notices[0][2] - Decimal("90000") >= Decimal("1800")
    # Progress notices are a full 1.0x apart; the one break-even crossing
    # may land inside a step by design.
    assert all(notices[i + 1][2] - notices[i][2] >= Decimal("1800")
               for i in range(len(notices) - 1) if notices[i + 1][1] == "progress")
    assert [kind for _, kind, _ in notices].count("breakeven") == 1
    # Micro moves below threshold: zero.
    assert trailing_notice_decision("LONG", "100000", "95000", "95010", "2", "percentage", False) is None
    # SHORT mirror + price-distance unit.
    assert trailing_notice_decision("SHORT", "100000", "110000", "108900", "1000", "price_distance", False) == "progress"
    assert trailing_notice_decision("SHORT", "100000", "110000", "109500", "1000", "price_distance", False) is None


@pytest.mark.asyncio
async def test_processing_recovery_accepted_rerecords_unaccepted_seals(scene):
    await _publish_card(scene)
    accepted, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:accepted",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    unaccepted, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:unaccepted",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 2 عند 120,000"})
    stale = datetime.now(timezone.utc) - timedelta(seconds=601)
    accepted.status, accepted.attempts, accepted.updated_at = "PROCESSING", 1, stale
    accepted.payload_json = {**accepted.payload_json,
                             "telegram_accepted": {"message_id": 777, "reply_message_id": 777,
                                                   "at": stale.isoformat()}}
    unaccepted.status, unaccepted.attempts, unaccepted.updated_at = "PROCESSING", 1, stale
    scene.db.commit()
    scene.outbox.recover_stale_processing()
    assert accepted.status == "SENT"
    assert accepted.payload_json["telegram_reply_message_id"] == 777
    assert unaccepted.status == "FAILED"
    assert unaccepted.last_error == pub.LIVE_SEND_UNCONFIRMED
    assert _rows(scene, "DELIVERY_ALERT")
    scene.notifier.post_notification_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_stuck_publish_deletes_previous_after_two_minutes(scene):
    await _publish_card(scene)
    first, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(first.id, _entity(scene))
    first_reply_id = first.payload_json["telegram_reply_message_id"]
    stuck, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:2",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    stuck.created_at = datetime.now(timezone.utc) - timedelta(seconds=121)
    stuck.next_attempt_at = datetime.now(timezone.utc) + timedelta(hours=1)  # publish still stuck
    scene.db.commit()
    await scene.outbox.process_due_once()
    scene.notifier.delete_channel_message.assert_awaited_once_with(CHANNEL, first_reply_id)
    assert stuck.payload_json["previous_live_outcome"] == "deleted"
    assert stuck.status == "PENDING"  # card + record remain the present


@pytest.mark.asyncio
async def test_edit_failure_bound_replacement_and_containment(scene):
    await _publish_card(scene)
    update, = scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:9")
    update.payload_json = {**(update.payload_json or {}),
                           "first_failed_at": (datetime.now(timezone.utc)
                                               - timedelta(seconds=601)).isoformat()}
    scene.db.commit()
    scene.notifier.post_to_channel = AsyncMock(return_value=(CHANNEL, 900))
    scene.notifier.delete_channel_message = AsyncMock(return_value=False)
    await scene.outbox.process_due_once()
    assert update.status == "FAILED" and update.last_error == "EDIT_BOUND_REPLACED"
    replacement = _rows(scene, "REPLACE")[0]
    assert replacement.status == "SENT" and replacement.telegram_message_id == 900
    published = scene.db.query(PublishedMessage).filter_by(recommendation_id=scene.rec.id).one()
    assert published.telegram_message_id == 900  # same logical card, new message
    assert replacement.payload_json["original_neutralization"] == "containment_declared"
    alarms = _rows(scene, "DELIVERY_ALERT")
    assert alarms and all("احتواء معلن" in a.payload_json["text"] for a in alarms)


@pytest.mark.asyncio
async def test_restart_resume_delete_previous_and_due_rows(scene):
    await _publish_card(scene)
    first, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(first.id, _entity(scene))
    second, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:2",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    await scene.outbox._deliver_one(second.id, _entity(scene))
    # Simulate crash after publish/record, before delete: outcome cleared.
    second.payload_json = {k: v for k, v in second.payload_json.items()
                           if k != "previous_live_outcome"}
    scene.db.commit()
    scene.notifier.delete_channel_message.reset_mock()
    fresh = PublicationOutboxService(scene.repo, scene.notifier)  # restart
    await fresh.process_due_once()
    assert second.payload_json["previous_live_outcome"] == "deleted"
    scene.notifier.delete_channel_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_and_scanner_overlap_one_send(scene):
    await _publish_card(scene)
    row, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    results = await asyncio.gather(
        scene.outbox._deliver_one(row.id, _entity(scene)),
        scene.outbox.process_due_once())
    assert scene.notifier.post_notification_reply.await_count == 1
    assert row.status == "SENT"


@pytest.mark.asyncio
async def test_private_durable_receipt_and_failure_retry(scene):
    from capitalguard.application.services.personal_alert_receipts import read_personal_alert_receipts
    trade = UserTrade(user_id=scene.analyst.id, asset="BTCUSDT", side="LONG",
                      entry=Decimal("100000"), stop_loss=Decimal("95000"),
                      targets=[{"price": "110000", "close_percent": 100.0}],
                      status=UserTradeStatusEnum.ACTIVATED, tracking_kind='PERSONAL')
    scene.db.add(trade)
    scene.db.flush()
    row = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT, text="🏆 تحقق الهدف الأخير · النتيجة +10.00%",
        event_key="trade-final:1", user_trade_id=trade.id)
    same = scene.outbox.enqueue_private_notice(
        scene.db, recipient_chat_id=ANALYST_CHAT, text="🏆 تحقق الهدف الأخير · النتيجة +10.00%",
        event_key="trade-final:1", user_trade_id=trade.id)
    assert row.id == same.id and row.recommendation_id is None
    scene.db.commit()
    scene.notifier.send_private_text = AsyncMock(
        side_effect=[TelegramSendRejected("Forbidden"), (ANALYST_CHAT, 701)])
    assert (await scene.outbox._deliver_one(row.id, None))["bucket"] == "retry"
    receipts = read_personal_alert_receipts(scene.db, scene.analyst)
    assert receipts["items"][0]["delivery_state"] == "RETRY"
    row.next_attempt_at = datetime.now(timezone.utc)
    scene.db.commit()
    assert (await scene.outbox._deliver_one(row.id, None))["bucket"] == "success"
    receipts = read_personal_alert_receipts(scene.db, scene.analyst)
    assert receipts["items"][0]["delivery_state"] == "SENT"
    assert receipts["items"][0]["sent_at"] is not None


def test_zero_share_face_explained_not_zero_close():
    from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text
    rec = SimpleNamespace(
        asset="BTCUSDT", side="LONG", status="PENDING", order_type="LIMIT",
        market="Futures", entry=Decimal("100000"), stop_loss=Decimal("95000"),
        targets=[{"price": "110000", "close_percent": 0},
                 {"price": "120000", "close_percent": 100}],
        open_size_percent=Decimal("100"), leverage_x=20, events=[],
        valid_until=None, closed_at=None, exit_price=None)
    face = build_channel_face_text(rec, display_number=1122)
    assert "Close 0%" not in face
    assert "No close · share not stated" in face
    assert "Close 100%" in face


@pytest.mark.asyncio
async def test_tamper_detected_repaired_and_followers_told(scene, monkeypatch):
    from capitalguard.application.services import channel_post_edit_audit as audit
    from capitalguard.infrastructure.db.models import Channel
    scene.db.add(Channel(analyst_id=scene.analyst.id, telegram_channel_id=CHANNEL, is_active=True))
    scene.db.commit()
    # Baseline system text via a real CREATE acknowledgement.
    ack = SimpleNamespace(chat=SimpleNamespace(id=CHANNEL), message_id=501,
                          text="Original card", date=datetime.now(timezone.utc), edit_date=None)
    scene.notifier.post_to_channel = AsyncMock(
        side_effect=lambda *a, **k: (audit.capture_message(ack), (CHANNEL, 501))[1])
    await _publish_card(scene)
    outcome = audit.observe_edit(
        scene.db, scene.outbox, channel_id=CHANNEL, message_id=501,
        timestamp=int(datetime.now(timezone.utc).timestamp()) + 60,
        text="Tampered card with wrong numbers")
    scene.db.commit()
    assert outcome == "MATERIAL_EDIT"
    alerts = _rows(scene, audit.ALERT)
    assert {a.telegram_channel_id for a in alerts} == {ANALYST_CHAT, ADMIN_CHAT}
    repairs = [r for r in _rows(scene, "UPDATE") if "tamper-repair" in r.idempotency_key]
    notices = [r for r in _rows(scene, "REPLY") if "tamper-notice" in r.idempotency_key]
    assert len(repairs) == 1 and len(notices) == 1
    assert "خارج النظام" in notices[0].payload_json["text"]
    assert "wrong numbers" not in notices[0].payload_json["text"]  # no old/tampered numbers
    await scene.outbox.process_due_once()
    assert repairs[0].status == "SENT" and notices[0].status == "SENT"


@pytest.mark.asyncio
async def test_watch_warning_three_days_and_terminal_notice(scene):
    from capitalguard.application.services.pending_reminder_service import warn_watch_expiring
    scene.rec.valid_until = datetime.now(timezone.utc) + timedelta(days=2)
    trade = UserTrade(user_id=scene.analyst.id, source_recommendation_id=scene.rec.id,
                      asset="BTCUSDT", side="LONG", entry=Decimal("100000"),
                      stop_loss=Decimal("95000"),
                      targets=[{"price": "110000", "close_percent": 100.0}],
                      status=UserTradeStatusEnum.WATCHLIST, tracking_kind="WATCH",
                      original_published_at=datetime.now(timezone.utc) - timedelta(days=5))
    scene.db.add(trade)
    scene.db.commit()
    assert warn_watch_expiring(scene.db, datetime.now(timezone.utc), scene.notifier) == 1
    assert warn_watch_expiring(scene.db, datetime.now(timezone.utc), scene.notifier) == 0
    warnings = [r for r in _rows(scene, "FOLLOWER_NOTICE")
                if "watch-expiry-warning" in r.idempotency_key]
    assert len(warnings) == 1
    assert "ثلاثة أيام" in warnings[0].payload_json["text"]
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    import capitalguard.application.services.lifecycle_service as ls
    original_scope = ls.session_scope
    ls.session_scope = lambda: _scope(scene.db)
    try:
        await life.process_watch_terminal_event(trade.id, "STOP_TOUCHED", Decimal("95000"))
    finally:
        ls.session_scope = original_scope
    ends = [r for r in _rows(scene, "FOLLOWER_NOTICE") if "watch-end" in r.idempotency_key]
    assert len(ends) == 1
    assert "انتهت المراقبة" in ends[0].payload_json["text"]
    assert "بلغ السعر وقف الخسارة" in ends[0].payload_json["text"]
    assert "الخطوة" in ends[0].payload_json["text"]


@pytest.mark.asyncio
async def test_fault_injection_points_no_loss_no_duplicate(scene):
    # After record, before edit/publish: due rows survive a fresh worker.
    await _publish_card(scene)
    update, = scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:5")
    reply, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:5",
        payload={"text": "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000"})
    scene.db.commit()
    fresh = PublicationOutboxService(scene.repo, scene.notifier)
    await fresh.process_due_once()
    assert update.status == "SENT" and reply.status == "SENT"
    assert scene.notifier.edit_recommendation_card_by_ids.await_count == 1
    assert scene.notifier.post_notification_reply.await_count == 1
    # During delete: delete raises, event stays present, no alarm, no resend.
    scene.notifier.delete_channel_message = AsyncMock(side_effect=RuntimeError("boom"))
    second, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:6",
        payload={"text": "🏆 #BTCUSDT LONG — أُغلقت عند الهدف الأخير · النتيجة +15.00%"})
    scene.db.commit()
    assert (await scene.outbox._deliver_one(second.id, _entity(scene)))["bucket"] == "success"
    assert second.payload_json["previous_live_outcome"] == "kept_delete_failed"
    assert _rows(scene, "DELIVERY_ALERT") == []
    await scene.outbox.process_due_once()
    assert scene.notifier.post_notification_reply.await_count == 2


@pytest.mark.asyncio
async def test_trailing_lifecycle_100_moves_no_card_edit_until_threshold(scene):
    scene.rec.status = RecommendationStatusEnum.ACTIVE
    scene.rec.profit_stop_mode = "TRAILING"
    scene.rec.profit_stop_active = True
    scene.rec.profit_stop_trailing_value = Decimal("2")
    scene.rec.profit_stop_trailing_unit = "percentage"
    scene.rec.stop_loss = Decimal("90000")
    scene.db.commit()
    await _publish_card(scene)
    life = LifecycleService(repo=scene.repo, notifier=scene.notifier, outbox_service=scene.outbox)
    life.alert_service = None
    stop = Decimal("90000")
    for _ in range(17):  # +1,700 < 1.0x distance (1,800): silent
        stop += Decimal("100")
        await life.update_sl_for_user_async(scene.rec.id, None, stop, scene.db, engine_mode="TRAILING")
    assert _rows(scene, "REPLY") == []
    assert _rows(scene, "UPDATE") == []
    stop += Decimal("100")  # crosses 1.0x from last notified (90,000)
    await life.update_sl_for_user_async(scene.rec.id, None, stop, scene.db, engine_mode="TRAILING")
    replies = _rows(scene, "REPLY")
    assert len(replies) == 1 and "تقدّم الوقف المتحرك" in replies[0].payload_json["text"]
    assert len(_rows(scene, "UPDATE")) == 1
    analyst = [r for r in _rows(scene, "FOLLOWER_NOTICE") if r.telegram_channel_id == ANALYST_CHAT]
    assert len(analyst) == 1 and "توصيتك" in analyst[0].payload_json["text"]


@pytest.mark.asyncio
async def test_accumulated_card_edits_supersede_to_latest(scene):
    await _publish_card(scene)
    first, = scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:1")
    second, = scene.outbox.enqueue_operation(scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:2")
    scene.db.commit()
    assert first.status == "FAILED" and first.last_error == pub.SUPERSEDED
    assert second.status == "PENDING"
    await scene.outbox.process_due_once()
    assert scene.notifier.edit_recommendation_card_by_ids.await_count == 1
    assert second.status == "SENT"


@pytest.mark.asyncio
async def test_successful_update_never_deletes_event_message(scene):
    # UPDATE edits the standing card only: it is not a channel notice,
    # so a successful UPDATE must never delete the live event message
    # (PUBLICATION_OUTBOX_DESIGN.md, predecessor-deletion criterion 4).
    await _publish_card(scene)
    event, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "REPLY", "event:1",
        payload={"text": "▶️ #BTCUSDT LONG — تفعّلت التوصية عند 100,000"})
    scene.db.commit()
    assert (await scene.outbox._deliver_one(event.id, _entity(scene)))["bucket"] == "success"
    event_message_id = event.payload_json["telegram_reply_message_id"]
    scene.notifier.delete_channel_message.reset_mock()
    scene.notifier.edit_recommendation_card_by_ids.reset_mock()
    update, = scene.outbox.enqueue_operation(
        scene.db, scene.rec.id, [CHANNEL], "UPDATE", "event:2")
    scene.db.commit()
    assert "previous_live_message_id" not in (update.payload_json or {})
    assert (await scene.outbox._deliver_one(update.id, _entity(scene)))["bucket"] == "success"
    assert update.status == "SENT"
    scene.notifier.edit_recommendation_card_by_ids.assert_awaited_once()
    scene.notifier.delete_channel_message.assert_not_awaited()
    assert "previous_live_outcome" not in (update.payload_json or {})
    assert event.status == "SENT"
    assert event.payload_json["telegram_reply_message_id"] == event_message_id
