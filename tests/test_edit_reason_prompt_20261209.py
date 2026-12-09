"""Owner item 4 (v4.1 4e-7): after «تعديل» the draft card is followed by ONE optional prompt «اكتب سبب التعديل (اختياري) أو تجاوز».
A reply is stored as the reason, the skip button stores it empty, and the reason reaches the edit log written by record_forward_edit.
Real handlers throughout (press, draft, reply handler, callback, log writer); only the Telegram transport is faked."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

PUB = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
CH = {"id": -1001, "title": "Gold Channel"}
READING = {"asset": "BTCUSDT", "side": "LONG", "entry": "47000", "stop_loss": "46000",
           "targets": [{"price": "48000", "close_percent": None}], "market": "Futures"}


def _press():
    """Real _edit_press -> real show_forward_draft -> real prompt. Returns (context, preview, batch, session, sent messages)."""
    sent = []

    async def reply_html(text, **kw):
        sent.append((text, kw))
        return SimpleNamespace(message_id=100 + len(sent))
    batch = SimpleNamespace(requested_by_user_id=1, metadata_json={"edit_offer": {"reading": READING, "published_at": PUB.isoformat(), "raw_text": "raw", "channel": CH}}, status="REVIEW_REQUIRED")
    session = MagicMock(); session.get.return_value = batch
    message = SimpleNamespace(message_id=4, chat_id=5, reply_html=reply_html)
    q = SimpleNamespace(answer=AsyncMock(), message=message)
    ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(edit_message_text=AsyncMock(), delete_message=AsyncMock()))
    asyncio.run(hfh._edit_press(q, ctx, session, SimpleNamespace(id=1), 11))
    return ctx, ctx.user_data[tsh.PREVIEW_KEY], batch, session, sent


def _reply(ctx, prompt_id, text):
    msg = SimpleNamespace(chat_id=5, text=text, reply_to_message=SimpleNamespace(message_id=prompt_id),
                          reply_text=AsyncMock(), reply_html=AsyncMock())
    asyncio.run(tsh.text_signal_correction(SimpleNamespace(message=msg), ctx))


def test_press_sends_the_draft_then_one_optional_prompt_with_a_skip_button():
    ctx, p, *_rest, sent = _press()
    assert len(sent) == 2 and "اكتب سبب التعديل (اختياري) أو تجاوز" in sent[1][0]
    data = [b.callback_data for row in sent[1][1]["reply_markup"].inline_keyboard for b in row]
    assert data == [f"txtrec:skip:{p['pid']}"]
    assert tsh._EDIT_REGISTRY[(5, 102)] == {"pid": p["pid"], "field": "edit_reason"}


def test_a_reply_is_stored_and_reaches_the_edit_log():
    ctx, p, batch, session, sent = _press()
    _reply(ctx, 102, "  دخلت السوق قبل الإشارة  ")
    assert p["edit_reason"] == "دخلت السوق قبل الإشارة"
    assert (5, 102) not in tsh._EDIT_REGISTRY                          # the prompt is consumed
    p["entry"] = "47500"
    assert hfh.record_forward_edit(session, SimpleNamespace(id=1), p) is True
    assert batch.metadata_json["edit_log"][0]["reason"] == "دخلت السوق قبل الإشارة"


def test_skip_stores_it_empty_and_the_log_has_no_reason():
    ctx, p, batch, session, sent = _press()
    q = SimpleNamespace(data=f"txtrec:skip:{p['pid']}", answer=AsyncMock(),
                        message=SimpleNamespace(chat_id=5, message_id=102, delete=AsyncMock()))
    asyncio.run(tsh.text_signal_callback(SimpleNamespace(callback_query=q), ctx))
    assert p["edit_reason"] == "" and (5, 102) not in tsh._EDIT_REGISTRY
    q.message.delete.assert_awaited()
    assert hfh.record_forward_edit(session, SimpleNamespace(id=1), p) is True
    assert "reason" not in batch.metadata_json["edit_log"][0]            # the edit is never blocked by a missing reason


def test_a_long_reason_is_cut_at_500_and_a_blank_reply_is_refused_without_losing_the_prompt():
    ctx, p, batch, session, sent = _press()
    msg = SimpleNamespace(chat_id=5, text="   ", reply_to_message=SimpleNamespace(message_id=102), reply_text=AsyncMock(), reply_html=AsyncMock())
    asyncio.run(tsh.text_signal_correction(SimpleNamespace(message=msg), ctx))
    assert "edit_reason" not in p and (5, 102) in tsh._EDIT_REGISTRY
    _reply(ctx, 102, "س" * 900)
    assert len(p["edit_reason"]) == 500


def test_the_skip_action_is_routed_by_the_registered_callback_pattern():
    import inspect
    src = inspect.getsource(tsh.register_text_signal_handlers)
    assert "back|skip|hist" in src


def test_a_reason_belongs_to_one_edit_only_the_next_edit_starts_without_one():
    ctx, p, batch, session, sent = _press()
    _reply(ctx, 102, "first reason")
    p["entry"] = "47500"
    assert hfh.record_forward_edit(session, SimpleNamespace(id=1), p) is True
    p["entry"] = "47800"
    assert hfh.record_forward_edit(session, SimpleNamespace(id=1), p) is True
    first, second = batch.metadata_json["edit_log"]
    assert first["reason"] == "first reason" and "reason" not in second
