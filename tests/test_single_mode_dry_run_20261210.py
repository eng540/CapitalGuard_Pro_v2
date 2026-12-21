"""Regression: a SINGLE-mode batch must end the intake with the dry-run preview after one forward.
The mode is written by start_batch onto the batch's metadata; the handler read it from the receipt's metadata,
where it never exists, so the dry-run branch never ran. Pins both modes."""
import asyncio
import inspect
from datetime import datetime, timezone
from types import SimpleNamespace

from telegram.ext import ConversationHandler

from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from capitalguard.interfaces.telegram.historical_forwarding_handler import STAGING
from tests.test_plans_forward_meter_shadow_20261207 import _batch, _user, seeded  # noqa: F401


def _forward(s, u, chat):
    b = _batch(s, u, code=f"CH-SM-{u.telegram_user_id}", chat=chat)
    b.metadata_json = {**dict(b.metadata_json or {}), "mode": "SINGLE"}
    s.commit()
    return b


def _press(s, u, b, chat):
    replies = []

    async def reply_text(text, **k):
        replies.append(text)
    origin = type("MessageOriginChannel", (), {})()
    origin.chat = SimpleNamespace(id=chat)
    origin.message_id = 900
    origin.date = datetime(2025, 1, 1, 10, tzinfo=timezone.utc)
    msg = SimpleNamespace(chat_id=u.telegram_user_id, message_id=77, forward_origin=origin, text="#BTCUSDT LONG Entry 100 SL 95 TP1 105",
                          caption=None, photo=[], date=datetime(2026, 12, 7, tzinfo=timezone.utc), edit_date=None,
                          reply_to_message=None, reply_text=reply_text)
    ctx = SimpleNamespace(user_data={h.BATCH_KEY: b.id}, args=[])
    fn = inspect.unwrap(h.historical_forward_message_handler)
    out = asyncio.run(fn(SimpleNamespace(message=msg), ctx, db_session=s, db_user=u))
    s.commit()
    asyncio.run(s.info.pop("telegram_after_commit")[0]())
    return out, replies, ctx


def test_single_mode_ends_with_the_dry_run_preview(seeded, monkeypatch):
    monkeypatch.setattr(h, "_allowed", lambda *a, **k: True)
    u = _user(seeded, 7401)
    b = _forward(seeded, u, -1009401)
    out, replies, ctx = _press(seeded, u, b, -1009401)
    assert out == ConversationHandler.END
    assert h.BATCH_KEY not in ctx.user_data                       # the intake is closed
    assert replies[0].startswith("📥 حالة الاستلام: مُجهّزة للمراجعة")
    assert len(replies) == 1 and "المعاينة جاهزة: مقبولة " in replies[0] and "، مرفوضة " in replies[0]
    assert "لم تُنشأ توصية حية." in replies[0]
    assert "STAGED" not in replies[0] and "Dry-run" not in replies[0]


def test_batch_mode_stays_in_staging_without_a_dry_run(seeded, monkeypatch):
    monkeypatch.setattr(h, "_allowed", lambda *a, **k: True)
    u = _user(seeded, 7402)
    b = _batch(seeded, u, code="CH-SM-7402", chat=-1009402)       # mode stays BATCH
    out, replies, ctx = _press(seeded, u, b, -1009402)
    assert out == STAGING
    assert ctx.user_data[h.BATCH_KEY] == b.id                     # the intake stays open
    assert replies[0].startswith("📥 حالة الاستلام: مُجهّزة للمراجعة")
    assert not any("المعاينة جاهزة" in r for r in replies)
    assert not any("STAGED" in r or "Dry-run" in r for r in replies)
