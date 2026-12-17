"""C batch #809: a duplicate must be visible and excluded by the same read model."""
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.summary_contract import summarize_batch
from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalForwardReceipt, HistoricalImportBatch, Recommendation
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler


def _case(db_session):
    owner = UserRepository(db_session).find_or_create(telegram_id=749101, first_name="Synthetic owner")
    outsider = UserRepository(db_session).find_or_create(telegram_id=749102, first_name="Synthetic outsider")
    catalog = ChannelCatalog(telegram_channel_id=-100749, title="Synthetic CH-000001", public_ref="CH-000001")
    db_session.add(catalog)
    db_session.flush()
    batch = HistoricalForwardingService().start_batch(db_session, channel_catalog_id=catalog.id, requested_by_user_id=owner.id,
                                                      expected_source_chat_id=catalog.telegram_channel_id, mode="BATCH")
    batch.id = 809
    db_session.flush()
    receipt = HistoricalForwardReceipt(id=873, batch_id=batch.id, forwarding_user_id=owner.id,
                                        receiver_chat_id=owner.telegram_user_id, receiver_message_id=9094,
                                        source_chat_id=catalog.telegram_channel_id, source_message_id=352,
                                        source_origin_type="CHANNEL", content_hash="d" * 64,
                                        validation_status="DUPLICATE")
    db_session.add(receipt)
    db_session.flush()
    message = AsyncMock()
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"),
                             effective_user=SimpleNamespace(id=owner.telegram_user_id))
    return owner, outsider, batch, update


@pytest.mark.asyncio
async def test_finish_and_read_only_status_render_reconciled_batch_809(db_session, monkeypatch):
    owner, _, batch, update = _case(db_session)
    ctx = SimpleNamespace(user_data={handler.BATCH_KEY: 809}, args=[])
    monkeypatch.setattr(handler, "queue_telegram_after_commit", lambda *_: False)
    await inspect.unwrap(handler.historical_forward_finish_cmd)(update, ctx, db_session=db_session, db_user=owner)
    finish = update.message.reply_text.await_args.args[0]
    assert "المدخلات المستلمة: 1" in finish
    assert "مكررة (سبق تسجيلها) 1" in finish and "مجموع الخانات: 1 من 1 مستلمة" in finish
    assert "مقام معدل الفوز: 0" in finish and "خارج مقام القياس: مكررة سبق تسجيلها 1" in finish
    assert "نسبة الفوز:" not in finish and "R الإجمالي: غير مؤهل" in finish
    assert "accepted=0" not in finish
    assert handler.BATCH_KEY not in ctx.user_data
    persisted = db_session.get(HistoricalImportBatch, batch.id)
    assert persisted.status == "DRY_RUN" and persisted.total_records == 1 and persisted.accepted_records == persisted.rejected_records == 0
    state = dict(persisted.metadata_json)
    command = SimpleNamespace(user_data={}, args=["809"])
    await inspect.unwrap(handler.historical_forward_status_cmd)(update, command, db_session=db_session, db_user=owner)
    assert update.message.reply_text.await_args.args[0] == finish
    assert persisted.status == "DRY_RUN" and persisted.metadata_json == state and command.user_data == {}
    assert not db_session.query(Recommendation).count()


@pytest.mark.asyncio
async def test_batch_status_by_id_does_not_expose_another_users_receipt_count(db_session):
    _, outsider, batch, update = _case(db_session)
    update.effective_user.id = outsider.telegram_user_id
    ctx = SimpleNamespace(user_data={}, args=[str(batch.id)])
    await inspect.unwrap(handler.historical_forward_status_cmd)(update, ctx, db_session=db_session, db_user=outsider)
    assert update.message.reply_text.await_args.args[0] == "⚠️ Historical batch unavailable in this chat."


def test_mixed_batch_reconciles_duplicate_extraction_failure_and_active_without_partial_r(db_session):
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary

    owner, _, batch, _ = _case(db_session)
    for index, status in enumerate(("REJECTED_ORIGIN", "STAGED", "INGESTED"), start=1):
        db_session.add(HistoricalForwardReceipt(id=873 + index, batch_id=batch.id, forwarding_user_id=owner.id,
                       receiver_chat_id=owner.telegram_user_id, receiver_message_id=9094 + index,
                       source_origin_type="CHANNEL", content_hash=f"{index}" * 64, validation_status=status))
    db_session.flush()
    result = summarize_batch(db_session, batch.id, items=[{"receipt_id": 876, "measurement": {"status": "OPEN", "realized_pct": "25"}}])
    assert result["inputs"]["received"] == result["inputs"]["accounted"] == 4
    assert {bucket: n for bucket, n in result["inputs"]["breakdown"].items() if n} == {
        "duplicate": 1, "extraction_failed": 1, "active": 1, "incomplete": 1,
    }
    assert result["outcome"]["denominator"] == {
        "count": 0, "excluded": {"duplicate": 1, "extraction_failed": 1, "active": 1, "incomplete": 1},
    }
    view = build_batch_summary({"review_state": "DRY_RUN", "review_batch_id": batch.id}, contract=result)
    assert "نشطة 1" in view.text and "مجموع الخانات: 4 من 4 مستلمة" in view.text
    assert "نشطة محققة جزئياً: 1" in view.text and "R الإجمالي: غير مؤهل" in view.text
    assert "نسبة الفوز:" not in view.text
