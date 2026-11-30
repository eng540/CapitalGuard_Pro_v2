import asyncio

import pytest
from telegram import Bot, Update, User
from telegram.ext import (
    Application, ApplicationBuilder, CommandHandler, ConversationHandler, MessageHandler, filters,
)

from capitalguard.interfaces.telegram import unrecognized_text as ut
from capitalguard.interfaces.telegram.session import KEY_AWAITING_INPUT


class FakeBot(Bot):
    def __init__(self):
        super().__init__("123:ABC")
        self._out = []
        self._bot_user = User(id=1, first_name="bot", is_bot=True, username="b")
        self._initialized = True

    async def send_message(self, chat_id, text, *a, **k):  # noqa: D401
        self._out.append(text)

    async def get_me(self, *a, **k):
        return self._bot_user


def _build():
    bot = FakeBot()
    app = ApplicationBuilder().bot(bot).build()
    app._initialized = True
    seen = []

    async def start_new(update, context):
        await update.message.reply_text("send price")
        return 1

    async def got_price(update, context):
        await update.message.reply_text("saved")
        return ConversationHandler.END

    conv = ConversationHandler(
        entry_points=[CommandHandler("new", start_new)],
        states={1: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_price)]},
        fallbacks=[],
    )
    app.add_handler(conv, group=0)
    ut.register_unrecognized_text_handler(app)
    return app, bot


_uid = [100]


def _update(app, text, forwarded=False):
    _uid[0] += 1
    msg = {"message_id": _uid[0], "date": 1700000000, "chat": {"id": 5, "type": "private"},
           "from": {"id": 5, "is_bot": False, "first_name": "u"}, "text": text}
    if text.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if forwarded:
        msg["forward_origin"] = {"type": "hidden_user", "date": 1700000000, "sender_user_name": "x"}
    return Update.de_json({"update_id": _uid[0], "message": msg}, app.bot)


def _run(app, *updates):
    async def go():
        for u in updates:
            await app.process_update(u)
    asyncio.run(go())


def test_plain_text_with_no_flow_gets_one_hint():
    app, bot = _build()
    _run(app, _update(app, "BTC long 70000"))
    assert bot._out == [ut.HINT_TEXT]


def test_new_signal_flow_untouched():
    app, bot = _build()
    _run(app, _update(app, "/new"), _update(app, "69158"))
    assert bot._out == ["send price", "saved"]


def test_text_after_flow_ended_still_gets_hint_once():
    app, bot = _build()
    _run(app, _update(app, "/new"), _update(app, "69158"), _update(app, "hello"))
    assert bot._out == ["send price", "saved", ut.HINT_TEXT]


def test_management_prompt_pending_gets_no_hint():
    app, bot = _build()
    app.user_data[5][KEY_AWAITING_INPUT] = {"action": "edit_sl", "rec_id": 1}
    _run(app, _update(app, "69000"))
    assert bot._out == []


def test_forward_and_command_get_no_hint():
    app, bot = _build()
    _run(app, _update(app, "BTC long", forwarded=True), _update(app, "/unknowncmd"))
    assert bot._out == []


def test_snapshot_failure_means_silent():
    app, bot = _build()

    class Boom:
        def check_update(self, update):
            raise RuntimeError("x")

    app.handlers[0].insert(0, Boom())
    _run(app, _update(app, "hello"))
    assert bot._out == []


def test_registered_last_in_the_real_app_without_changing_other_groups():
    from capitalguard.interfaces.telegram.handlers import register_all_handlers

    def groups(extra):
        bot = FakeBot()
        app = ApplicationBuilder().bot(bot).build()
        if extra:
            register_all_handlers(app)
        return {g: len(h) for g, h in app.handlers.items()}

    real = groups(True)
    assert real.get(-1) == 1 and real.get(3) == 1
    assert max(g for g in real) == 3 and min(g for g in real) == -1
    assert real.get(2) == 1 and real.get(0, 0) > 5 and real.get(1, 0) >= 2


def test_real_handlers_plain_text_is_unowned_but_flow_entries_are_owned():
    from capitalguard.interfaces.telegram.handlers import register_all_handlers

    app = ApplicationBuilder().bot(FakeBot()).build()
    register_all_handlers(app)
    assert ut.would_be_handled(app, _update(app, "BTC long 70000")) is False
    assert ut.would_be_handled(app, _update(app, "/myportfolio")) is True
    assert ut.would_be_handled(app, _update(app, "BTC long 70000", forwarded=True)) is True


def test_typed_trade_text_goes_to_the_same_reader_as_forwards_and_gets_no_hint(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    calls = []

    async def reader(update, context):
        calls.append(update.message.text)

    monkeypatch.setattr(h, "direct_historical_forward_handler", reader)
    app, bot = _build()
    for t in ("BTCUSDT LONG 60000 59500 60500 61000", "#BTC LONG entry 60k-60.5k stop 59k targets 61k 62k", "ETH short 3000 stop 3100 tp 2900 2800"):
        _run(app, _update(app, t))
    assert len(calls) == 3 and bot._out == []


def test_typed_chat_without_numbers_still_gets_the_hint_and_never_the_reader(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    calls = []

    async def reader(update, context):
        calls.append(1)

    monkeypatch.setattr(h, "direct_historical_forward_handler", reader)
    app, bot = _build()
    _run(app, _update(app, "صباح الخير يا شباب"), _update(app, "BTC 60000 maybe?"))
    assert calls == [] and bot._out == [ut.HINT_TEXT, ut.HINT_TEXT]
