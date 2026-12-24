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
            # D: the value applies only after the old->new confirmation.
            if ctx.user_data.get("last_input_state", {}).get("pending"):
                from capitalguard.interfaces.telegram.schemas import TypedCallback
                q = MagicMock(); q.answer = AsyncMock(); q.edit_message_text = AsyncMock()
                q.message = SimpleNamespace(chat_id=1, message_id=2)
                asyncio.run(mh.PortfolioController.handle_edit_confirm(
                    SimpleNamespace(callback_query=q), ctx, MagicMock(),
                    SimpleNamespace(telegram_user_id=UID), TypedCallback.parse(f"mgmt:confirm_edit:4242:{ctx.user_data['last_input_state']['edit_token']}")))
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


# ---- bounded finite-age contract, boundaries, shared TTL, reply path ----
import math
import pytest


NOW = 1_800_000_000.0


@pytest.mark.parametrize("ts,ok", [
    (NOW, True),                                   # age 0
    (NOW - mh.INPUT_PROMPT_TTL_SECONDS, True),     # age == TTL (boundary still valid)
    (NOW - mh.INPUT_PROMPT_TTL_SECONDS - 0.001, False),
    (NOW + 0.001, False),                          # future
    (NOW + 10_000, False),
    (float("nan"), False), (float("inf"), False), (float("-inf"), False),
    (True, False), (False, False),                 # bool is not a timestamp
    ("1799999999", False), (None, False), ([], False),
    (NOW - 1, True), (int(NOW) - 1, True),
])
def test_prompt_freshness_contract(ts, ok):
    assert mh._prompt_is_fresh(ts, NOW) is ok


def test_future_and_nonfinite_stamps_apply_nothing_through_the_handler():
    for bad in (time.time() + 3600, float("nan"), float("inf"), True, "x"):
        s = _state(0); s["ts"] = bad
        ctx, life, msg = _run(s)
        life.update_entry_and_notes_async.assert_not_awaited()
        assert "last_input_state" not in ctx.user_data, bad


def test_ttl_constant_equals_the_management_conversation_timeout():
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    assert mh.INPUT_PROMPT_TTL_SECONDS == ch.MANAGEMENT_TIMEOUT == 1800


def _reply_path(state, text="new notes"):
    """Group 0 master reply handler (REPLY filter) first, then group-2 handle_text_input, for one update."""
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    ctx = SimpleNamespace(user_data={AWAITING_INPUT_KEY: dict(state), "last_input_state": dict(state)}, bot=SimpleNamespace(username="b"))
    life = MagicMock(); life.update_entry_and_notes_async = AsyncMock()
    msg = MagicMock(); msg.text = text; msg.reply_text = AsyncMock(); msg.delete = AsyncMock()
    upd = SimpleNamespace(message=msg, effective_user=SimpleNamespace(id=UID), callback_query=None, effective_message=msg)
    inner = ch.master_reply_handler
    while hasattr(inner, "__wrapped__"):
        inner = inner.__wrapped__

    async def both():
        await inner(upd, ctx, MagicMock(), SimpleNamespace(id=1, user_type=None))
        with patch.object(mh, "get_service", return_value=life):
            try:
                await mh.PortfolioController.handle_text_input(upd, ctx, MagicMock(), SimpleNamespace(telegram_user_id=UID))
                if ctx.user_data.get("last_input_state", {}).get("pending"):
                    from capitalguard.interfaces.telegram.schemas import TypedCallback
                    q = MagicMock(); q.answer = AsyncMock(); q.edit_message_text = AsyncMock()
                    q.message = SimpleNamespace(chat_id=1, message_id=2)
                    await mh.PortfolioController.handle_edit_confirm(
                        SimpleNamespace(callback_query=q), ctx, MagicMock(),
                        SimpleNamespace(telegram_user_id=UID), TypedCallback.parse(f"mgmt:confirm_edit:4242:{ctx.user_data['last_input_state']['edit_token']}"))
            except Exception:
                pass
    asyncio.run(both())
    return ctx, life


def test_reply_path_fresh_prompt_applies_through_the_fallback():
    _, life = _reply_path(_state(5))
    life.update_entry_and_notes_async.assert_awaited_once()


def test_reply_path_expired_or_unstamped_prompt_applies_nothing():
    for st in (_state(mh.INPUT_PROMPT_TTL_SECONDS + 5), _state(0, ts=False)):
        _, life = _reply_path(st)
        life.update_entry_and_notes_async.assert_not_awaited()
