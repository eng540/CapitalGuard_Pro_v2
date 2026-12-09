"""Policy PR slice C: «محافظ القنوات» — one portfolio per channel (/channelportfolios + chpf:<id> drill-down).
Personal trades grouped by their watched channel; WATCH items, channel-less (direct) trades and other users' rows
never count. The callback read is scoped to the pressing user. Real rows, real repository reads, unwrapped handlers."""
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


def _mk(s, uid, ref, status, ch=None, tracking=None, pnl=None):
    s.add(UserTrade(user_id=uid, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                    targets=[{"price": "110", "close_percent": 100}], status=status, tracking_kind=tracking,
                    watched_channel_id=ch.id if ch else None,
                    activated_at=datetime.now(timezone.utc) if pnl is not None else None, pnl_percentage=pnl))


def _world(s):
    u = UserRepository(s).find_or_create(telegram_id=9201001, user_type=UserType.TRADER, first_name="T")
    c1 = _chan(s, u.id, -100111, "قناة أ")
    c2 = _chan(s, u.id, -100222, "قناة ب")
    _mk(s, u.id, "CP-1", UserTradeStatusEnum.PENDING_ACTIVATION, ch=c1)
    _mk(s, u.id, "CP-2", UserTradeStatusEnum.ACTIVATED, ch=c1)
    _mk(s, u.id, "CP-3", UserTradeStatusEnum.CLOSED, ch=c1, pnl=Decimal("1.5000"))
    _mk(s, u.id, "CP-4", UserTradeStatusEnum.CLOSED, ch=c1, pnl=Decimal("-0.5000"))
    _mk(s, u.id, "CP-5", UserTradeStatusEnum.ACTIVATED, ch=c2)
    _mk(s, u.id, "CP-6", UserTradeStatusEnum.ACTIVATED, ch=c1, tracking="WATCH")   # a watch item is never a portfolio trade
    _mk(s, u.id, "CP-7", UserTradeStatusEnum.ACTIVATED)                            # direct input: no channel portfolio
    other = UserRepository(s).find_or_create(telegram_id=9201002, user_type=UserType.TRADER, first_name="O")
    oc = _chan(s, other.id, -100111, "قناة أ")
    _mk(s, other.id, "CP-8", UserTradeStatusEnum.ACTIVATED, ch=oc)
    s.flush()
    return u, c1, c2


def _cmd(s, u):
    upd = MagicMock()
    upd.message.reply_text = AsyncMock()
    asyncio.run(inspect.unwrap(mh.channel_portfolios_command_entry)(upd, MagicMock(), db_session=s, db_user=u))
    call = upd.message.reply_text.await_args
    return str(call.args[0]), call.kwargs.get("reply_markup")


def _cb(s, u, data):
    q = MagicMock()
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    upd = MagicMock()
    upd.callback_query = q
    asyncio.run(inspect.unwrap(mh.on_channel_portfolio_callback)(upd, MagicMock(), db_session=s, db_user=u))
    return q


def test_the_list_shows_one_portfolio_per_channel(db_session):
    u, c1, c2 = _world(db_session)
    text, markup = _cmd(db_session, u)
    assert "قناة أ — مفتوحة 2 / مغلقة 2" in text          # pending 1 + activated 1; the WATCH item and direct trade excluded
    assert "قناة ب — مفتوحة 1 / مغلقة 0" in text
    datas = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert datas == [f"chpf:{c1.id}", f"chpf:{c2.id}"]     # one button per channel, sorted by title


def test_the_drill_down_enters_one_channel_portfolio(db_session):
    u, c1, c2 = _world(db_session)
    q = _cb(db_session, u, f"chpf:{c1.id}")
    text = str(q.edit_message_text.await_args.args[0])
    assert "محفظة قناة قناة أ" in text
    assert "بانتظار التفعيل: 1" in text and "مفعّلة: 1" in text
    assert "مغلقة بعد التفعيل: 2 — رابحة 1 / خاسرة 1" in text
    assert "مجموع نسب الصفقات المغلقة: 1.00%" in text


def test_a_channel_with_no_portfolio_for_the_presser_is_refused(db_session):
    u, c1, c2 = _world(db_session)
    other = UserRepository(db_session).find_or_create(telegram_id=9201003, user_type=UserType.TRADER, first_name="X")
    q = _cb(db_session, other, f"chpf:{c1.id}")              # someone else's channel portfolio
    q.edit_message_text.assert_not_awaited()
    assert "لا محفظة لهذه القناة" in str(q.answer.await_args_list)


def test_empty_state_when_there_are_no_channel_trades(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9201004, user_type=UserType.TRADER, first_name="E")
    text, _ = _cmd(db_session, u)
    assert "محافظ القنوات" in text and "لا محافظ قنوات بعد" in text
