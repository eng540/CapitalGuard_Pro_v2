"""A creation draft that survives in persisted user_data (cancel not yet flushed before a restart) must not be able to publish.

Local only: a dict-backed fake stands in for Redis; the real RedisPersistence codec, handler tables and handlers are used.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Chat, Message, Update, User
from telegram.ext import Application, ConversationHandler

from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: F401  (import order)
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.api.main import RedisPersistence

UID = 9100003


class FakeRedis:
    def __init__(self):
        self.h = {}
        self.k = {}

    def hset(self, name, key, val): self.h.setdefault(name, {})[key] = val
    def hget(self, name, key): return self.h.get(name, {}).get(key)
    def hgetall(self, name): return dict(self.h.get(name, {}))
    def hdel(self, name, key): self.h.get(name, {}).pop(key, None)
    def get(self, key): return self.k.get(key)
    def set(self, key, val): self.k[key] = val
    def delete(self, key): self.k.pop(key, None); self.h.pop(key, None)


def _app():
    app = Application.builder().token("123456:TESTTOKENNOTREAL").build()
    register_all_handlers(app)
    return app


def _stale_user_data(age_s):
    return {
        ch.DRAFT_KEY: {"asset": "BTCUSDT", "side": "LONG", "token": "tok123456789abcdef"},
        ch.CHANNEL_PICKER_KEY: {-1001},
        ch.LAST_ACTIVITY_KEY_CREATION: time.time() - age_s,
    }


def _reply_update():
    u = User(id=UID, first_name="t", is_bot=False)
    chat = Chat(id=UID, type="private")
    import datetime as d
    now = d.datetime.now(d.timezone.utc)
    orig = Message(message_id=1, date=now, chat=chat, from_user=u, text="card")
    m = Message(message_id=2, date=now, chat=chat, from_user=u, text="note", reply_to_message=orig)
    return Update(update_id=3, message=m)


def test_persistence_interval_and_codec_roundtrip_of_a_draft():
    r = FakeRedis()
    p = RedisPersistence(r)
    assert p.update_interval == 60  # default, not overridden by the bot
    data = _stale_user_data(5)
    asyncio.run(p.update_user_data(UID, data))
    back = asyncio.run(p.get_user_data())[UID]
    assert back[ch.DRAFT_KEY]["asset"] == "BTCUSDT" and back[ch.CHANNEL_PICKER_KEY] == {-1001}


def test_cancel_state_written_after_cancel_has_no_draft():
    r = FakeRedis()
    p = RedisPersistence(r)
    data = _stale_user_data(5)
    asyncio.run(p.update_user_data(UID, dict(data)))
    ctx = SimpleNamespace(user_data=data)
    msg = MagicMock(); msg.reply_text = AsyncMock()
    asyncio.run(ch.cancel_creation_handler(SimpleNamespace(message=msg), ctx))
    asyncio.run(p.update_user_data(UID, ctx.user_data))
    assert ch.DRAFT_KEY not in asyncio.run(p.get_user_data())[UID]


def test_refresh_user_data_merges_and_never_deletes_stale_keys():
    # Documents the load-path semantics: a stale persisted key is not removed by a refresh.
    r = FakeRedis()
    p = RedisPersistence(r)
    asyncio.run(p.update_user_data(UID, _stale_user_data(5)))
    live = {}
    asyncio.run(p.refresh_user_data(UID, live))
    assert ch.DRAFT_KEY in live


def test_fresh_entry_points_wipe_a_stale_draft():
    for cmd in ("rec", "editor"):
        ctx = SimpleNamespace(user_data=_stale_user_data(5))
        msg = MagicMock(); msg.text = f"/{cmd}"; msg.reply_html = AsyncMock(); msg.reply_text = AsyncMock()
        upd = SimpleNamespace(message=msg, effective_message=msg, callback_query=None)
        fn = ch.start_text_input_entrypoint
        while hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        asyncio.run(fn(upd, ctx))
        assert ctx.user_data[ch.DRAFT_KEY] == {"input_mode": cmd}
        assert ch.CHANNEL_PICKER_KEY not in ctx.user_data


def test_stale_draft_cannot_reach_create_and_publish_via_any_message_or_callback():
    app = _app()
    conv = next(h for h in app.handlers[0] if isinstance(h, ConversationHandler) and h.name == "recommendation_creation")
    conv._conversations.pop((UID, UID), None)  # startup deletes persisted conversation states
    inner = ch.master_reply_handler
    while hasattr(inner, "__wrapped__"):
        inner = inner.__wrapped__
    for age, expect_card in ((ch.CONVERSATION_TIMEOUT_CREATION + 60, False), (5, True)):
        ctx = SimpleNamespace(user_data=_stale_user_data(age))
        msg = MagicMock(); msg.text = "note"; msg.reply_text = AsyncMock()
        upd = SimpleNamespace(message=msg, callback_query=None, effective_message=msg)
        with patch.object(ch, "show_review_card", new_callable=AsyncMock) as card, \
             patch("capitalguard.application.services.creation_service.CreationService.create_and_publish_recommendation_async", new_callable=AsyncMock) as create:
            asyncio.run(inner(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
        create.assert_not_called()
        assert card.await_count == (1 if expect_card else 0)
        if not expect_card:
            assert ch.DRAFT_KEY not in ctx.user_data  # timeout path cleans the stale draft
