"""B14 (F-32 amendment): the management router itself is analyst-gated for the
RECOMMENDATION and EXIT_STRATEGY namespaces; trader-owned POSITION and MGMT hub
callbacks stay active-user paths. The gate matches require_analyst_user (no admin
override) and complements the service-level owner checks already on main."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import capitalguard.interfaces.telegram.management_handlers as mh
from capitalguard.domain.entities import UserType as UserTypeEntity

pytestmark = pytest.mark.asyncio


def _update(cb_data):
    return SimpleNamespace(
        callback_query=SimpleNamespace(data=cb_data, answer=AsyncMock()),
        effective_user=SimpleNamespace(id=123),
        message=None,
    )


def _db_user(user_type):
    return SimpleNamespace(user_type=user_type, telegram_user_id=123, id=1)


ANALYST = _db_user(UserTypeEntity.ANALYST)
TRADER = _db_user(UserTypeEntity.TRADER)


async def test_rec_namespace_blocks_non_analyst():
    update = _update("rec:move_to_be:5")
    with patch.object(mh.PortfolioController, "handle_immediate_action", new=AsyncMock()) as act:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), TRADER)
    update.callback_query.answer.assert_awaited_once()
    assert "إدارة التوصيات للمحلل صاحبها" in update.callback_query.answer.await_args.args[0]
    act.assert_not_called()


async def test_exit_strategy_namespace_blocks_non_analyst():
    update = _update("exit:set_fixed:5")
    with patch.object(mh.PortfolioController, "handle_edit_selection", new=AsyncMock()) as act:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), TRADER)
    update.callback_query.answer.assert_awaited_once()
    act.assert_not_called()


async def test_rec_namespace_allows_analyst():
    update = _update("rec:move_to_be:5")
    with patch.object(mh.PortfolioController, "handle_immediate_action", new=AsyncMock()) as act:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), ANALYST)
    act.assert_awaited_once()
    update.callback_query.answer.assert_not_called()


async def test_position_namespace_not_analyst_gated():
    # Traders manage their own UserTrades through POSITION; ownership is enforced in the service.
    update = _update("pos:show:7")
    with patch.object(mh.PortfolioController, "show_position", new=AsyncMock()) as show:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), TRADER)
    show.assert_awaited_once()
    update.callback_query.answer.assert_not_called()


async def test_mgmt_namespace_not_analyst_gated():
    update = _update("mgmt:hub:1")
    with patch.object(mh.PortfolioController, "show_hub", new=AsyncMock()) as hub:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), TRADER)
    hub.assert_awaited_once()


async def test_rec_namespace_blocks_missing_user():
    update = _update("rec:close_market:5")
    with patch.object(mh.PortfolioController, "handle_immediate_action", new=AsyncMock()) as act:
        await mh.ActionRouter.dispatch(update, MagicMock(), MagicMock(), None)
    update.callback_query.answer.assert_awaited_once()
    act.assert_not_called()
