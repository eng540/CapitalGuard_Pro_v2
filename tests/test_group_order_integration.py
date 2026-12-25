"""Real handler-table, group-order integration tests for the edit-prompt and draft-revival paths.

Adapted from an independent reviewer's script (group_order_integration_harness.py, sha256
1dccdb6c6322ec8d249a405bf775ccf3cb0a2606e8b2477ad87ba99222660087, reviewer run on union tree 8dcfba48).
It builds the real handler tables with register_all_handlers, uses real telegram Update/Message objects
so the REPLY/TEXT filters really evaluate, and runs the first matching handler per group in PTB order
(group 0, then group 2). Only the DB decorators are replaced by shims and the lifecycle service is a mock,
so the tests count write calls. This is offline evidence; it is not a live-bot proof.
"""
# NOTE: keep this import first; it avoids a circular import when the handler modules load.
from capitalguard.boot import build_services  # noqa: F401
import asyncio
import datetime
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Chat, Message, Update, User
from telegram.ext import Application, ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.handlers import register_all_handlers

UID = 9100777
CHAT = UID
MASTER_EXPIRED = "⏰ انتهت مدة الجلسة. يرجى البدء من جديد."


def _unwrap(f):
    while hasattr(f, "__wrapped__"):
        f = f.__wrapped__
    return f


def _shim(cb):
    if not hasattr(cb, "__wrapped__"):
        return cb
    inner = _unwrap(cb)

    async def run(update, context):
        return await inner(update, context, MagicMock(),
                           SimpleNamespace(id=1, user_type=None, telegram_user_id=UID, is_active=True))
    return run


class _Env:
    def __init__(self):
        self.app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
        register_all_handlers(self.app)
        for _g, hs in self.app.handlers.items():
            for h in hs:
                if not isinstance(h, ConversationHandler) and hasattr(h, "filters"):
                    h.callback = _shim(h.callback)
        self.ud = {}
        self.life = MagicMock()
        self.life.update_entry_and_notes_async = AsyncMock()
        self.replies = []

    @property
    def writes(self):
        return self.life.update_entry_and_notes_async.await_count

    def _upd(self, text, reply):
        u = User(UID, "t", False)
        c = Chat(CHAT, "private")
        now = datetime.datetime.now(datetime.timezone.utc)
        m = Message(1, now, c, from_user=u, text=text)
        if reply:
            m._unfreeze()
            m.reply_to_message = Message(99, now, c, from_user=User(1, "bot", True), text="prompt")
            m._freeze()
        m.set_bot(self.app.bot)
        return Update(1, message=m)

    def dispatch(self, text, reply=False):
        async def go():
            upd = self._upd(text, reply)
            ctx = SimpleNamespace(user_data=self.ud, application=self.app, bot=SimpleNamespace(username="b"))
            ran = []
            for g in sorted(self.app.handlers):
                for h in self.app.handlers[g]:
                    r = h.check_update(upd)
                    if r in (None, False):
                        continue
                    if isinstance(h, ConversationHandler):
                        ran.append((g, "conv:" + str(h.name)))
                        break
                    with patch.object(mh, "get_service", return_value=self.life), \
                            patch.object(ch, "show_review_card", new_callable=AsyncMock) as card:
                        await h.callback(upd, ctx)
                    ran.append((g, getattr(h.callback, "__name__", "cb"), bool(card.await_count)))
                    break
            return ran

        async def reply_text(msg_self, text, *a, **k):
            self.replies.append(text)

        with patch.object(Message, "reply_text", reply_text), patch.object(Message, "delete", AsyncMock()):
            return asyncio.run(go())

    def confirm_edit(self):
        """Press the staged edit's confirm button through its handler."""
        state = self.ud[ch.AWAITING_INPUT_KEY]
        data = f"mgmt:confirm_edit:{state['rec_id']}:{state['edit_token']}"
        async def go():
            u = User(UID, "t", False); c = Chat(CHAT, "private")
            now = datetime.datetime.now(datetime.timezone.utc)
            m = Message(2, now, c, from_user=User(1, "bot", True), text="confirm")
            m.set_bot(self.app.bot)
            async def edit_message_text(text, **k):
                self.replies.append(text)
            q = SimpleNamespace(data=data, message=m, from_user=u,
                                edit_message_text=edit_message_text,
                                answer=AsyncMock())
            upd = Update(2, callback_query=q)
            ctx = SimpleNamespace(user_data=self.ud, application=self.app,
                                  bot=SimpleNamespace(username="b", edit_message_text=AsyncMock()))
            from capitalguard.interfaces.telegram.schemas import TypedCallback
            with patch.object(mh, "get_service", return_value=self.life):
                await mh.PortfolioController.handle_edit_confirm(
                    upd, ctx, MagicMock(),
                    SimpleNamespace(id=1, telegram_user_id=UID),
                    TypedCallback.parse(data))
        asyncio.run(go())

    def prompt(self, age=0, ts=True, recent_activity=False, rec=4242):
        """State exactly as handle_edit_selection stores it (chat_id/message_id, not original_message_*)."""
        s = {"action": "edit_notes", "rec_id": rec, "chat_id": 1, "message_id": 2}
        if ts:
            s["ts"] = time.time() - age
        self.ud.clear()
        self.ud[ch.AWAITING_INPUT_KEY] = dict(s)
        self.ud[ch.LAST_INPUT_STATE_KEY] = dict(s)
        if recent_activity:  # e.g. the image-parsing flow stamped management activity just now
            self.ud[ch.LAST_ACTIVITY_KEY_MGMT] = time.time()

    def cancel(self):
        async def go():
            u = self._upd("/cancel", False)
            with patch.object(Message, "reply_text", AsyncMock()):
                await ch.cancel_creation_handler(u, SimpleNamespace(user_data=self.ud))
        asyncio.run(go())


