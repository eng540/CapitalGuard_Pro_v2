"""A text-only command directory does not write any chat menu state."""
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
    user = NS(telegram_user_id=user_id, user_type=role)
    update = NS(message=NS(reply_html=reply), effective_user=NS(id=user_id), effective_chat=NS(type=chat_type))
    await inspect.unwrap(commands.commands_cmd)(update, NS(bot=bot), db_session=None, db_user=user)
    reply.assert_awaited_once()
    assert reply.await_args.kwargs == {}
    rendered = reply.await_args.args[0]
    assert ("/newrec" in rendered) is (role is UserType.ANALYST)
    assert ("/log" in rendered) is (role is UserType.TRADER)
    assert rendered.count("/historical_forward_status") == 1
    assert rendered.count("/historical_forward_start") == 1
    assert rendered.count("/historical_forward_review") == int(owner_actions)
    assert rendered.count("/historical_forward_ingest") == int(owner_actions)
    bot.set_my_commands.assert_not_awaited()
    bot.delete_my_commands.assert_not_awaited()
    bot.send_message.assert_not_awaited()
