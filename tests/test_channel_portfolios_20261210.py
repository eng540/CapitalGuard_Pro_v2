"""W4 retires the old parallel Telegram channel portfolio display."""
import asyncio
import inspect
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WatchedChannel
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh


def _chan(s, uid, tg_id, title):
    ch = WatchedChannel(user_id=uid, telegram_channel_id=tg_id, channel_title=title, is_active=True)
    s.add(ch)
    s.flush()
    return ch


def _mk(s, uid, ref, status, ch=None, tracking=None, pnl=None, activated=None):
    if activated is None:
        activated = pnl is not None
    s.add(UserTrade(user_id=uid, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                    targets=[{"price": "110", "close_percent": 100}], status=status, tracking_kind=tracking,
                    watched_channel_id=ch.id if ch else None,
                    activated_at=datetime.now(timezone.utc) if activated else None, pnl_percentage=pnl))


def _world(s):
    u = UserRepository(s).find_or_create(telegram_id=9201001, user_type=UserType.TRADER, first_name="T")
    c1 = _chan(s, u.id, -100111, "قناة أ")
    c2 = _chan(s, u.id, -100222, "قناة ب")
    _mk(s, u.id, "CP-1", UserTradeStatusEnum.PENDING_ACTIVATION, ch=c1)
    _mk(s, u.id, "CP-2", UserTradeStatusEnum.ACTIVATED, ch=c1)
    _mk(s, u.id, "CP-3", UserTradeStatusEnum.CLOSED, ch=c1, pnl=Decimal("1.5000"))
    _mk(s, u.id, "CP-4", UserTradeStatusEnum.CLOSED, ch=c1, pnl=Decimal("-0.5000"))
    _mk(s, u.id, "CP-5", UserTradeStatusEnum.ACTIVATED, ch=c2)
    _mk(s, u.id, "CP-9", UserTradeStatusEnum.CLOSED, ch=c2, pnl=Decimal("9.0000"), activated=False)  # never activated: never performance
    _mk(s, u.id, "CP-6", UserTradeStatusEnum.ACTIVATED, ch=c1, tracking="WATCH")   # a watch item is never a portfolio trade
    _mk(s, u.id, "CP-7", UserTradeStatusEnum.ACTIVATED)                            # direct input: no channel portfolio
    other = UserRepository(s).find_or_create(telegram_id=9201002, user_type=UserType.TRADER, first_name="O")
    oc = _chan(s, other.id, -100111, "قناة أ")
    _mk(s, other.id, "CP-8", UserTradeStatusEnum.ACTIVATED, ch=oc)
    s.flush()
    return u, c1, c2


def _ctx():
    from capitalguard.application.services.performance_service import PerformanceService
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    ctx = MagicMock()
    ctx.bot_data = {"services": {"performance_service": PerformanceService(PerformanceRepository)}}
    return ctx


def _cb(s, u, data):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    upd = MagicMock()
    upd.callback_query = q
    asyncio.run(mh.on_channel_portfolio_callback(upd, _ctx()))
    return q


def test_retired_command_has_no_registration():
    from capitalguard.interfaces.telegram import commands
    from telegram.ext import CommandHandler

    app = MagicMock()
    commands.register_commands(app)
    installed = {name for call in app.add_handler.call_args_list if isinstance(call.args[0], CommandHandler) for name in call.args[0].commands}
    assert "channelportfolios" not in installed
    assert "mytrades" in installed


def test_old_button_cannot_render_a_parallel_summary(db_session):
    user, channel, _ = _world(db_session)
    query = _cb(db_session, user, f"chpf:{channel.id}")
    query.edit_message_text.assert_not_awaited()
    assert "/mytrades" in str(query.answer.await_args)


def test_retired_command_is_not_advertised():
    from capitalguard.interfaces.telegram.role_menu import Menu, directory, native_commands

    menu = Menu(private=True, active=True, trader=True)
    assert "channelportfolios" not in {command.command for command in native_commands(menu)}
    assert "/channelportfolios" not in directory(menu)
    assert "/mytrades" in directory(menu)


def test_personal_trade_command_still_serves_its_original_scope(db_session):
    user, _, _ = _world(db_session)
    update = MagicMock()
    update.message.reply_text = AsyncMock()
    asyncio.run(inspect.unwrap(mh.my_trades_command_entry)(update, _ctx(), db_session=db_session, db_user=user))
    text = update.message.reply_text.await_args.args[0]
    assert "صفقاتي" in text
    assert "بانتظار التفعيل: 1" in text
    assert "مفعّلة: 3" in text  # includes the direct trade; excludes WATCH and the other user
    assert "مغلقة بعد التفعيل: 2" in text
    assert "قناة أ" not in text and "قناة ب" not in text