@pytest.fixture(scope="module")
def env_mod():
    # standalone_reply_handler calls ch.master_reply_handler by module attribute; swap in the DB-free shim
    # (as the reviewer's harness did) and restore afterwards.
    orig = ch.master_reply_handler
    ch.master_reply_handler = _shim(orig)
    try:
        yield _Env()
    finally:
        ch.master_reply_handler = orig


@pytest.fixture
def env(env_mod):
    env_mod.life.update_entry_and_notes_async.reset_mock()
    env_mod.replies.clear()
    env_mod.ud.clear()
    yield env_mod
    env_mod.ud.clear()


@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("reply", [True, False])
def test_fresh_prompt_exactly_one_write(env, reply, recent):
    env.prompt(5, recent_activity=recent)
    env.dispatch("note", reply=reply)
    # E face: the value is staged behind an explicit confirmation first.
    assert env.writes == 0
    assert any("تأكيد تعديل الملاحظات" in r for r in env.replies)
    env.confirm_edit()
    assert env.writes == 1
    assert any("طُبّق التغيير" in r for r in env.replies)


@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("reply", [True, False])
def test_consumed_prompt_second_text_is_not_written(env, reply, recent):
    env.prompt(5, recent_activity=recent)
    env.dispatch("first", reply=reply)
    assert env.writes == 0
    env.confirm_edit()
    assert env.writes == 1
    env.dispatch("second stray plain")
    assert env.writes == 1, "a consumed prompt must not be applied twice"


@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("reply", [True, False])
@pytest.mark.parametrize("kind", ["expired", "no_ts"])
def test_expired_or_unstamped_prompt_never_writes(env, reply, recent, kind):
    env.prompt(1900 if kind == "expired" else 0, ts=(kind == "expired"), recent_activity=recent)
    env.dispatch("late", reply=reply)
    assert env.writes == 0
    assert mh._INPUT_EXPIRED_TEXT in env.replies
    # with recent management activity group 0 takes its non-expired branch and stays silent
    assert (MASTER_EXPIRED in env.replies) == (reply and not recent)
    assert ch.AWAITING_INPUT_KEY not in env.ud and ch.LAST_INPUT_STATE_KEY not in env.ud


def test_known_duplicate_expired_notice_without_recent_activity(env):
    """Documented, deferred UX noise: group 0 (pre-existing handle_timeout) and group 2 both say 'expired'."""
    env.prompt(1900)
    env.dispatch("late", reply=True)
    assert MASTER_EXPIRED in env.replies and mh._INPUT_EXPIRED_TEXT in env.replies
    assert env.writes == 0


@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("reply", [True, False])
def test_cancelled_prompt_never_writes(env, reply, recent):
    env.prompt(5, recent_activity=recent)
    env.cancel()
    env.dispatch("after cancel", reply=reply)
    assert env.writes == 0


@pytest.mark.parametrize("age", [5, 1860])
def test_orphan_draft_reply_is_not_applied(env, age):
    env.ud[ch.DRAFT_KEY] = {"asset": "BTCUSDT", "token": "t", "notes": "orig"}
    env.ud[ch.LAST_ACTIVITY_KEY_CREATION] = time.time() - age
    ran = env.dispatch("hijack", reply=True)
    assert env.ud[ch.DRAFT_KEY]["notes"] == "orig"
    assert not any(len(r) == 3 and r[2] for r in ran), "no review card may be re-rendered for an orphan"
    assert env.writes == 0


def test_live_review_card_reply_still_sets_notes(env):
    conv = next(h for h in env.app.handlers[0]
                if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")
    conv._conversations[(CHAT, UID)] = ch.AWAITING_REVIEW
    try:
        env.ud[ch.DRAFT_KEY] = {"asset": "BTCUSDT", "token": "t", "notes": "orig"}
        env.ud[ch.LAST_ACTIVITY_KEY_CREATION] = time.time()
        env.dispatch("live reply note", reply=True)
        assert env.ud[ch.DRAFT_KEY]["notes"] == "live reply note"
    finally:
        conv._conversations.pop((CHAT, UID), None)
