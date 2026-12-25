from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.interfaces.telegram.admin_commands import admin_panel_cmd
from capitalguard.interfaces.telegram.commands import commands_cmd
from capitalguard.interfaces.telegram.ui_texts import _record_identity


@pytest.mark.parametrize(
    ("source_type", "expected_badge", "expected_id"),
    [
        ("DIRECT_INPUT", "سجل صفقاتي", "المرجع غير متاح"),
        ("TRACKED_RECOMMENDATION", "توصية متابَعة", "المرجع غير متاح"),
        ("ANALYST_RECOMMENDATION", "توصية محلل", "المرجع غير متاح"),
    ],
)
def test_record_identity_by_source(source_type, expected_badge, expected_id):
    record = SimpleNamespace(record_id=11, source_type=source_type)

    badge, stable_id = _record_identity(record)

    assert expected_badge in badge
    assert expected_id in stable_id


@pytest.mark.asyncio
async def test_commands_cmd_shows_trader_directory(monkeypatch):
    update = MagicMock()
    update.message.reply_html = AsyncMock()
    trader = SimpleNamespace(user_type=UserType.TRADER, telegram_user_id=101)

    update.effective_chat = SimpleNamespace(type="private", id=101)
    update.effective_user = SimpleNamespace(id=101)
    trader.is_active = True
    monkeypatch.setattr("capitalguard.interfaces.telegram.role_menu.read_committed_account", lambda _: trader)
    # Unwrap UoW and active-user decorators; this test targets rendering only.
    handler = commands_cmd.__wrapped__.__wrapped__
    await handler(update, SimpleNamespace(bot=AsyncMock()), db_session=None, db_user=trader)

    rendered = update.message.reply_html.await_args.args[0]
    assert "<b>المتداول</b>" in rendered
    assert "/log" in rendered
    # Package D directory labels: portfolio/trades, no legacy phrase.
    assert "/myportfolio · محفظتي" in rendered
    assert "/mytrades · صفقاتي" in rendered
    assert "/newrec" not in rendered


@pytest.mark.asyncio
async def test_commands_cmd_shows_analyst_directory(monkeypatch):
    update = MagicMock()
    update.message.reply_html = AsyncMock()
    analyst = SimpleNamespace(user_type=UserType.ANALYST, telegram_user_id=102)

    handler = commands_cmd.__wrapped__.__wrapped__
    update.effective_chat = SimpleNamespace(type="private", id=102)
    update.effective_user = SimpleNamespace(id=102)
    analyst.is_active = True
    monkeypatch.setattr("capitalguard.interfaces.telegram.role_menu.read_committed_account", lambda _: analyst)
    await handler(update, SimpleNamespace(bot=AsyncMock()), db_session=None, db_user=analyst)

    rendered = update.message.reply_html.await_args.args[0]
    assert "<b>المحلل</b>" in rendered
    assert "/newrec" in rendered
    assert "/channels" in rendered


@pytest.mark.asyncio
async def test_admin_panel_lists_operations_for_admin(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "777")
    update = MagicMock()
    update.effective_chat.id = 777
    update.message.reply_html = AsyncMock()

    await admin_panel_cmd(update, None)

    rendered = update.message.reply_html.await_args.args[0]
    assert "/grantaccess" in rendered
    assert "/revokeaccess" in rendered
    assert "/makeanalyst" in rendered
    assert "/backup" in rendered
    assert "تأكيد مزدوج" in rendered


@pytest.mark.asyncio
async def test_admin_panel_is_silent_for_non_admin(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "777")
    update = MagicMock()
    update.effective_chat.id = 778
    update.message.reply_html = AsyncMock()

    await admin_panel_cmd(update, None)

    update.message.reply_html.assert_not_awaited()
