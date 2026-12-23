"""M3 WATCH final state: a WATCH item ends CANCELLED (never CLOSED/ACTIVATED, no PnL) by a stop touch or the LAST target
touch (P3: earlier targets are their own WATCH_TP events), written only by lifecycle_service; the alert engine only reports
which one happened. Owner 86489571 (2026-12-09): age NEVER ends it — continuous tracking, the owner is asked weekly."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

def _now():
    """Read at test time, not import time: the code under test reads the wall clock when it runs, so an import-time constant drifts
    from it (and is ahead of a frozen clock). Age checks are relative to this, never to a fixed date."""
    return datetime.now(timezone.utc)


class _Life:
    def __init__(self):
        self.terminal, self.invalidated, self.activated, self.targets = [], [], [], []

    async def process_watch_terminal_event(self, item_id, reason, price=None, **kw):
        self.terminal.append((item_id, reason, price))

    async def process_watch_target_event(self, item_id, index, price):
        self.targets.append((item_id, index, price))

    async def process_user_trade_invalidation_event(self, item_id, price):
        self.invalidated.append(item_id)

    async def process_user_trade_activation_event(self, item_id):
        self.activated.append(item_id)


def _eval(kind, high, low, *, side="LONG", published=None, targets=("110", "120"), status=UserTradeStatus.WATCHLIST, entry="100", stop="90"):
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    s._mark_mutated = lambda t: None
    trig = {"id": 7, "item_type": "user_trade", "status": status, "side": side, "tracking_kind": kind, "entry": D(entry),
            "stop_loss": D(stop), "targets": [{"price": D(t)} for t in targets], "processed_events": set(), "original_published_at": published}
    asyncio.run(s._evaluate_core_triggers(trig, D(high), D(low), None))
    return s.lifecycle_service


def test_stop_touch_reports_stop_touched_with_the_stop_price():
    assert _eval("WATCH", "95", "89").terminal == [(7, "STOP_TOUCHED", D("90"))]
    assert _eval("WATCH", "95", "90").terminal == [(7, "STOP_TOUCHED", D("90"))]          # a touch, not a cross
    assert _eval("WATCH", "95", "90.01").terminal == []


def test_short_side_mirrors():
    assert _eval("WATCH", "111", "100", side="SHORT", entry="100", stop="110", targets=("90",)).terminal == [(7, "STOP_TOUCHED", D("110"))]
    assert _eval("WATCH", "100", "89", side="SHORT", entry="100", stop="110", targets=("90",)).terminal == [(7, "TARGET_REACHED", D("90"))]


def test_an_earlier_target_touch_is_recorded_and_only_the_last_ends_it():
    """P3: the first of two targets is its own WATCH_TP event, not an ending; the last target ends it with its price."""
    life = _eval("WATCH", "110", "100")
    assert life.terminal == [] and life.targets == [(7, 1, D("110"))]
    assert _eval("WATCH", "120", "100").terminal == [(7, "TARGET_REACHED", D("120"))]
    assert _eval("WATCH", "109.99", "100").terminal == []
    wide = _eval("WATCH", "125", "100")                                                  # one wide candle crosses both targets
    assert wide.targets == [(7, 1, D("110"))] and wide.terminal == [(7, "TARGET_REACHED", D("120"))]  # TP1 event, the last ends it


def test_stop_wins_a_same_candle_tie_with_a_target():
    assert _eval("WATCH", "115", "85").terminal == [(7, "STOP_TOUCHED", D("90"))]


def test_age_never_ends_the_item():
    """Owner 86489571: no automatic age ending — a 40-day-old WATCH item keeps tracking; only a stop or the last target ends it."""
    old = _now() - timedelta(days=40)
    assert _eval("WATCH", "101", "99", published=old).terminal == []                          # a quiet price: nothing
    assert _eval("WATCH", "95", "89", published=old).terminal == [(7, "STOP_TOUCHED", D("90"))]   # a stop touch still ends it
    assert _eval("WATCH", "120", "100", published=old).terminal == [(7, "TARGET_REACHED", D("120"))]  # and the last target


def test_a_quiet_price_does_nothing():
    assert _eval("WATCH", "101", "99").terminal == []


@pytest.mark.parametrize("kind", [None, "PERSONAL"])
def test_a_personal_item_is_unchanged_by_this_path(kind):
    life_ = _eval(kind, "95", "89")
    assert life_.invalidated == [7] and life_.terminal == []
    life_ = _eval(kind, "101", "99", published=_now() - timedelta(days=40))
    assert life_.terminal == []                                  # age never touches a personal item


@pytest.fixture
def life(monkeypatch, db_session):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()

    async def cd(session, obj, rebuild_alerts=True):
        svc._stage_durable_notices(session)
        session.commit()
        await svc._flush_follower_notices(session)

    svc._commit_and_dispatch = AsyncMock(side_effect=cd)
    svc._notify_trade_event = AsyncMock()
    return svc


def _trade(db_session, tid, kind, status=UserTradeStatus.WATCHLIST):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="W")
    user.is_active = True
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100.0}],
                  status=status, tracking_kind=kind, source_type="FORWARD", original_published_at=_now())
    db_session.add(t)
    db_session.commit()
    return t


@pytest.mark.parametrize("n,reason,event,price", [(1, "STOP_TOUCHED", "WATCH_STOP_TOUCHED", D("90")), (2, "TARGET_REACHED", "WATCH_TARGET_REACHED", D("110")),
                                                  (3, "EXPIRED", "WATCH_EXPIRED", None)])
def test_a_watch_item_ends_cancelled_with_a_named_event_and_no_pnl(db_session, life, n, reason, event, price):
    t = _trade(db_session, 94000 + n, "WATCH")
    asyncio.run(life.process_watch_terminal_event(t.id, reason, price))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    assert saved.status == UserTradeStatus.CANCELLED and saved.closed_at is not None
    assert saved.close_price is None and saved.pnl_percentage is None and saved.open_size_percent == 0 and saved.activated_at is None
    evs = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()
    assert [e.event_type for e in evs] == [event]
    d = evs[0].event_data
    assert d["reason"] == reason and d["price"] == (str(price) if price is not None else None) and d["at"]
    assert d["source"]["public_ref"] == saved.public_ref and d["source"]["source_type"] == "FORWARD" and d["source"]["original_published_at"]
    life.alert_service.remove_single_trigger.assert_awaited_once_with("user_trade", t.id)
    # Outputs-C: WATCH end is no longer silent — one durable private
    # notice with reason/values/step (no PnL, no portfolio trade).
    life._notify_trade_event.assert_awaited_once()
    assert "انتهت المراقبة" in life._notify_trade_event.await_args.args[2]


def test_the_terminal_write_is_once_only(db_session, life):
    t = _trade(db_session, 94010, "WATCH")
    asyncio.run(life.process_watch_terminal_event(t.id, "STOP_TOUCHED", D("90")))
    asyncio.run(life.process_watch_terminal_event(t.id, "TARGET_REACHED", D("110")))
    db_session.expire_all()
    assert db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 1


@pytest.mark.parametrize("n,kind,status", [(1, None, UserTradeStatus.WATCHLIST), (2, "PERSONAL", UserTradeStatus.WATCHLIST),
                                           (3, "WATCH", UserTradeStatus.ACTIVATED), (4, "WATCH", UserTradeStatus.CLOSED)])
def test_only_a_watchlist_watch_row_is_ever_written(db_session, life, n, kind, status):
    t = _trade(db_session, 94020 + n, kind, status)
    asyncio.run(life.process_watch_terminal_event(t.id, "STOP_TOUCHED", D("90")))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    assert saved.status == status and db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0
    life.alert_service.remove_single_trigger.assert_not_awaited()


def test_a_missing_row_and_an_unknown_reason(db_session, life):
    asyncio.run(life.process_watch_terminal_event(999999, "STOP_TOUCHED", D("90")))        # no row: no error, no write
    t = _trade(db_session, 94030, "WATCH")
    with pytest.raises(ValueError):
        asyncio.run(life.process_watch_terminal_event(t.id, "SOMETHING", None))
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().status == UserTradeStatus.WATCHLIST


def test_the_existing_invalidation_still_refuses_a_watch_item(db_session, life):
    t = _trade(db_session, 94040, "WATCH")
    asyncio.run(life.process_user_trade_invalidation_event(t.id, D("90")))
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().status == UserTradeStatus.WATCHLIST
