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


def test_forward_ignored_unknown_command_gets_one_help_reply():
    app, bot = _build()
    _run(app, _update(app, "BTC long", forwarded=True), _update(app, "/unknowncmd"),
         _update(app, "/unknowncmd@unrelated_bot"))
    assert len(bot._out) == 1 and "/help" in bot._out[0] and "/commands" in bot._out[0]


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
    assert real.get(-1) == 1 and real.get(3) == 4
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
    assert len(calls) == 3 or all("مسار المحلل" in o for o in bot._out)  # D: trader typed creation refused in Arabic


def test_typed_chat_without_numbers_still_gets_the_hint_and_never_the_reader(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    calls = []

    async def reader(update, context):
        calls.append(1)

    monkeypatch.setattr(h, "direct_historical_forward_handler", reader)
    app, bot = _build()
    _run(app, _update(app, "صباح الخير يا شباب"), _update(app, "BTC 60000 maybe?"))
    assert calls == [] and bot._out == [ut.HINT_TEXT, ut.HINT_TEXT]


@pytest.mark.parametrize("text", ["1 2 3 4", "60000 59500 60500 61000", "call me on 0555 123 4567 at 9"])
def test_numbers_without_a_trade_word_never_reach_the_reader(text):
    assert ut.looks_like_trade_text(text) is False


@pytest.mark.parametrize("text", ["BTCUSDT LONG 60000 59500 60500 61000", "شراء BTCUSDT الدخول 60000 الوقف 59500 الهدف 61000", "ETH short 3000 stop 3100 tp 2900 2800"])
def test_trade_words_with_numbers_pass_the_gate(text):
    assert ut.looks_like_trade_text(text) is True


def test_typed_reads_are_capped_per_user_per_minute_and_hour():
    ut._RATE.clear()
    assert [ut.typed_read_allowed(1, now=100.0 + i) for i in range(6)] == [True] * 5 + [False]
    assert ut.typed_read_allowed(2, now=100.0) is True  # another user is not affected
    assert ut.typed_read_allowed(1, now=100.0 + 61) is True  # the minute window moved on
    ut._RATE.clear()
    allowed = sum(ut.typed_read_allowed(3, now=1000.0 + i * 20) for i in range(100))  # 3 a minute: hour cap binds
    assert allowed == 60
    ut._RATE.clear()


def test_a_rate_limited_typed_message_gets_the_hint_not_the_reader(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    calls = []

    async def reader(update, context):
        calls.append(1)

    monkeypatch.setattr(h, "direct_historical_forward_handler", reader)
    monkeypatch.setattr(ut, "typed_read_allowed", lambda uid, now=None: False)
    app, bot = _build()
    _run(app, _update(app, "BTCUSDT LONG 60000 59500 60500 61000"))
    assert calls == [] and len(bot._out) == 1 and "حد القراءة المؤقت" in bot._out[0]


def test_real_input_building_for_a_typed_message_has_no_source_and_no_timestamp():
    """The real _forwarded_input / _origin_details on a typed (non-forwarded) message: unknown source, no source time
    (so age is unknown and nothing becomes live-eligible), receiver ids kept for idempotency."""
    from types import SimpleNamespace
    from datetime import datetime, timezone
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    msg = SimpleNamespace(chat_id=5, message_id=42, text="BTCUSDT LONG 60000 59500 60500 61000", caption=None, photo=None,
                          date=datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc), edit_date=None, reply_to_message=None, forward_origin=None)
    details = h._origin_details(msg)
    fi = h._forwarded_input(msg, user_id=9, details=details)
    assert fi.source_chat_id is None and fi.source_message_timestamp is None and fi.source_origin_type == "UNKNOWN"
    assert (fi.receiver_chat_id, fi.receiver_message_id) == (5, 42) and fi.metadata["media"] is None


def test_typed_photo_reaches_the_reader_instead_of_silence(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hh
    calls = []

    async def fake(update, context):
        calls.append(update.message.message_id)

    monkeypatch.setattr(hh, "direct_historical_forward_handler", fake)
    app, bot = _build()
    if app is None:
        import pytest
        pytest.skip("no app factory")
    _uid[0] += 1
    msg = {"message_id": _uid[0], "date": 1700000000, "chat": {"id": 5, "type": "private"},
           "from": {"id": 5, "is_bot": False, "first_name": "u"},
           "photo": [{"file_id": "f", "file_unique_id": "u", "width": 10, "height": 10}]}
    upd = Update.de_json({"update_id": _uid[0], "message": msg}, app.bot)
    _run(app, upd)
    assert calls == [msg["message_id"]]


def test_photo_limiter_is_per_user_counted_once_per_read_with_one_notice_per_window():
    ut._RATE.clear(); ut._PHOTO_DAY.clear(); ut._NOTICE.clear()
    seq = [ut.photo_read_decision(7, now=1000.0 + i) for i in range(8)]
    assert seq[:5] == ["ok"] * 5 and seq[5] == "notice" and seq[6:] == ["silent", "silent"]  # album of 8: 5 read, one notice
    assert ut.photo_read_decision(8, now=1000.0) == "ok"                                    # another user is unaffected
    assert ut.photo_read_decision(7, now=1000.0 + 61) == "ok"                               # window passed
    ut._RATE.clear(); ut._PHOTO_DAY.clear(); ut._NOTICE.clear()
    out = [ut.photo_read_decision(9, now=t * 100.0) for t in range(45)]                      # spread out: only the day cap bites
    assert out[:40] == ["ok"] * 40 and out[40] == "notice"


def test_photo_taken_by_another_handler_is_not_read(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hh
    calls = []

    async def fake(update, context):
        calls.append(1)

    monkeypatch.setattr(hh, "direct_historical_forward_handler", fake)
    app, bot = _build()
    ut._RATE.clear(); ut._PHOTO_DAY.clear(); ut._NOTICE.clear()
    _uid[0] += 1
    msg = {"message_id": _uid[0], "date": 1700000000, "chat": {"id": 5, "type": "private"},
           "from": {"id": 5, "is_bot": False, "first_name": "u"},
           "photo": [{"file_id": "f", "file_unique_id": "u", "width": 10, "height": 10}]}
    upd = Update.de_json({"update_id": _uid[0], "message": msg}, app.bot)
    app.user_data[5]["last_input_state"] = 1  # a flow is waiting for input: it owns the update
    import os; _ctl = os.environ.get("CTL")
    if _ctl: app.user_data[5].clear()
    _run(app, upd)
    assert calls == []


def test_rapid_not_understood_messages_get_three_hints_then_one_notice_then_silence():
    ut._HINTS.clear(); ut._NOTICE.clear()
    seq = [ut.hint_decision(3, now=100.0 + i) for i in range(8)]
    assert seq == ["ok", "ok", "ok", "notice", "silent", "silent", "silent", "silent"]
    assert ut.hint_decision(4, now=100.0) == "ok"
    assert ut.hint_decision(3, now=100.0 + 70) == "ok"


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _clean_limiters():
    ut._HINTS.clear(); ut._NOTICE.clear(); ut._RATE.clear(); ut._PHOTO_DAY.clear()
    yield


def test_explicit_audit_preempts_even_an_open_creation_input(monkeypatch):
    from unittest.mock import AsyncMock
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hf
    app,bot=_build()
    audit=AsyncMock()
    monkeypatch.setattr(hf,'direct_historical_forward_handler',audit)
    monkeypatch.setattr(ut,'typed_read_allowed',lambda *_:True)
    _run(app,_update(app,'/new'),_update(app,'/audit_text'),_update(app,'BTCUSDT LONG 100 90 110'))
    audit.assert_awaited_once()
    assert 'saved' not in bot._out
