"""M3 gate (c): once WATCH rows exist, every portfolio / history / performance / count read must leave them out, and a
CANCELLED row of WATCH origin (the final state of #593) in particular. Each read is called for real. Two kinds of WATCH row
are planted per read: the real final state (CANCELLED) and a probe that matches every OTHER filter of that read
(live status, or CLOSED with activated_at and pnl), so the is_personal gate is what the test pins, not the status filter."""
from decimal import Decimal as D
from datetime import datetime, timezone

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from capitalguard.interfaces.api.routers import webapp
from capitalguard.infrastructure.db.models.watched_channel import WatchedChannel

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.application.services.trade_service import TradeService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

NOW = datetime.now(timezone.utc)


def _row(user, asset, kind, status, closed=False):
    return UserTrade(user_id=user.id, asset=asset, side="LONG", entry=D("100"), stop_loss=D("90"),
                     targets=[{"price": "110", "close_percent": 100.0}], status=status, tracking_kind=kind,
                     activated_at=NOW if closed else None, closed_at=NOW if closed else None,
                     close_price=D("110") if closed else None, pnl_percentage=D("10") if closed else None,
                     pnl_basis="WEIGHTED_EXITS" if closed else None)


@pytest.fixture
def world(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=96001, first_name="R")
    user.is_active = True
    s = UserTradeStatus
    rows = [
        _row(user, "PERSNLUSDT", None, s.ACTIVATED),                                  # the one real open personal trade
        _row(user, "PERSCLUSDT", "PERSONAL", s.CLOSED, closed=True),                  # the one real closed personal trade
        _row(user, "WCANCUSDT", "WATCH", s.CANCELLED),                                # real final state of a watch
        _row(user, "WLIVEUSDT", "WATCH", s.WATCHLIST),
        _row(user, "WPENDUSDT", "WATCH", s.PENDING_ACTIVATION),                       # probe: live statuses
        _row(user, "WACTVUSDT", "WATCH", s.ACTIVATED),
        _row(user, "WCLOSUSDT", "WATCH", s.CLOSED, closed=True),                      # probe: closed with pnl
    ]
    ch = WatchedChannel(user_id=user.id, telegram_channel_id=-100777, channel_title="Ch", is_active=True)
    db_session.add(ch)
    db_session.flush()
    for r in rows[:3] + rows[4:6]:
        r.watched_channel_id = ch.id                          # the personal trade and three watch rows sit in a channel; WLIVE stays direct
    db_session.add_all(rows)
    db_session.commit()
    return user


def _svc():
    svc = TradeService.__new__(TradeService)
    svc.repo = RecommendationRepository()
    return svc


def test_open_trades_read_leaves_watch_out(db_session, world):
    got = [t.asset for t in RecommendationRepository().get_open_trades_for_trader(db_session, world.id)]
    assert got == ["PERSNLUSDT"]


def test_history_read_leaves_watch_out(db_session, world):
    got = [e.asset.value for e in _svc().get_history_for_user(db_session, "96001")]
    assert got == ["PERSCLUSDT"]


def test_recent_assets_leave_watch_out(db_session, world):
    got = _svc().get_recent_assets_for_user(db_session, "96001", limit=10)
    assert {"PERSCLUSDT", "PERSNLUSDT"} <= set(got)                    # (the list is padded with defaults)
    assert not {a for a in got if a.startswith("W") and a.endswith("USDT") and a[1:5] in ("CANC", "LIVE", "PEND", "ACTV", "CLOS")}


def test_performance_reads_leave_watch_out(db_session, world):
    perf = PerformanceRepository(db_session)
    assert [t.asset for t in perf.get_closed_activated_trades_for_user(world.id)] == ["PERSCLUSDT"]
    f = perf.get_trader_funnel_metrics(world.id)
    assert f["total_logged"] == 2 and f["activated"] == 1 and f["closed_activated"] == 1      # not 7 / 3 / 2
    assert perf.get_activated_portfolio_summary(world.id)["total_trades"] == 1


def test_plan_slot_count_leaves_watch_out(db_session, world):
    assert EntitlementService.active_tracked_recs_used(EntitlementService.__new__(EntitlementService), db_session, world.id) == 1


def test_channel_summary_leaves_watch_out(db_session, world):
    got = RecommendationRepository().get_watched_channels_summary(db_session, world.id)
    assert [(g["title"], g["count"]) for g in got] == [("Ch", 1)]


def test_trader_list_read_model_leaves_watch_out(db_session, world, monkeypatch):
    monkeypatch.setattr(webapp, "require_core_service_key", lambda _h: None)
    monkeypatch.setattr(webapp, "session_scope", lambda: nullcontext(db_session))
    admin_flags = []
    def _fake_serialize(t, *, is_admin=False):
        admin_flags.append(is_admin)
        return {"asset": t.asset, "is_admin": is_admin}
    monkeypatch.setattr(webapp, "_serialize_trade_read_model", _fake_serialize)
    req = SimpleNamespace(headers={"authorization": "x"})
    out = asyncio.run(webapp.get_trader_recommendation_read_model(96001, req))
    assert sorted(i["asset"] for i in out["items"]) == ["PERSCLUSDT", "PERSNLUSDT"]
    # The list read passes is_admin explicitly per item; this actor
    # (96001) is not the configured admin, so every call sees False.
    assert [i["is_admin"] for i in out["items"]] == [False, False]
    assert admin_flags == [False, False]
