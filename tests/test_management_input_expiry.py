"""A pending management edit prompt expires: an abandoned prompt must not apply a later plain message to the old record."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.conversation_handlers import AWAITING_INPUT_KEY

UID = 9100888


def _state(age, ts=True):
    s = {"action": "edit_notes", "rec_id": 4242, "chat_id": 1, "message_id": 2}
    if ts:
        s["ts"] = time.time() - age
    return s


def _run(state, text="stray"):
    ctx = SimpleNamespace(user_data={AWAITING_INPUT_KEY: dict(state), "last_input_state": dict(state)}, bot=SimpleNamespace(username="b"))
    life = MagicMock(); life.update_entry_and_notes_async = AsyncMock()
    msg = MagicMock(); msg.text = text; msg.reply_text = AsyncMock()
    upd = SimpleNamespace(message=msg)
    with patch.object(mh, "get_service", return_value=life):
        try:
            asyncio.run(mh.PortfolioController.handle_text_input(upd, ctx, MagicMock(), SimpleNamespace(telegram_user_id=UID)))
        except Exception:
            pass
    return ctx, life, msg


def test_fresh_prompt_still_applies():
    ctx, life, _ = _run(_state(5))
    life.update_entry_and_notes_async.assert_awaited_once()
    assert life.update_entry_and_notes_async.await_args.args[0] == 4242


def test_prompt_just_inside_the_window_applies():
    _, life, _ = _run(_state(mh.INPUT_PROMPT_TTL_SECONDS - 5))
    life.update_entry_and_notes_async.assert_awaited_once()


def test_expired_prompt_applies_nothing_clears_both_keys_and_tells_the_user():
    ctx, life, msg = _run(_state(mh.INPUT_PROMPT_TTL_SECONDS + 5))
    life.update_entry_and_notes_async.assert_not_awaited()
    assert AWAITING_INPUT_KEY not in ctx.user_data and "last_input_state" not in ctx.user_data
    msg.reply_text.assert_awaited_once_with(mh._INPUT_EXPIRED_TEXT)


def test_prompt_without_timestamp_fails_closed():
    ctx, life, msg = _run(_state(0, ts=False))
    life.update_entry_and_notes_async.assert_not_awaited()
    assert "last_input_state" not in ctx.user_data


def test_every_new_prompt_is_stamped():
    ctx = SimpleNamespace(user_data={}, bot=MagicMock())
    q = MagicMock(); q.answer = AsyncMock(); q.message = SimpleNamespace(chat=SimpleNamespace(type="private"), chat_id=1, message_id=2)
    cb = SimpleNamespace(action="edit_notes", get_int=lambda i: 4242)
    upd = SimpleNamespace(callback_query=q)
    with patch.object(mh, "safe_edit_message", new_callable=AsyncMock):
        asyncio.run(mh.PortfolioController.handle_edit_selection(upd, ctx, MagicMock(), SimpleNamespace(), cb))
    for key in (AWAITING_INPUT_KEY, "last_input_state"):
        assert isinstance(ctx.user_data[key]["ts"], float), key
