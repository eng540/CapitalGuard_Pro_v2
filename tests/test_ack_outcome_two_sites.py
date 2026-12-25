"""Two callback handlers used to answer the query with an empty ack and then give their ONLY user feedback as a second
answer (show_alert) on the same query: channel_picker_handler ("no channels selected") and user_trade_close_start
("Trade not found or is not active"). Whether Telegram honours a second answerCallbackQuery is NOT established here.

CONTRACT under test (code contract): the empty ack stays the only callback answer; the message is delivered exactly once
as a normal bot message to the callback message's chat (static text, no parse mode); a failed send is swallowed and logged
by exception type only; the handler return value and state (no creation, no stored close state) are unchanged. The tests
keep callback answers and bot messages in SEPARATE streams and use a recipient id that is neither 1 nor round (424242)."""
import inspect
import logging
import time
import types
from unittest.mock import MagicMock

import pytest

from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram.keyboards import CallbackAction, CallbackBuilder, CallbackNamespace

pytestmark = pytest.mark.asyncio

CHAT = 424242
SECRET = "sk-test-SECRET-payload"
NO_CHANNELS = ("⚠️ <b>لم تُختر قنوات بعد</b>\nالسبب: اختيار القنوات فارغ الآن.\n"
               "الخطوة التالية: اختر قناة مفعّلة واحدة على الأقل، أو اربط قناة من /link_channel.")
NOT_ACTIVE = "❌ Trade not found or is not active."


class _Query:
    def __init__(self, data):
        self.data = data
        self.answers = []  # callback answers only
        self.from_user = types.SimpleNamespace(id=1)
        self.message = types.SimpleNamespace(chat_id=CHAT, message_id=9, text_html="card")

    async def answer(self, text=None, show_alert=False, **k):
        self.answers.append((text, bool(show_alert)))


class _Bot:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []  # bot messages that were delivered
        self.chat_ids = []  # every attempted recipient
        self.kwargs = []

    async def send_message(self, chat_id, text, **kw):
        self.chat_ids.append(chat_id)
        self.kwargs.append(kw)
        if self.fail:
            raise RuntimeError(f"model: send failed {SECRET}")
        self.sent.append(text)


def _update(q):
    return types.SimpleNamespace(callback_query=q, effective_user=types.SimpleNamespace(id=1), effective_message=None)


def _ctx(bot, user_data):
    return types.SimpleNamespace(bot=bot, user_data=user_data, application=types.SimpleNamespace(create_task=MagicMock()))


def _raw(fn):
    return inspect.unwrap(fn)


def _assert_single_bot_message(q, bot, text, kwargs=None):
    assert q.answers == [(None, False)]  # only the empty ack, never a second callback answer
    assert bot.sent == [text] and bot.chat_ids == [CHAT]
    # plain outcomes carry no parse mode; the HTML refusal template must
    # declare it, or the user sees literal <b> tags
    assert bot.kwargs == [kwargs or {}]


# ---------------- channel_picker_handler ----------------
TOKEN = "tok123456789abcdef"


def _picker(monkeypatch, selected, bot):
    creation = MagicMock()
    monkeypatch.setattr(ch, "get_service", lambda ctx, name, cls: creation)
    monkeypatch.setattr(ch, "ChannelRepository", lambda s: types.SimpleNamespace(list_by_analyst=lambda *a, **k: []))
    edits = []

    async def fake_edit(query, **kw):
        edits.append(kw)
    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    creation.edits = edits  # records any panel edit; the no-channels path must never edit the panel
    q = _Query(CallbackBuilder.create(CallbackNamespace.RECOMMENDATION, CallbackAction.CONFIRM, TOKEN[:12]))
    ud = {ch.DRAFT_KEY: {"token": TOKEN}, ch.CHANNEL_PICKER_KEY: selected, ch.LAST_ACTIVITY_KEY_CREATION: time.time()}
    return q, _ctx(bot, ud), creation


async def test_picker_no_channels_message_is_one_bot_message_to_the_callback_chat(monkeypatch):
    bot = _Bot()
    q, ctx, creation = _picker(monkeypatch, set(), bot)
    ret = await _raw(ch.channel_picker_handler)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    assert ret == ch.AWAITING_CHANNELS
    _assert_single_bot_message(q, bot, NO_CHANNELS, {"parse_mode": "HTML"})
    assert creation.edits == []
    creation.create_and_publish_recommendation_async.assert_not_called()


