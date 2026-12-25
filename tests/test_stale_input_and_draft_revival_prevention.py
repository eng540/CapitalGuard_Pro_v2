"""Candidate fix: (1) an orphaned creation draft (no active creation conversation) is not revived by a reply;
(2) cancel clears the pending management text-input prompt so a later plain message edits nothing.
Valid flows kept: in-conversation add-notes, and management input replies. Real handler tables; no Redis, no DB writes."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.ext import Application, ConversationHandler, MessageHandler

from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: F401
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackNamespace

UID = 9100777



def _app():
    app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
    register_all_handlers(app)
    return app


_APP = None


def _live_app():
    global _APP
    if _APP is None:
        _APP = _app()
    return _APP


def _creation_conv(app):
    return next(h for h in app.handlers[0] if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")


async def _inner_master(update, context, **kw):
    """The real master_reply_handler body without the DB-bound decorators."""
    return await _unwrap(ch.master_reply_handler)(update, context, MagicMock(), SimpleNamespace(id=1))


def _standalone(upd, ctx):
    real = ch.master_reply_handler
    async def via(update, context):
        return await _unwrap(real)(update, context, MagicMock(), SimpleNamespace(id=1))
    with patch.object(ch, "master_reply_handler", via):
        return asyncio.run(ch.standalone_reply_handler(upd, ctx))


def _draft_ctx(age_s, **extra):
    d = {ch.DRAFT_KEY: {"asset": "BTCUSDT", "side": "LONG", "token": "tok123456789abcdef", "notes": "orig"},
         ch.LAST_ACTIVITY_KEY_CREATION: time.time() - age_s}
    d.update(extra)
    return SimpleNamespace(user_data=d, application=_live_app())


def _upd(text="note"):
    msg = MagicMock(); msg.text = text; msg.reply_text = AsyncMock(); msg.delete = AsyncMock()
    return SimpleNamespace(message=msg, callback_query=None, effective_message=msg, effective_user=SimpleNamespace(id=UID), effective_chat=SimpleNamespace(id=UID)), msg


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _group0_reply_handler(app):
    return next(h for h in app.handlers[0] if isinstance(h, MessageHandler) and h.callback is ch.standalone_reply_handler)


def test_registered_outside_conversation_reply_handler_is_the_standalone_one():
    app = _app()
    _group0_reply_handler(app)  # raises StopIteration if the table still points at master_reply_handler
    assert not any(isinstance(h, MessageHandler) and h.callback is ch.master_reply_handler for h in app.handlers[0])


def test_orphan_draft_reply_outside_a_conversation_is_ignored_at_any_age():
    for age in (5, ch.CONVERSATION_TIMEOUT_CREATION - 1, ch.CONVERSATION_TIMEOUT_CREATION + 60):
        ctx = _draft_ctx(age)
        before = dict(ctx.user_data[ch.DRAFT_KEY])
        upd, msg = _upd("hijack note")
        with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card, \
             patch.object(ch, "master_reply_handler", new_callable=AsyncMock) as master:
            r = asyncio.run(ch.standalone_reply_handler(upd, ctx))
        assert r is None
        card.assert_not_awaited(); master.assert_not_awaited()
        assert ctx.user_data[ch.DRAFT_KEY] == before, age  # nothing written, nothing cleaned
        msg.reply_text.assert_not_awaited()


def test_management_input_reply_still_reaches_the_master_handler():
    ctx = _draft_ctx(5, **{ch.AWAITING_INPUT_KEY: {"action": "edit_sl"}})
    upd, _ = _upd("123")
    with patch.object(ch, "master_reply_handler", new_callable=AsyncMock, return_value=None) as master:
        asyncio.run(ch.standalone_reply_handler(upd, ctx))
    master.assert_awaited_once()


def test_valid_in_conversation_add_notes_flow_is_preserved():
    app = _app()
    conv = next(h for h in app.handlers[0] if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")
    notes_handlers = conv.states[ch.AWAITING_NOTES]
    assert any(h.callback is ch.master_reply_handler for h in notes_handlers)
    inner = _unwrap(ch.master_reply_handler)
    ctx = _draft_ctx(5)
    upd, _ = _upd("my new notes")
    with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
        r = asyncio.run(inner(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ch.AWAITING_REVIEW
    assert ctx.user_data[ch.DRAFT_KEY]["notes"] == "my new notes"
    card.assert_awaited_once()


# ---- stray management input ----
def _mgmt_ctx():
    state = {"action": "edit_notes", "rec_id": 4242, "chat_id": 1, "message_id": 2, "ts": time.time()}
    return SimpleNamespace(user_data={ch.AWAITING_INPUT_KEY: dict(state), ch.LAST_INPUT_STATE_KEY: dict(state)}, bot=SimpleNamespace(username="b"))


def _text_input(ctx, text="stray words"):
    life = MagicMock()
    life.update_entry_and_notes_async = AsyncMock()
    upd, msg = _upd(text)
    with patch.object(mh, "get_service", return_value=life):
        try:
            asyncio.run(mh.PortfolioController.handle_text_input(upd, ctx, MagicMock(), SimpleNamespace(telegram_user_id=UID)))
        except Exception:
            pass  # the post-save card refresh uses mocks; only the service call matters here
    return life


def test_control_stray_text_stages_without_writing_until_confirm():
    # Package D edit contract: a stray reply to a live prompt only
    # stages old -> new for confirmation; nothing is written until
    # the analyst confirms, and cancelling changes nothing.
    ctx = _mgmt_ctx()
    life = _text_input(ctx)
    life.update_entry_and_notes_async.assert_not_awaited()
    state = ctx.user_data[ch.LAST_INPUT_STATE_KEY]
    assert state["pending"] == {"kind": "notes", "value": "stray words"}
    assert state["rec_id"] == 4242 and state.get("edit_token")


def test_cancel_command_clears_the_pending_input_so_stray_text_edits_nothing():
    ctx = _mgmt_ctx()
    ctx.user_data[ch.DRAFT_KEY] = {"token": "tok123456789abcdef"}
    upd, msg = _upd("/cancel")
    asyncio.run(ch.cancel_creation_handler(upd, ctx))
    assert ch.AWAITING_INPUT_KEY not in ctx.user_data and ch.LAST_INPUT_STATE_KEY not in ctx.user_data
    assert ch.DRAFT_KEY not in ctx.user_data
    life = _text_input(ctx)
    life.update_entry_and_notes_async.assert_not_awaited()


def test_review_cancel_button_clears_the_pending_input():
    ctx = _draft_ctx(5, **{ch.AWAITING_INPUT_KEY: {"action": "edit_notes", "rec_id": 1}, ch.LAST_INPUT_STATE_KEY: {"action": "edit_notes", "rec_id": 1}})
    token = ctx.user_data[ch.DRAFT_KEY]["token"][:12]
    q = MagicMock(); q.answer = AsyncMock(); q.data = CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, "cancel", token)
    upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=UID))
    with patch.object(ch, "safe_edit_message", new_callable=AsyncMock):
        r = asyncio.run(_unwrap(ch.review_handler)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    assert r == ConversationHandler.END
    assert ch.DRAFT_KEY not in ctx.user_data
    assert ch.AWAITING_INPUT_KEY not in ctx.user_data and ch.LAST_INPUT_STATE_KEY not in ctx.user_data


def test_management_cancel_conversation_clears_last_input_state():
    ctx = _mgmt_ctx()
    upd, _ = _upd("/cancel")
    ctx.bot = MagicMock(); ctx.bot.edit_message_text = AsyncMock()
    asyncio.run(ch.cancel_management_conversation(upd, ctx))
    assert ch.LAST_INPUT_STATE_KEY not in ctx.user_data and ch.AWAITING_INPUT_KEY not in ctx.user_data


def test_cancel_removes_only_the_input_keys_no_sweep():
    ctx = _mgmt_ctx()
    ctx.user_data["unrelated_key"] = "keep"
    upd, _ = _upd("/cancel")
    asyncio.run(ch.cancel_creation_handler(upd, ctx))
    assert ctx.user_data == {"unrelated_key": "keep"}


# ---- active-conversation gate: a plain reply to a LIVE review card still adds notes; an orphan does not ----
def test_plain_reply_during_a_live_creation_conversation_still_adds_notes():
    conv = _creation_conv(_live_app())
    for state in (ch.AWAITING_REVIEW, ch.AWAITING_NOTES):
        conv._conversations[(UID, UID)] = state
        try:
            ctx = _draft_ctx(5)
            upd, _ = _upd("reply note")
            with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
                _standalone(upd, ctx)
            assert ctx.user_data[ch.DRAFT_KEY]["notes"] == "reply note", state
            card.assert_awaited_once()
        finally:
            conv._conversations.pop((UID, UID), None)


def test_live_conversation_but_expired_activity_is_timed_out_not_written():
    conv = _creation_conv(_live_app())
    conv._conversations[(UID, UID)] = ch.AWAITING_REVIEW
    try:
        ctx = _draft_ctx(ch.CONVERSATION_TIMEOUT_CREATION + 60)
        upd, msg = _upd("late note")
        with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
            _standalone(upd, ctx)
        card.assert_not_awaited()
        assert ch.DRAFT_KEY not in ctx.user_data
    finally:
        conv._conversations.pop((UID, UID), None)


def test_other_users_live_conversation_does_not_activate_this_users_orphan_draft():
    conv = _creation_conv(_live_app())
    conv._conversations[(UID + 1, UID + 1)] = ch.AWAITING_REVIEW
    try:
        ctx = _draft_ctx(5)
        upd, _ = _upd("x")
        with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
            asyncio.run(ch.standalone_reply_handler(upd, ctx))
        card.assert_not_awaited()
        assert ctx.user_data[ch.DRAFT_KEY]["notes"] == "orig"
    finally:
        conv._conversations.pop((UID + 1, UID + 1), None)


def test_lookup_failure_fails_closed():
    ctx = _draft_ctx(5)
    ctx.application = SimpleNamespace(handlers=None)  # raises inside the lookup
    upd, _ = _upd("x")
    with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
        asyncio.run(ch.standalone_reply_handler(upd, ctx))
    card.assert_not_awaited()


# ---- reply-path contract: a Telegram "reply" to the edit prompt goes group 0 (master) THEN group 2 (handle_text_input) ----
def _reply_path(ctx, text="new notes"):
    """Group 0 reply handler first, then the group-2 text input, as PTB runs one handler per group for one update."""
    life = MagicMock(); life.update_entry_and_notes_async = AsyncMock()
    upd, msg = _upd(text)
    real = ch.master_reply_handler
    async def via(update, context):
        return await _unwrap(real)(update, context, MagicMock(), SimpleNamespace(id=1, user_type=None))
    async def both():
        with patch.object(ch, "master_reply_handler", via):
            await ch.standalone_reply_handler(upd, ctx)
        with patch.object(mh, "get_service", return_value=life):
            try:
                await mh.PortfolioController.handle_text_input(upd, ctx, MagicMock(), SimpleNamespace(telegram_user_id=UID))
            except Exception:
                pass
    asyncio.run(both())
    return life


def test_reply_to_the_edit_prompt_still_stages_through_the_group2_fallback():
    state = {"action": "edit_notes", "rec_id": 4242, "chat_id": 1, "message_id": 2, "ts": time.time()}
    ctx = SimpleNamespace(user_data={ch.AWAITING_INPUT_KEY: dict(state), ch.LAST_INPUT_STATE_KEY: dict(state)},
                          application=_live_app(), bot=SimpleNamespace(username="b"))
    life = _reply_path(ctx)
    # Group-2 fallback still reaches the edit prompt, but package D
    # stages for confirmation instead of writing directly.
    life.update_entry_and_notes_async.assert_not_awaited()
    staged = ctx.user_data[ch.LAST_INPUT_STATE_KEY]
    assert staged["rec_id"] == 4242
    assert staged["pending"] == {"kind": "notes", "value": "new notes"}
    assert staged.get("edit_token")


def test_management_timeout_cleanup_keeps_last_input_state_for_the_reply_path():
    ctx = SimpleNamespace(user_data={ch.AWAITING_INPUT_KEY: {"a": 1}, ch.LAST_INPUT_STATE_KEY: {"b": 2}})
    ch.clean_management_state(ctx)
    assert ch.AWAITING_INPUT_KEY not in ctx.user_data and ctx.user_data[ch.LAST_INPUT_STATE_KEY] == {"b": 2}


# ---- differing chat/user ids, PTB contract, startup reset ----
CHAT = 555000111


def _upd_chat(text="x"):
    upd, msg = _upd(text)
    upd.effective_chat = SimpleNamespace(id=CHAT)
    return upd, msg


def test_gate_uses_the_chat_and_user_key_when_the_ids_differ():
    conv = _creation_conv(_live_app())
    # live conversation stored under the real (chat, user) key
    conv._conversations[(CHAT, UID)] = ch.AWAITING_REVIEW
    try:
        ctx = _draft_ctx(5)
        upd, _ = _upd_chat("note")
        with patch.object(ch, "show_review_card", new_callable=AsyncMock):
            _standalone(upd, ctx)
        assert ctx.user_data[ch.DRAFT_KEY]["notes"] == "note"
    finally:
        conv._conversations.pop((CHAT, UID), None)
    # a state stored under (user, user) or (chat, chat) must NOT activate it
    for wrong in ((UID, UID), (CHAT, CHAT)):
        conv._conversations[wrong] = ch.AWAITING_REVIEW
        try:
            ctx = _draft_ctx(5)
            upd, _ = _upd_chat("note")
            with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
                _standalone(upd, ctx)
            card.assert_not_awaited()
            assert ctx.user_data[ch.DRAFT_KEY]["notes"] == "orig"
        finally:
            conv._conversations.pop(wrong, None)


def test_ptb_contract_the_gate_depends_on():
    """Upgrade contract: the gate reads ConversationHandler._conversations keyed by _get_key(update).
    If PTB is upgraded, this test must be re-read before the gate is trusted."""
    import telegram
    assert telegram.__version__ == "21.4"  # requirements.txt pins python-telegram-bot==21.4
    conv = _creation_conv(_live_app())
    assert isinstance(conv._conversations, dict)
    upd, _ = _upd_chat()
    from telegram import Update
    real = SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), effective_user=SimpleNamespace(id=UID))
    assert conv._get_key(real) == (CHAT, UID)
    assert conv.per_chat and conv.per_user and not conv.per_message


def test_requirements_pin_matches_the_tested_ptb_version():
    import pathlib
    req = (pathlib.Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
    assert "python-telegram-bot[persistence,job-queue]==21.4" in req


def test_startup_deletes_the_persisted_conversation_states_before_the_app_is_built():
    import inspect
    from capitalguard.interfaces.api import main as api_main
    src = inspect.getsource(api_main)
    delete = src.index("await persistence.clear_conversations()")
    build = src.index("bootstrap_app(persistence=persistence)")
    assert delete < build
    # and that key is the one RedisPersistence loads conversation states from
    class R:
        def __init__(self): self.h = {}
        def hset(self, n, k, v): self.h.setdefault(n, {})[k] = v
        def hgetall(self, n): return dict(self.h.get(n, {}))
        def hget(self, n, k): return self.h.get(n, {}).get(k)
        def hdel(self, n, k): self.h.get(n, {}).pop(k, None)
        def delete(self, n): self.h.pop(n, None)
        def get(self, k): return None
        def set(self, k, v): pass
    r = R()
    p = api_main.RedisPersistence(r)
    asyncio.run(p.update_conversation("recommendation_creation", (CHAT, UID), ch.AWAITING_REVIEW))
    assert asyncio.run(p.get_conversations("recommendation_creation")) == {(CHAT, UID): ch.AWAITING_REVIEW}
    asyncio.run(p.clear_conversations())
    assert asyncio.run(p.get_conversations("recommendation_creation")) == {}
