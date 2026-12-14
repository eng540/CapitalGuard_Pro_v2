import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch
from capitalguard.interfaces.telegram import commands as c

def _q(user_id, first="M", data="upgrade:request"):
    q = MagicMock(); q.data = data; q.answer = AsyncMock(); q.edit_message_text = AsyncMock(); q.message = NS(text="طلب")
    u = NS(id=user_id, first_name=first, username="m")
    return NS(callback_query=q, effective_user=u), q

def _ctx():
    ctx = MagicMock(); ctx.bot.send_message = AsyncMock(); return ctx

def test_texts_are_arabic_no_english_labels():
    for t in (c.UPGRADE_INFO_AR, c.UPGRADE_SENT_AR, c.UPGRADE_APPROVED_AR, c.UPGRADE_REJECTED_AR, c.UPGRADE_NO_ADMIN_AR):
        assert "Contact support" not in t and "Become an Analyst" not in t
        assert any("\u0600" <= ch <= "\u06ff" for ch in t)

def test_request_notifies_admin_once_then_cooldown():
    c._UPGRADE_REQUESTS.clear()
    with patch.object(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", create=True):
        upd, q = _q(5); ctx = _ctx()
        asyncio.run(c.upgrade_request_callback(upd, ctx))
        assert ctx.bot.send_message.await_count == 1
        assert ctx.bot.send_message.await_args.kwargs["chat_id"] == 999
        q.edit_message_text.assert_awaited_with(c.UPGRADE_SENT_AR)
        upd2, q2 = _q(5); ctx2 = _ctx()
        asyncio.run(c.upgrade_request_callback(upd2, ctx2))
        assert ctx2.bot.send_message.await_count == 0
        q2.edit_message_text.assert_awaited_with(c.UPGRADE_WAIT_AR)

def test_request_without_admin_is_explicit_not_silent():
    c._UPGRADE_REQUESTS.clear()
    with patch.object(c.settings, "TELEGRAM_ADMIN_CHAT_ID", None, create=True):
        upd, q = _q(6); ctx = _ctx()
        asyncio.run(c.upgrade_request_callback(upd, ctx))
        q.edit_message_text.assert_awaited_with(c.UPGRADE_NO_ADMIN_AR)
        assert ctx.bot.send_message.await_count == 0

def test_non_admin_cannot_decide():
    with patch.object(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", create=True):
        upd, q = _q(123, data="upgrade:ok:5"); ctx = _ctx()
        asyncio.run(c.upgrade_decision_callback(upd, ctx))
        q.answer.assert_awaited_with("غير مصرّح", show_alert=True)
        assert ctx.bot.send_message.await_count == 0

def test_admin_reject_notifies_user():
    with patch.object(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", create=True):
        upd, q = _q(999, data="upgrade:no:5"); ctx = _ctx()
        asyncio.run(c.upgrade_decision_callback(upd, ctx))
        assert ctx.bot.send_message.await_args.kwargs["chat_id"] == 5
        assert ctx.bot.send_message.await_args.kwargs["text"] == c.UPGRADE_REJECTED_AR

def test_admin_approve_promotes_and_notifies():
    user = NS(user_type="TRADER")
    repo = MagicMock(); repo.find_by_telegram_id.return_value = user
    scope = MagicMock(); scope.__enter__.return_value = MagicMock(); scope.__exit__.return_value = False
    with patch.object(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999", create=True), \
         patch.object(c.settings, "TELEGRAM_ROLE_MENU_TEST_CHAT_ID", 777), \
         patch.object(c.role_menu, "refresh_display", new_callable=AsyncMock) as refresh, \
         patch("capitalguard.infrastructure.db.uow.session_scope", return_value=scope), \
         patch.object(c, "UserRepository", return_value=repo):
        upd, q = _q(999, data="upgrade:ok:5"); ctx = _ctx()
        asyncio.run(c.upgrade_decision_callback(upd, ctx))
    assert user.user_type == c.UserType.ANALYST.value
    refresh.assert_not_awaited()
    ctx.bot.send_message.assert_awaited_once_with(chat_id=5, text=c.UPGRADE_APPROVED_AR)
