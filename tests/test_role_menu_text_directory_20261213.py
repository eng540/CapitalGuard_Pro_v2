"""Package D command directory: role inventory, owner separated.

The directory is the one inventory behind the native Telegram menu:
restricted commands are hidden from those they do not serve, owner
operations live in their own separated section, evidence-ingest is
never advertised in the directory, and a group chat gets the guide
to the private chat instead of a role directory.
"""
import inspect
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.interfaces.telegram import commands


@pytest.mark.asyncio
@pytest.mark.parametrize("role,user_id,chat_type,owner_actions", [
    (UserType.TRADER, 777, "private", False),
    (UserType.ANALYST, 777, "private", False),
    (UserType.TRADER, 888, "private", True),
    (UserType.ANALYST, 888, "private", True),
    (UserType.ANALYST, 888, "group", False),
])
async def test_owner_actions_use_existing_private_gate_without_persistent_markup(
    monkeypatch, role, user_id, chat_type, owner_actions,
):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "888")
    reply = AsyncMock()
    bot = NS(set_my_commands=AsyncMock(), delete_my_commands=AsyncMock(), send_message=AsyncMock())
    user = NS(telegram_user_id=user_id, user_type=role, is_active=True)
    update = NS(message=NS(reply_html=reply), effective_user=NS(id=user_id),
                effective_chat=NS(type=chat_type, id=user_id))
    await inspect.unwrap(commands.commands_cmd)(update, NS(bot=bot), db_session=None, db_user=user)
    reply.assert_awaited_once()
    rendered = reply.await_args.args[0]
    if chat_type != "private":
        assert "المحادثة الخاصة" in rendered
        assert reply.await_args.kwargs == {}
    else:
        assert "reply_markup" in reply.await_args.kwargs
        assert ("/newrec" in rendered) is (role is UserType.ANALYST)
        # Approved contract: /log (personal trade) serves a trader or the
        # owner — owner-analyst included — never a non-owner analyst.
        # All owner/non-owner cases above are kept.
        assert ("/log" in rendered) is (role is UserType.TRADER or owner_actions)
        assert rendered.count("/historical_forward_status") == 1
        # Historical path is analyst/owner only.
        assert rendered.count("/historical_forward_start") == int(
            role is UserType.ANALYST or owner_actions)
        assert rendered.count("/historical_forward_review") == int(owner_actions)
        # Evidence-ingest stays in the native owner list only.
        assert rendered.count("/historical_forward_ingest") == 0
    bot.set_my_commands.assert_not_awaited()
    bot.delete_my_commands.assert_not_awaited()
    bot.send_message.assert_not_awaited()
