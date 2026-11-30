"""Golden rule contract (vision doc 2, ~p59-60): trader financial reports are
computed ONLY from Activated trades; Watchlist is monitoring reference, never
measurement. These tests pin the query contract of PerformanceRepository with
a poisoned seed matrix; no behavior is changed by this file.
"""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WatchedChannel
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import UserRepository


def _user(db_session, telegram_id):
    user = UserRepository(db_session).find_or_create(telegram_id=telegram_id, first_name="Trader")
    user.is_active = True
    return user


def _trade(db_session, user, *, status, pnl=None, activated_at=None, asset="BTCUSDT", channel=None):
    trade = UserTrade(
        user_id=user.id,
        asset=asset,
        side="LONG",
        entry=Decimal("100"),
        stop_loss=Decimal("95"),
        targets=[{"price": "105", "close_percent": 100.0}],
        status=status,
        pnl_percentage=pnl,
        activated_at=activated_at,
        watched_channel_id=channel.id if channel else None,
    )
    db_session.add(trade)
    return trade


@pytest.fixture
def seed_matrix(db_session):
    now = datetime.now(timezone.utc)
    user = _user(db_session, 77701)
    other = _user(db_session, 77702)
    chan = WatchedChannel(user_id=user.id, telegram_channel_id=555001, channel_title="Chan A", is_active=True)
    db_session.add(chan)
    db_session.flush()
    # 1. POISON: watchlist row carrying a pnl value; must never be measured.
    _trade(db_session, user, status=UserTradeStatusEnum.WATCHLIST, pnl=Decimal("-99.99"), channel=chan)
    # 2. Closed but never activated: excluded from the activated summary.
    _trade(db_session, user, status=UserTradeStatusEnum.CLOSED, pnl=Decimal("50"), channel=chan)
    # 3. Activated then closed with pnl: the only measured row.
    _trade(db_session, user, status=UserTradeStatusEnum.CLOSED, pnl=Decimal("10"), activated_at=now, channel=chan)
    # 4. Activated then closed with NULL pnl: funnel-visible, not in the summary.
    _trade(db_session, user, status=UserTradeStatusEnum.CLOSED, pnl=None, activated_at=now)
    # 5. Open activated CARRYING a live pnl value: poison for any query that
    # forgets the CLOSED condition; funnel-visible, never in closed reports.
    _trade(db_session, user, status=UserTradeStatusEnum.ACTIVATED, pnl=Decimal("7"), activated_at=now, channel=chan)
    # Cross-user poison: must not leak into our user's numbers.
    _trade(db_session, other, status=UserTradeStatusEnum.CLOSED, pnl=Decimal("1000"), activated_at=now)
    db_session.commit()
    return user, other, chan


def test_activated_summary_excludes_watchlist_and_unactivated(seed_matrix, db_session):
    user, other, _ = seed_matrix
    summary = PerformanceRepository(db_session).get_activated_portfolio_summary(user.id)
    assert summary["total_trades"] == 1
    assert summary["winning_trades"] == 1
    assert Decimal(summary["aggregate_score"]) == Decimal("10")
    assert Decimal(summary["total_profit"]) == Decimal("10")
    assert Decimal(summary["total_loss"]) == Decimal("0")


def test_funnel_counts_lifecycle_without_measuring_watchlist(seed_matrix, db_session):
    user, _, _ = seed_matrix
    funnel = PerformanceRepository(db_session).get_trader_funnel_metrics(user.id)
    assert funnel["total_logged"] == 5
    assert funnel["activated"] == 3          # rows 3, 4, 5 (activated_at set)
    assert funnel["closed_activated"] == 1   # only row 3 has pnl


def test_cross_user_isolation(seed_matrix, db_session):
    user, other, _ = seed_matrix
    mine = PerformanceRepository(db_session).get_activated_portfolio_summary(user.id)
    theirs = PerformanceRepository(db_session).get_activated_portfolio_summary(other.id)
    assert mine["total_trades"] == 1 and Decimal(mine["aggregate_score"]) == Decimal("10")
    assert theirs["total_trades"] == 1 and Decimal(theirs["aggregate_score"]) == Decimal("1000")


def test_channel_attribution_is_stored_for_future_per_channel_reports(seed_matrix, db_session):
    """Attribution data exists (watched_channel_id on trades). A per-channel
    financial aggregate does NOT exist yet in PerformanceRepository or the
    webapp routers - confirmed gap, recorded in the batch report and docs,
    not asserted here so a future legitimate implementation is not blocked."""
    user, _, chan = seed_matrix
    trades = db_session.query(UserTrade).filter(UserTrade.user_id == user.id).all()
    attributed = [t for t in trades if t.watched_channel_id == chan.id]
    assert len(attributed) == 4


def test_closed_activated_list_query_follows_same_contract(seed_matrix, db_session):
    user, _, _ = seed_matrix
    trades = PerformanceRepository(db_session).get_closed_activated_trades_for_user(user.id)
    assert len(trades) == 1
    assert Decimal(trades[0].pnl_percentage) == Decimal("10")
    assert trades[0].status == UserTradeStatusEnum.CLOSED
    assert trades[0].activated_at is not None
