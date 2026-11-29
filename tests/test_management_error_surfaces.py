import logging
import types

import pytest

from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback

SECRET = "SECRET-dsn-postgres://u:p@h/db"


class _Sub(ValueError):
    pass


def _ctx(state=None):
    return types.SimpleNamespace(user_data={"last_input_state": state} if state else {}, bot=types.SimpleNamespace(username="bot"))


def _lifecycle(exc):
    async def boom(*a, **k):
        raise exc

    return types.SimpleNamespace(update_sl_for_user_async=boom, repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(exc)))


async def _text_input(monkeypatch, exc, caplog):
    replies = []

    async def reply_text(t, **k):
        replies.append(t)

    lc = _lifecycle(exc)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc)
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text="95", reply_text=reply_text))
    ctx = _ctx({"action": mh.ManagementAction.EDIT_SL.value, "rec_id": 1, "chat_id": 1, "message_id": 1})
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_text_input(upd, ctx, None, user)
    return replies


@pytest.mark.asyncio
async def test_text_input_unexpected_error_is_generic_and_logs_type_only(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, RuntimeError(SECRET), caplog)
    assert replies == ["❌ Unexpected error. Please try again."]
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_text_input_validation_value_error_still_shown(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, ValueError("LONG SL must be < Entry."), caplog)
    assert replies == ["❌ Error: LONG SL must be < Entry."]


@pytest.mark.asyncio
async def test_text_input_plain_value_error_with_secret_is_generic(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, ValueError(SECRET), caplog)
    assert replies == ["❌ Unexpected error. Please try again."] and SECRET not in caplog.text


@pytest.mark.parametrize("exc,expected", [
    (ValueError("Trade #12 not found"), "❌ Error: Trade #12 not found"),
    (ValueError("Cannot close. Status is CLOSED"), "❌ Error: Cannot close. Status is CLOSED"),
    (ValueError("Invalid SL: " + SECRET), "❌ Error: Invalid stop loss."),
    (ValueError("Invalid Targets: " + SECRET), "❌ Error: Invalid targets."),
    (ValueError("Cannot move to BE: " + SECRET), "❌ Error: Cannot move stop to breakeven."),
    (ValueError("Trade #12 not found " + SECRET), "❌ Unexpected error. Please try again."),
    (ValueError("Cannot close. Status is " + SECRET), "❌ Unexpected error. Please try again."),
    (ValueError("Access Denied"), "❌ Error: Access Denied"),
])
def test_user_error_text_allowlist(exc, expected):
    out = mh._user_error_text(exc)
    assert out == expected and SECRET not in out


@pytest.mark.asyncio
async def test_text_input_value_error_subclass_is_not_shown(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, _Sub(SECRET), caplog)
    assert replies == ["❌ Unexpected error. Please try again."] and SECRET not in caplog.text


@pytest.mark.asyncio
async def test_immediate_action_unexpected_error_alert_is_generic(monkeypatch, caplog):
    answers = []

    async def answer(text=None, **k):
        answers.append(text)

    lc = types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET))))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc if name == "lifecycle_service" else object())
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse(f"mgmt:{mh.ManagementAction.MOVE_TO_BE.value}:1")
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_immediate_action(upd, _ctx(), None, user, cb)
    assert answers[-1] == "❌ Unexpected error. Please try again."
    assert all(SECRET not in str(a) for a in answers) and SECRET not in caplog.text


@pytest.mark.asyncio
async def test_safe_edit_message_failure_logs_type_only(caplog):
    class Bot:
        async def edit_message_text(self, **k):
            raise RuntimeError(SECRET)

    with caplog.at_level(logging.DEBUG):
        ok = await mh.safe_edit_message(Bot(), 1, 2, "x")
    assert ok is False and SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_partial_close_fixed_error_alert_is_generic(monkeypatch, caplog):
    answers = []

    async def answer(text=None, **k):
        answers.append(text)

    lc = types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET))))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc if name == "lifecycle_service" else object())
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse("mgmt:partial:1:50")
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_partial_close_fixed(upd, _ctx(), None, user, cb)
    assert answers[-1] == "❌ Unexpected error. Please try again."
    assert all(SECRET not in str(a) for a in answers) and SECRET not in caplog.text


def test_value_error_subclass_never_shown_even_with_allowlisted_text():
    assert mh._user_error_text(_Sub("Access Denied")) == "❌ Unexpected error. Please try again."
