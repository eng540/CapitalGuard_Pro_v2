from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden, TimedOut

from capitalguard.application.services.channel_post_edit_audit import ABSENCE_ALERT
from capitalguard.application.services.publication_outbox_service import ABSENCE_SEND_UNCONFIRMED
from capitalguard.infrastructure.db.models import PublicationDelivery
from tests.test_channel_post_edit_audit import ADMIN, AUTHOR, CHANNEL, POST, deliver_create, scene  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,expected", [
    ("Message to be replied not found", True),
    ("Reply message not found", True),
    ("Replied message not found", True),
    ("permission", False),
    ("timeout", False),
    ("unrelated bad request", False),
    ("local anchor missing", False),
    ("saved date absent", False),
    ("anchor changes during send", False),
])
async def test_only_exact_telegram_rejection_produces_a_single_coded_private_notice(scene, outcome, expected):
    await deliver_create(scene)
    db, rec, outbox, notifier, create = scene
    async def reply(**_kwargs):
        if outcome == "timeout":
            raise TimedOut()
        if outcome == "permission":
            raise Forbidden("bot is not a member")
        if outcome == "anchor changes during send":
            create.sent_at = None
            db.commit()
        raise BadRequest(outcome if expected or outcome == "unrelated bad request" else "Message to be replied not found")
    notifier.bot.send_message = AsyncMock(side_effect=reply)
    for event in ("lifecycle-1", "lifecycle-2"):
        row, = outbox.enqueue_operation(db, rec.id, [CHANNEL], "REPLY", event, {"text": "raw market message"}, wake_worker=False)
        if outcome == "saved date absent":
            create.sent_at = None
        if outcome == "local anchor missing":
            row.payload_json = {"text": "raw market message"}  # no pinned CREATE or post
        result = await outbox._deliver_one(row.id, outbox.repo._to_entity(rec))
        # Outputs-C: an explicit Telegram rejection is confirmed-not-sent,
        # so it retries inside the named limit instead of sealing; only an
        # unconfirmed/anchor outcome is terminal here.
        assert result["bucket"] == ("retry" if outcome in ("permission", "unrelated bad request")
                                    else "failed")
    notices = db.query(PublicationDelivery).filter_by(operation=ABSENCE_ALERT).order_by(PublicationDelivery.telegram_channel_id).all()
    if not expected:
        assert not notices
        if outcome == "local anchor missing":
            notifier.bot.send_message.assert_not_awaited()
        return
    assert notifier.bot.send_message.await_count == 2  # ordinary replies, not probes
    for attempt in notifier.bot.send_message.await_args_list:
        assert attempt.kwargs["chat_id"] == CHANNEL
        reply_parameters = attempt.kwargs["reply_parameters"]
        assert reply_parameters.message_id == POST and reply_parameters.allow_sending_without_reply is False
    assert [notice.telegram_channel_id for notice in notices] == [AUTHOR, ADMIN]
    for notice in notices:
        assert "raw market message" not in str(notice.payload_json)
        assert "Original" not in str(notice.payload_json)
        assert "لا يثبت ذلك حذف المنشور" in notice.payload_json["text"]
        assert f"https://t.me/c/{str(CHANNEL)[4:]}/{POST}" in notice.payload_json["text"]
        proof = notice.payload_json["post_unavailable_evidence"]
        assert proof["basis"] == "TELEGRAM_REPLY_ORIGINAL_NOT_FOUND"
        assert proof["channel_id"] == str(CHANNEL) and proof["message_id"] == str(POST)
        assert datetime.fromisoformat(proof["observed_at"]).utcoffset() == timezone.utc.utcoffset(None)
    notifier.bot.send_message.reset_mock(side_effect=True)
    notice = notices[0]
    notifier.bot.send_message.side_effect = TimedOut()
    entity = outbox.repo._to_entity(rec)
    assert (await outbox._deliver_one(notice.id, entity))["bucket"] == "failed"
    assert notice.last_error == ABSENCE_SEND_UNCONFIRMED
    assert (await outbox._deliver_one(notice.id, entity, allow_failed_retry=True))["bucket"] == "failed"  # unconfirmed: never re-sent
    notifier.bot.send_message.assert_awaited_once()
    assert notifier.bot.send_message.await_args.kwargs["chat_id"] == AUTHOR


@pytest.mark.asyncio
async def test_secondary_alert_failure_preserves_existing_lifecycle_failure(scene, monkeypatch):
    from capitalguard.application.services import publication_outbox_service as pub

    await deliver_create(scene)
    db, rec, outbox, notifier, _ = scene
    row, = outbox.enqueue_operation(db, rec.id, [CHANNEL], "CLOSE", "closing", {"text":"fixture"}, wake_worker=False)
    notifier.bot.send_message = AsyncMock(side_effect=BadRequest("Message to be replied not found"))
    def unavailable(*_args, **_kwargs):
        raise ValueError("fixture evidence storage failure")
    monkeypatch.setattr(pub, "record_unavailable_reply_anchor", unavailable)
    result = await outbox._deliver_one(row.id, outbox.repo._to_entity(rec))
    assert result["bucket"] == "failed"
    assert row.status == "FAILED" and row.last_error == pub.LIVE_ANCHOR_BLOCKED
    assert db.query(PublicationDelivery).filter_by(operation=ABSENCE_ALERT).count() == 0
