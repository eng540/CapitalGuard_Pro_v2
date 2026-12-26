"""Live defects 2026-12-26 (Aden): guided creation KeyError order_type at
prices_handler, and direct /rec + /editor instantly answering
«انتهت مدة الجلسة», while the same methods via the menu worked.

PTB calls persistence.refresh_user_data before EVERY update
(Application.process_update -> context.refresh_data) and only flushes
user_data to the store every update_interval (60s default). The refresh
must therefore never overwrite newer in-memory state with the stored
snapshot; it may only apply external changes to keys the local process
has not touched since the snapshot it last wrote/read.

Local only: a dict-backed fake stands in for Redis; the real
RedisPersistence codec and the real creation handlers are used.
Prices are the live sample named in the defect report: BTCUSDT
49,388.40 Binance USD-M Futures, 2026-12-26 19:22:37 Aden.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.api.main import RedisPersistence

UID = 9100026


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


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _message(text):
    msg = MagicMock()
    msg.text = text
    msg.reply_text = AsyncMock()
    msg.reply_html = AsyncMock()
    return msg


def test_guided_order_type_survives_refresh_and_prices_step_accepts_weighted():
    async def run():
        store = RedisPersistence(FakeRedis())
        # Last 60s flush: guided draft after asset/side steps, before type.
        flushed = {
            ch.DRAFT_KEY: {"asset": "BTCUSDT", "side": "LONG", "market": "Futures"},
            ch.LAST_ACTIVITY_KEY_CREATION: time.time() - 30,
        }
        await store.update_user_data(UID, flushed)
        local = (await store.get_user_data())[UID]
        # type_handler (callback update) sets order_type in memory only;
        # the next flush is up to 60s away.
        local[ch.DRAFT_KEY]["order_type"] = "LIMIT"
        local[ch.LAST_ACTIVITY_KEY_CREATION] = time.time()
        # PTB refreshes from the store before the prices text update.
        await store.refresh_user_data(UID, local)
        assert local[ch.DRAFT_KEY].get("order_type") == "LIMIT"

        ctx = SimpleNamespace(user_data=local)
        msg = _message("49250@40+48950@35+48650@25 47750 50400@50 51700@50")
        upd = SimpleNamespace(message=msg, callback_query=None, effective_message=msg)
        fake_creation = MagicMock()
        with patch.object(ch, "get_service", return_value=fake_creation), \
             patch.object(ch, "_editable_method_preview",
                          new=AsyncMock(return_value=ConversationHandler.END)):
            state = await ch.prices_handler(upd, ctx)
        assert state == ConversationHandler.END
        assert local[ch.DRAFT_KEY]["stop_loss"] is not None
        assert local[ch.DRAFT_KEY]["targets"]
        msg.reply_text.assert_not_awaited()  # no error reply at all

    asyncio.run(run())


def test_direct_rec_session_survives_refresh_and_accepts_input():
    async def run():
        store = RedisPersistence(FakeRedis())
        # Stored snapshot from an earlier, long-finished session.
        await store.update_user_data(UID, {
            ch.DRAFT_KEY: {"asset": "ETHUSDT", "side": "SHORT"},
            ch.LAST_ACTIVITY_KEY_CREATION: time.time() - 3600,
        })
        local = (await store.get_user_data())[UID]
        ctx = SimpleNamespace(user_data=local)
        msg = _message("/rec")
        upd = SimpleNamespace(message=msg, callback_query=None, effective_message=msg)
        await _unwrap(ch.start_text_input_entrypoint)(upd, ctx)
        prompt = msg.reply_html.await_args.args[0]
        assert "قريب من السوق" not in prompt  # example must not claim market proximity
        assert "توضيحية" in prompt

        # PTB refresh before the user's input text update.
        await store.refresh_user_data(UID, local)
        assert time.time() - local[ch.LAST_ACTIVITY_KEY_CREATION] < 60
        assert local[ch.DRAFT_KEY] == {"input_mode": "rec"}

        msg2 = _message("BTCUSDT LONG 49250 47750 50400@50 51700@50")
        upd2 = SimpleNamespace(message=msg2, callback_query=None, effective_message=msg2)
        with patch.object(ch, "_editable_method_preview",
                          new=AsyncMock(return_value=ConversationHandler.END)):
            state = await ch.received_text_input(upd2, ctx)
        assert state == ConversationHandler.END
        for call in msg2.reply_text.await_args_list:
            assert "انتهت مدة الجلسة" not in str(call)

    asyncio.run(run())


def test_refresh_still_applies_external_changes_and_never_resurrects_popped_keys():
    async def run():
        store = RedisPersistence(FakeRedis())
        await store.update_user_data(UID, {"a": 1, ch.DRAFT_KEY: {"asset": "BTCUSDT"}})
        local = (await store.get_user_data())[UID]
        # Local process ends the creation session (pops the draft) while an
        # external writer changes an untouched key in the store.
        local.pop(ch.DRAFT_KEY)
        external = RedisPersistence(store.redis_client)
        await external.update_user_data(UID, {"a": 2, ch.DRAFT_KEY: {"asset": "BTCUSDT"}})
        await store.refresh_user_data(UID, local)
        assert local["a"] == 2  # external change to untouched key applied
        assert ch.DRAFT_KEY not in local  # local deletion not resurrected

    asyncio.run(run())


def test_prices_step_with_incomplete_draft_answers_arabic_not_keyerror():
    async def run():
        local = {
            ch.DRAFT_KEY: {"asset": "BTCUSDT", "side": "LONG", "market": "Futures"},
            ch.LAST_ACTIVITY_KEY_CREATION: time.time(),
        }
        ctx = SimpleNamespace(user_data=local)
        msg = _message("49250@40+48950@35+48650@25 47750 50400@50 51700@50")
        upd = SimpleNamespace(message=msg, callback_query=None, effective_message=msg)
        state = await ch.prices_handler(upd, ctx)
        assert state == ConversationHandler.END
        assert ch.DRAFT_KEY not in local
        assert "غير مكتملة" in msg.reply_text.await_args.args[0]

    asyncio.run(run())
