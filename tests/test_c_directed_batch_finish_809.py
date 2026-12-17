"""C batch #809: a duplicate must be visible and excluded by the same read model."""
import inspect
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.summary_contract import summarize_batch
from capitalguard.infrastructure.db.models import ChannelCatalog, HistoricalForwardReceipt, HistoricalImportBatch, Recommendation
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler


def _case(db_session):
    owner = UserRepository(db_session).find_or_create(telegram_id=749101, first_name="Synthetic owner", is_active=True)
    outsider = UserRepository(db_session).find_or_create(telegram_id=749102, first_name="Synthetic outsider", is_active=True)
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


def _registered_status():
    from telegram.ext import CommandHandler, ConversationHandler

    app = MagicMock()
    handler.register_historical_forwarding_handlers(app)
    installed = [call.args[0] for call in app.add_handler.call_args_list]
    direct = next(h for h in installed if isinstance(h, CommandHandler) and "historical_forward_status" in h.commands)
    conversation = next(h for h in installed if isinstance(h, ConversationHandler) and h.name == "historical_forwarding_intake")
    staging = next(h for h in conversation.states[handler.STAGING] if isinstance(h, CommandHandler) and "historical_forward_status" in h.commands)
    assert direct.callback is staging.callback
    return direct.callback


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
    monkeypatch.setattr(handler, "independent_read_session", lambda: nullcontext(db_session), raising=False)
    await _registered_status()(update, command)
    assert update.message.reply_text.await_args.args[0] == finish
    assert persisted.status == "DRY_RUN" and persisted.metadata_json == state and command.user_data == {}
    assert not db_session.query(Recommendation).count()


@pytest.mark.asyncio
async def test_batch_status_by_id_does_not_expose_another_users_receipt_count(db_session, monkeypatch):
    _, outsider, batch, update = _case(db_session)
    update.effective_user.id = outsider.telegram_user_id
    ctx = SimpleNamespace(user_data={}, args=[str(batch.id)])
    monkeypatch.setattr(handler, "independent_read_session", lambda: nullcontext(db_session), raising=False)
    await _registered_status()(update, ctx)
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


@pytest.mark.asyncio
async def test_registered_status_missing_inactive_and_overlong_id_do_not_enter_writer(db_session, monkeypatch):
    from sqlalchemy import event
    from capitalguard.infrastructure.db import uow

    owner, _, _, update = _case(db_session)
    callback = _registered_status()
    monkeypatch.setattr(handler, "independent_read_session", lambda: nullcontext(db_session), raising=False)
    monkeypatch.setattr(uow, "SessionScoped", MagicMock(side_effect=AssertionError("read command entered writer UoW")))
    conn = db_session.connection()
    statements = []
    def record(_, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())
    event.listen(conn, "before_cursor_execute", record)
    try:
        original = owner.telegram_user_id
        update.effective_user.id = original + 9000
        await callback(update, SimpleNamespace(args=["809"], user_data={}))
        assert "existing active account" in update.message.reply_text.await_args.args[0]
        assert statements == ["SELECT"]
        update.effective_user.id = original
        statements.clear()
        await callback(update, SimpleNamespace(args=["9" * 5000], user_data={}))
        assert "Usage:" in update.message.reply_text.await_args.args[0]
        assert statements == []
        owner.is_active = False
        db_session.flush()
        statements.clear()
        await callback(update, SimpleNamespace(args=["809"], user_data={}))
        assert "existing active account" in update.message.reply_text.await_args.args[0]
        assert statements == ["SELECT"]
    finally:
        event.remove(conn, "before_cursor_execute", record)


def test_reconciliation_failure_names_its_reason_even_with_enough_measured_records():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary

    contract = {"inputs": {"received": 2, "unaccounted": 1, "reconciled": False, "breakdown": {"closed_targets": 1}},
                "outcome": {"measurable": {"count": 1, "win_rate_pct": 100}},
                "eligibility": {"min_sample": 1, "ratios_shown": True}}
    output = build_batch_summary({"review_state": "DRY_RUN"}, contract=contract).text
    assert "لم يتطابق تصنيف المدخلات مع عدد المستلمة" in output
    assert "دون الحد المعتمد" not in output and "100%" not in output


@pytest.mark.parametrize("measured,minimum,reason", [
    (0, 10, "لا نتائج مغلقة مقاسة"),
    (2, 10, "دون الحد المعتمد"),
    (10, 10, "النسبة غير متاحة من العقد"),
])
def test_withhold_copy_matches_zero_below_floor_or_unavailable(measured, minimum, reason):
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary

    contract = {"inputs": {"received": measured, "accounted": measured, "reconciled": True},
                "outcome": {"measurable": {"count": measured}},
                "eligibility": {"min_sample": minimum, "ratios_shown": False}}
    output = build_batch_summary({"review_state": "DRY_RUN"}, contract=contract).text
    line = next(line for line in output.splitlines() if line.startswith("لا تُعرض نسبة فوز:"))
    assert reason in line
    assert ("دون الحد المعتمد" in line) is (0 < measured < minimum)


@pytest.mark.asyncio
async def test_registered_directed_finish_refuses_a_group_even_for_owner(db_session, monkeypatch):
    from capitalguard.infrastructure.db import uow
    from telegram.ext import CommandHandler, ConversationHandler

    _, _, batch, update = _case(db_session)
    update.effective_chat.type = "supergroup"
    ctx = SimpleNamespace(user_data={handler.BATCH_KEY: batch.id}, args=[])
    app = MagicMock()
    handler.register_historical_forwarding_handlers(app)
    conversation = next(call.args[0] for call in app.add_handler.call_args_list
                        if isinstance(call.args[0], ConversationHandler)
                        and call.args[0].name == "historical_forwarding_intake")
    finish = next(h for h in conversation.states[handler.STAGING]
                  if isinstance(h, CommandHandler) and "historical_forward_finish" in h.commands)
    monkeypatch.setattr(uow, "SessionScoped", MagicMock(side_effect=AssertionError("group entered writer UoW")))
    await finish.callback(update, ctx)
    assert update.message.reply_text.await_args.args[0] == "🚫 Historical batch finish is available only in a private chat."
    assert ctx.user_data[handler.BATCH_KEY] == batch.id and batch.status == "STAGING"
