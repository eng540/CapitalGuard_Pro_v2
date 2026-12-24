"""Telegram replies must not echo raw user tokens / builtin exception text."""
import types

import pytest

SECRET = "s3cr3t-tg-echo-DO-NOT-LEAK-91ab"


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_html(self, text, **k):
        self.sent.append(text)

    async def reply_text(self, text, **k):
        self.sent.append(text)


@pytest.mark.asyncio
async def test_compare_analyst_bad_days_token_not_echoed():
    from capitalguard.interfaces.telegram import commands as c

    msg = _Msg()
    update = types.SimpleNamespace(message=msg)
    context = types.SimpleNamespace(args=["AN-000001", f"days={SECRET}"])

    class _Repo:
        def __init__(self, s):
            pass

        def find_analyst_by_identity(self, ident):
            return types.SimpleNamespace(id=1)

    orig = c.UserRepository
    c.UserRepository = _Repo
    try:
        await _unwrap(c.compare_analyst_cmd)(update, context, db_session=None, db_user=None)
    finally:
        c.UserRepository = orig
    assert msg.sent and all(SECRET not in t for t in msg.sent)
    assert "رقم أيام" in msg.sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [TypeError(SECRET), __import__("decimal").InvalidOperation(SECRET)])
async def test_prices_handler_builtin_errors_are_fixed_text(monkeypatch, exc):
    from capitalguard.interfaces.telegram import conversation_handlers as ch

    async def no_timeout(*a, **k):
        return False

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(ch, "handle_timeout", no_timeout)
    monkeypatch.setattr(ch, "update_creation_activity", lambda c: None)
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(_validate_recommendation_data=boom))
    monkeypatch.setattr(ch, "parse_number", lambda t: 1)
    monkeypatch.setattr(ch, "parse_targets_list", lambda t: [{"price": 1, "close_percent": 100}])
    msg = _Msg()
    msg.text = f"{SECRET} {SECRET} {SECRET}"
    update = types.SimpleNamespace(message=msg)
    context = types.SimpleNamespace(user_data={ch.DRAFT_KEY: {"order_type": "LIMIT", "side": "LONG", "asset": "X"}})
    state = await _unwrap(ch.prices_handler)(update, context)
    assert state == ch.AWAITING_PRICES
    assert msg.sent and all(SECRET not in t for t in msg.sent)


@pytest.mark.asyncio
async def test_forged_edit_field_not_echoed(monkeypatch):
    from capitalguard.interfaces.telegram import forward_parsing_handler as fh

    class _M(_Msg):
        text = "123"

        async def delete(self):
            return None

    sent = []

    async def fake_edit(bot, chat_id, mid, text=None, **k):
        sent.append(text)

    monkeypatch.setattr(fh, "smart_safe_edit", fake_edit)
    msg = _M()
    update = types.SimpleNamespace(
        message=msg, effective_user=types.SimpleNamespace(id=1), effective_chat=types.SimpleNamespace(id=2))
    context = types.SimpleNamespace(bot=None, user_data={
        fh.EDITING_FIELD_KEY: f"<b>{SECRET}</b>",
        fh.CURRENT_EDIT_DATA_KEY: {"asset": "X"},
        fh.ORIGINAL_MESSAGE_ID_KEY: 5,
        fh.FORWARD_AUDIT_DATA_KEY: {"channel_info": {}},
    })
    await _unwrap(fh.correction_value_handler)(update, context, db_session=None, db_user=None)
    assert sent and all(SECRET.lower() not in (t or "").lower() for t in sent)
    # only the two static <b> tags of the card itself (title and field label); no forged markup
    assert all((t or "").lower().count("<b>") == 2 and "<b><b>" not in (t or "").lower() for t in sent)
    assert "Invalid Input" in sent[0] and "<b>this field</b>" in sent[0]


@pytest.mark.asyncio
async def test_known_field_label_is_static(monkeypatch):
    from capitalguard.interfaces.telegram import forward_parsing_handler as fh

    class _M(_Msg):
        text = "not-a-price"

        async def delete(self):
            return None

    sent = []

    async def fake_edit(bot, chat_id, mid, text=None, **k):
        sent.append(text)

    monkeypatch.setattr(fh, "smart_safe_edit", fake_edit)
    update = types.SimpleNamespace(
        message=_M(), effective_user=types.SimpleNamespace(id=1), effective_chat=types.SimpleNamespace(id=2))
    context = types.SimpleNamespace(bot=None, user_data={
        fh.EDITING_FIELD_KEY: "stop_loss",
        fh.CURRENT_EDIT_DATA_KEY: {"asset": "X"},
        fh.ORIGINAL_MESSAGE_ID_KEY: 5,
        fh.FORWARD_AUDIT_DATA_KEY: {"channel_info": {}},
    })
    await _unwrap(fh.correction_value_handler)(update, context, db_session=None, db_user=None)
    assert "Stop Loss" in sent[0]