async def test_picker_send_failure_is_swallowed_logged_by_type_and_state_unchanged(monkeypatch, caplog):
    bot = _Bot(fail=True)
    q, ctx, creation = _picker(monkeypatch, set(), bot)
    caplog.set_level(logging.DEBUG)
    ret = await _raw(ch.channel_picker_handler)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    assert ret == ch.AWAITING_CHANNELS
    assert q.answers == [(None, False)] and bot.sent == [] and bot.chat_ids == [CHAT]
    assert SECRET not in caplog.text
    assert creation.edits == []  # a failed notice must not be turned into a panel edit by the outer except
    creation.create_and_publish_recommendation_async.assert_not_called()


# ---------------- user_trade_close_start ----------------
class _Position:
    def __init__(self, user_id, status, asset="BTCUSDT"):
        self.user_id = user_id
        self.status = status
        self.asset = asset


def _close_env(monkeypatch, position, bot):
    repo = types.SimpleNamespace(get_user_trade_by_id=lambda s, tid: position)
    monkeypatch.setattr(ch, "get_service", lambda ctx, name, cls: types.SimpleNamespace(repo=repo))
    edits = []

    async def fake_edit(query, **kw):
        edits.append(kw)
    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    q = _Query("pos:cl:trade:77")
    ud = {ch.LAST_ACTIVITY_KEY_MGMT: time.time()}
    return q, _ctx(bot, ud), edits


@pytest.mark.parametrize("position", [
    None,
    _Position(user_id=999, status=ch.UserTradeStatus.ACTIVATED),   # someone else's trade
    _Position(user_id=5, status=ch.UserTradeStatus.CLOSED),        # not active
], ids=["missing", "foreign", "not_active"])
async def test_close_start_refusal_is_one_bot_message_and_stores_nothing(monkeypatch, position):
    bot = _Bot()
    q, ctx, edits = _close_env(monkeypatch, position, bot)
    ret = await _raw(ch.user_trade_close_start)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    assert ret == ch.ConversationHandler.END
    _assert_single_bot_message(q, bot, NOT_ACTIVE)
    assert ch.USER_TRADE_CLOSE_ID_KEY not in ctx.user_data and edits == []


async def test_close_start_refusal_send_failure_is_swallowed_and_state_unchanged(monkeypatch, caplog):
    bot = _Bot(fail=True)
    q, ctx, edits = _close_env(monkeypatch, None, bot)
    caplog.set_level(logging.DEBUG)
    ret = await _raw(ch.user_trade_close_start)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    assert ret == ch.ConversationHandler.END
    assert q.answers == [(None, False)] and bot.sent == [] and bot.chat_ids == [CHAT]
    assert SECRET not in caplog.text and ch.USER_TRADE_CLOSE_ID_KEY not in ctx.user_data


async def test_close_start_valid_trade_sends_no_notice_and_continues(monkeypatch):
    bot = _Bot()
    q, ctx, edits = _close_env(monkeypatch, _Position(user_id=5, status=ch.UserTradeStatus.ACTIVATED), bot)
    ret = await _raw(ch.user_trade_close_start)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    assert ret == ch.AWAIT_USER_TRADE_CLOSE_PRICE
    assert q.answers == [(None, False)] and bot.sent == [] and bot.chat_ids == []
    assert ctx.user_data[ch.USER_TRADE_CLOSE_ID_KEY] == 77 and len(edits) == 1


async def test_picker_with_channels_selected_sends_no_notice(monkeypatch):
    """Positive control: the notice only appears on the empty-selection path."""
    bot = _Bot()
    q, ctx, creation = _picker(monkeypatch, {1}, bot)

    async def fake_create(*a, **k):
        raise RuntimeError("stop here: creation path reached")
    creation.create_and_publish_recommendation_async = fake_create
    try:
        await _raw(ch.channel_picker_handler)(_update(q), ctx, db_session=object(), db_user=types.SimpleNamespace(id=5))
    except Exception:
        pass
    assert bot.sent == [] and bot.chat_ids == []
