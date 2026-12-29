"""Policy PR slice B: «صفقاتي» — the trader's own trades as a standalone view (/mytrades).
Counts the open personal trades by state (WATCH items and other users' rows never count) and the closed-activated
performance summary; renders the empty state when there is nothing. Real rows, real repository reads, unwrapped handler."""
import asyncio
import inspect
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh


def _mk(s, uid, ref, status, tracking=None, pnl=None):
    s.add(UserTrade(user_id=uid, public_ref=ref, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                    targets=[{"price": "110", "close_percent": 100}], status=status, tracking_kind=tracking,
                    activated_at=datetime.now(timezone.utc) if pnl is not None else None, pnl_percentage=pnl))


def _press(s, u, perf=None):
    upd = MagicMock()
    upd.message.reply_text = AsyncMock()
    real_perf = perf or PerformanceService(PerformanceRepository)
    fn = inspect.unwrap(mh.my_trades_command_entry)
    import capitalguard.interfaces.telegram.management_handlers as m
    orig = m.get_service
    m.get_service = lambda ctx, name, cls: real_perf
    try:
        asyncio.run(fn(upd, MagicMock(), db_session=s, db_user=u))
    finally:
        m.get_service = orig
    return str(upd.message.reply_text.await_args_list)


def test_counts_each_state_and_never_counts_watch_or_other_users(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9101001, user_type=UserType.TRADER, first_name="T")
    _mk(db_session, u.id, "MT-1", UserTradeStatusEnum.PENDING_ACTIVATION)
    _mk(db_session, u.id, "MT-2", UserTradeStatusEnum.PENDING_ACTIVATION)
    _mk(db_session, u.id, "MT-3", UserTradeStatusEnum.ACTIVATED)
    _mk(db_session, u.id, "MT-4", UserTradeStatusEnum.CLOSED, pnl=Decimal("1.5000"))
    _mk(db_session, u.id, "MT-5", UserTradeStatusEnum.CLOSED, pnl=Decimal("-0.5000"))
    _mk(db_session, u.id, "MT-6", UserTradeStatusEnum.WATCHLIST, tracking="WATCH")     # a watch item is not a trade of mine
    _mk(db_session, u.id, "MT-7", UserTradeStatusEnum.CLOSED, tracking="WATCH")        # even a closed one
    other = UserRepository(db_session).find_or_create(telegram_id=9101002, user_type=UserType.TRADER, first_name="O")
    _mk(db_session, other.id, "MT-8", UserTradeStatusEnum.ACTIVATED)
    db_session.flush()
    text = _press(db_session, u)
    assert "بانتظار التفعيل: 2" in text
    assert "مفعّلة: 1" in text
    assert "مغلقة بعد التفعيل: 2" in text and "رابحة 1 / خاسرة 1" in text
    assert "آخر خروج Last Exit: 1.00% (المقام: 2)" in text                                     # 1.5 - 0.5 over the two closed-activated rows
    assert "بانتظار التفعيل: 3" not in text and "مفعّلة: 2" not in text          # the WATCH item and the other user's row


def test_empty_state_when_there_is_nothing(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9101003, user_type=UserType.TRADER, first_name="E")
    text = _press(db_session, u)
    assert "صفقاتي" in text and "لا صفقات بعد" in text


def test_only_closed_still_shows_the_view_not_the_empty_state(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9101004, user_type=UserType.TRADER, first_name="C")
    _mk(db_session, u.id, "MT-9", UserTradeStatusEnum.CLOSED, pnl=Decimal("2.0000"))
    db_session.flush()
    text = _press(db_session, u)
    assert "مغلقة بعد التفعيل: 1" in text and "لا صفقات بعد" not in text


def test_performance_failure_with_no_open_trades_says_unavailable_not_empty(db_session):
    u = UserRepository(db_session).find_or_create(telegram_id=9101005, user_type=UserType.TRADER, first_name="F")

    class BadPerf:
        def get_trader_performance_report(self, s, uid):
            return {"error": "internal"}
    text = _press(db_session, u, perf=BadPerf())
    assert "غير متاحة الآن" in text and "لا صفقات بعد" not in text


def test_personal_zone_plans_only_are_announced_not_denied(db_session):
    # Reviewer HOLD 2026-12-29: a user holding only personal zone plans
    # was told «لا صفقات بعد» — plans are declared by count instead.
    u = UserRepository(db_session).find_or_create(telegram_id=9101006, user_type=UserType.TRADER, first_name="P")
    for ref in ("MT-10", "MT-11"):
        db_session.add(UserTrade(user_id=u.id, public_ref=ref, asset="ETHUSDT", side="LONG",
                                 entry=Decimal("100"), stop_loss=Decimal("95"),
                                 targets=[{"price": "110", "close_percent": 100}],
                                 status=UserTradeStatusEnum.PENDING_ACTIVATION,
                                 entry_plan_terms={"legs": [{"price": "100", "share": 100}]}))
    db_session.flush()
    text = _press(db_session, u)
    assert "خطط منطقة شخصية خارج هذه القائمة: 2" in text
    assert "لا صفقات بعد" not in text
