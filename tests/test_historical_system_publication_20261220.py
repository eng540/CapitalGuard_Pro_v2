from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from telegram import Chat, MessageOriginChannel

from capitalguard.infrastructure.db.models import (
    HistoricalForwardReceipt, HistoricalImportBatch, HistoricalSignal, PublicationDelivery,
    PublishedMessage, Recommendation, User,
)
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler
from tests.test_historical_extraction_trust import TEXT
from tests.test_historical_handler_routing import RAW

POSTED = datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["full", "different", "unconfirmed", "ambiguous", "not_member", "manual_batch"])
async def test_own_system_forward_matches_bound_record_without_external_writes(db_session, monkeypatch, case):
    owner = User(telegram_user_id=91, first_name="Lab", is_active=True)
    db_session.add(owner)
    db_session.flush()
    prices = ["46464.7842", "46418.2263", "46371.6684"]
    saved = Recommendation(analyst_id=owner.id, asset="BTCUSDT", side="SHORT", market="Futures", entry="46568", status="CLOSED",
        stop_loss="46790" if case == "different" else "46789.4835",
        targets=[{"price": price, "close_percent": pct} for price, pct in zip(prices, (30, 50, 20))])
    db_session.add(saved)
    db_session.flush()
    chat_id, post_id = -1007001, 140
    db_session.add(PublishedMessage(recommendation_id=saved.id, telegram_channel_id=chat_id, telegram_message_id=post_id))
    db_session.add(PublicationDelivery(recommendation_id=saved.id, telegram_channel_id=chat_id, telegram_message_id=post_id,
        operation="CREATE", status="SENT", idempotency_key="system-test-create", sent_at=None if case == "unconfirmed" else POSTED))
    if case == "ambiguous":
        db_session.add(PublicationDelivery(recommendation_id=saved.id, telegram_channel_id=chat_id, telegram_message_id=post_id,
            operation="CREATE", status="SENT", idempotency_key="duplicate-system-test-create", sent_at=POSTED))
    db_session.flush()
    from capitalguard.application.services.scalar_source_access import system_forward_source
    assert system_forward_source(db_session, channel_id=chat_id - 1, message_id=post_id) == (False, None)
    assert system_forward_source(db_session, channel_id=chat_id, message_id=post_id + 1) == (False, None)
    channel = Chat(chat_id, "channel", title="Lab")
    origin = MessageOriginChannel(POSTED, channel, post_id)
    message = SimpleNamespace(chat_id=91, message_id=222, text=TEXT, caption=None, photo=[], date=POSTED,
                              forward_origin=origin, reply_text=AsyncMock())
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=91))
    member = AsyncMock(return_value=SimpleNamespace(user=SimpleNamespace(id=91), status="left" if case == "not_member" else "member"))
    context = SimpleNamespace(bot=SimpleNamespace(get_chat_member=member), user_data={})
    reader = AsyncMock(return_value={"status": "success", "data": {"asset": "BTCUSDT", "side": "SHORT", "entry": "46568",
        "stop_loss": "46789.4835", "targets": [{"price": p, "close_percent": n} for p, n in zip(prices, (30, 50, 20))]}})
    monkeypatch.setenv("AI_SERVICE_URL", "http://ai.invalid")
    monkeypatch.setattr(handler, "make_http_ai_call", lambda *a, **kw: reader)
    monkeypatch.setattr(handler, "single_truth_live", lambda: False)
    forbidden = AsyncMock(side_effect=AssertionError("system test used external historical materialization"))
    monkeypatch.setattr(handler, "_materialize_historical_content", forbidden)
    if case == "manual_batch":
        context.user_data[handler.BATCH_KEY] = 5050
        monkeypatch.setattr(handler, "_allowed", lambda *args: True)
        manual = handler.historical_forward_message_handler
        while hasattr(manual, "__wrapped__"):
            manual = manual.__wrapped__
        assert await manual(update, context, db_session, owner) == handler.STAGING
    else:
        await RAW(update, context, db_session, owner)
    message.reply_text.assert_awaited_once()
    rendered = message.reply_text.await_args.args[0].translate(dict.fromkeys(map(ord, "\u2066\u2069")))
    assert "اختبار من منشور النظام نفسه" in rendered
    assert "التدقيق الخارجي" in rendered and ("سجل الأداء" in rendered or "نتيجة أداء" in rendered)
    assert "AUTO_PROGRESS_BLOCKED" not in rendered and "محاكاة" not in rendered
    if case in {"unconfirmed", "ambiguous"}:
        reader.assert_not_awaited()
        member.assert_not_awaited()
        assert "تعذّر ربط المنشور بإيصال وحيد" in rendered
    elif case == "not_member":
        assert "تعذّر التحقق من صلاحية" in rendered
        assert "46789.4835" not in rendered and "مطابقة كاملة" not in rendered
    elif case == "different":
        assert "وقف الخسارة Stop Loss: مختلف عن المسجّل" in rendered
        assert "لم تثبت المطابقة الكاملة" in rendered and "46790" not in rendered
    else:
        assert "مطابقة كاملة مع التوصية الأصلية المسجّلة" in rendered
        assert "بيع SHORT · العقود الآجلة Futures" in rendered
        assert "الهدف 3 TP3 (الحصة): مطابق" in rendered and "سعر الوقف" not in rendered
        assert "وقت النشر: 2026-12-20 11:28:01 (توقيت عدن)" in rendered
    if case not in {"unconfirmed", "ambiguous"}:
        member.assert_awaited_once_with(chat_id=chat_id, user_id=91)
        assert reader.await_count >= 1
    assert all(db_session.scalar(select(func.count()).select_from(model)) == 0 for model in
               (HistoricalForwardReceipt, HistoricalImportBatch, HistoricalSignal))
    assert db_session.scalar(select(func.count()).select_from(Recommendation)) == 1
    forbidden.assert_not_awaited()


def test_alternate_existing_reader_verifies_only_bound_explicit_shares():
    from capitalguard.application.services.historical_system_publication_test import system_test_reading
    reading = {"targets": [{"price": "1.3", "close_percent": 60}, {"price": "1.4", "close_percent": 40}]}
    record = {"mode": "SINGLE_TRUTH", "reading": {"target_levels": [{"price": "1.3", "pct": "60"},
                                                                   {"price": "9.4", "pct": "40"}]}}
    marked = system_test_reading(reading, record)
    assert [t["pct_observed"] for t in marked["targets"]] == [True, False]
    assert "pct_observed" not in reading["targets"][0]
