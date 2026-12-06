"""B14 (F-74/F-43): admin commands gated by numeric user id in a private chat."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.interfaces.telegram.admin_commands as ac
import capitalguard.interfaces.telegram.historical_forwarding_handler as hfh
from capitalguard.config import settings


def _update(chat_id, user_id, chat_type="private", text_args=None):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )


@pytest.fixture
def admin_id(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "555000", raising=False)
    return 555000


def test_grant_access_rejects_non_admin_chat(admin_id):
    update = _update(chat_id=999, user_id=999)
    context = SimpleNamespace(args=["12345"])
    asyncio.run(ac.grant_access_cmd.__wrapped__(update, context, MagicMock()))
    update.message.reply_text.assert_not_called()


def test_grant_access_admin_proceeds(admin_id):
    update = _update(chat_id=555000, user_id=555000)
    context = SimpleNamespace(args=["12345"])
    session = MagicMock()
    asyncio.run(ac.grant_access_cmd.__wrapped__(update, context, session))
    # Reached the handler body: looked up the target user and reported not found.
    update.message.reply_text.assert_awaited_once()
    assert "User 12345" in update.message.reply_text.await_args.args[0]


def test_make_analyst_and_revoke_reject_non_admin(admin_id):
    for cmd in (ac.make_analyst_cmd, ac.revoke_access_cmd):
        update = _update(chat_id=999, user_id=999)
        asyncio.run(cmd.__wrapped__(update, SimpleNamespace(args=["12345"]), MagicMock()))
        update.message.reply_text.assert_not_called()


def test_admin_private_user_group_chat_never_admin(admin_id):
    # F-43: even if the admin chat id were a group, issuing from inside it grants nothing.
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    assert ac._is_admin_private_user(update) is False


def test_admin_private_user_numeric_id_in_private(admin_id):
    assert ac._is_admin_private_user(_update(chat_id=555000, user_id=555000)) is True
    assert ac._is_admin_private_user(_update(chat_id=555000, user_id=999)) is False


def test_historical_review_rejects_group_admin_chat(admin_id):
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    update.message = SimpleNamespace(reply_text=AsyncMock())
    context = SimpleNamespace(args=["1", "approve"])
    raw = hfh.historical_forward_review_cmd.__wrapped__.__wrapped__
    asyncio.run(raw(update, context, MagicMock(), SimpleNamespace(id=1)))
    assert "restricted to administration" in update.message.reply_text.await_args.args[0]


def test_historical_ingest_rejects_group_admin_chat(admin_id):
    update = _update(chat_id=555000, user_id=555000, chat_type="group")
    raw = hfh.historical_forward_ingest_cmd.__wrapped__.__wrapped__
    asyncio.run(raw(update, SimpleNamespace(args=["1"]), MagicMock(), SimpleNamespace(id=1)))
    assert "restricted to administration" in update.message.reply_text.await_args.args[0]


def test_allowed_admin_only_in_private_chat(admin_id):
    analyst = SimpleNamespace(user_type=hfh.UserType.ANALYST)
    plain = SimpleNamespace(user_type=hfh.UserType.TRADER)
    assert hfh._allowed(None, _update(555000, 555000)) is True
    assert hfh._allowed(None, _update(555000, 555000, chat_type="group")) is False
    assert hfh._allowed(None, _update(555000, 999)) is False
    assert hfh._allowed(analyst, _update(1, 1, chat_type="group")) is True
    assert hfh._allowed(plain, _update(1, 1)) is False


def test_admin_filter_is_private_only():
    """The admin handler filter must include ChatType.PRIVATE and it must reject a group message."""
    import datetime
    from telegram import Chat, Message, Update, User
    from telegram.ext import filters

    parts = []
    stack = [ac.admin_filter]
    while stack:
        f = stack.pop()
        sub = [getattr(f, a, None) for a in ("base_filter", "and_filter")]
        sub = [x for x in sub if x is not None]
        if sub:
            stack.extend(sub)
        else:
            parts.append(f)
    assert any(p is filters.ChatType.PRIVATE for p in parts)

    def upd(chat_type):
        chat = Chat(id=1, type=chat_type)
        msg = Message(1, datetime.datetime.now(datetime.timezone.utc), chat, from_user=User(1, "a", False))
        return Update(1, message=msg)

    assert filters.ChatType.PRIVATE.check_update(upd("private"))
    assert not filters.ChatType.PRIVATE.check_update(upd("group"))


def test_three_commands_use_private_user_helper_not_chat_id(admin_id):
    """Waffar #502 note: pin the wiring. Admin numeric id inside a GROUP chat whose chat id is the
    admin id must be rejected by grant/make_analyst/revoke (a chat-id check would let it through)."""
    for cmd in (ac.grant_access_cmd, ac.make_analyst_cmd, ac.revoke_access_cmd):
        update = _update(chat_id=555000, user_id=555000, chat_type="group")
        asyncio.run(cmd.__wrapped__(update, SimpleNamespace(args=["12345"]), MagicMock()))
        update.message.reply_text.assert_not_called()
