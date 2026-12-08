"""Declared gap: a WATCH item past WATCH_MAX_AGE was ended only when a price for its symbol arrived. The 10-minute index sync now also
ends every stale WATCH item through process_watch_terminal_event (EXPIRED). Same writer, same guards."""
import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import alert_service as am
from capitalguard.application.services.alert_service import AlertService, WATCH_MAX_AGE
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from contextlib import nullcontext  # noqa: F401
from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTradeEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

PUB = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)   # fixtures kept from the deleted replay-executor test (live expiry sweep uses them)

NOW = datetime.now(timezone.utc)
OLD = NOW - WATCH_MAX_AGE - timedelta(hours=1)
FRESH = NOW - timedelta(days=1)


@pytest.fixture
def life(monkeypatch, db_session):
    depth = {"n": 0}

    class Scope:
        def __enter__(self):
            depth["n"] += 1
            return db_session

        def __exit__(self, *a):
            depth["n"] -= 1
            if a[0] is None:
                db_session.commit()                                                   # like the real scope

    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: Scope())
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    svc._depth = depth
    return svc


def _watch(db_session, tid, published=PUB, **kw):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="B")
    f = dict(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
             targets=[{"price": "110", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST,
             tracking_kind="WATCH", original_published_at=published)
    f.update(kw)
    t = UserTrade(**f)
    db_session.add(t)
    db_session.commit()
    return t


def _state(db_session, t):
    db_session.expire_all()
    row = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    return row, [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]



@pytest.fixture
def svc(db_session, life, monkeypatch):
    """A bare AlertService whose sweep reads the test session and ends items through the real LifecycleService writer."""
    from contextlib import contextmanager

    @contextmanager
    def _read():
        yield db_session
    monkeypatch.setattr(am, "independent_read_session", _read)
    a = AlertService.__new__(AlertService)
    a.lifecycle_service = life
    return a


def test_a_stale_watch_item_is_expired_with_no_price_event(db_session, life, svc):
    t = _watch(db_session, 95001, published=OLD)
    assert asyncio.run(svc._expire_stale_watch_items()) == 1
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and evs == ["WATCH_EXPIRED"]
    assert row.close_price is None and row.pnl_percentage is None


def test_a_fresh_item_a_portfolio_trade_and_a_non_watchlist_item_are_left_alone(db_session, life, svc):
    fresh = _watch(db_session, 95002, published=FRESH)
    portfolio = _watch(db_session, 95003, published=OLD, tracking_kind=None)
    cancelled = _watch(db_session, 95004, published=OLD, status=UserTradeStatus.CANCELLED)
    nopub = _watch(db_session, 95005, published=None)
    assert asyncio.run(svc._expire_stale_watch_items()) == 0
    for t, st in ((fresh, UserTradeStatus.WATCHLIST), (portfolio, UserTradeStatus.WATCHLIST), (cancelled, UserTradeStatus.CANCELLED), (nopub, UserTradeStatus.WATCHLIST)):
        row, evs = _state(db_session, t)
        assert row.status == st and evs == []


def test_a_repeat_sweep_writes_nothing_twice(db_session, life, svc):
    t = _watch(db_session, 95006, published=OLD)
    assert asyncio.run(svc._expire_stale_watch_items()) == 1
    assert asyncio.run(svc._expire_stale_watch_items()) == 0
    _row, evs = _state(db_session, t)
    assert evs == ["WATCH_EXPIRED"]


def test_expiry_through_the_sweep_and_through_a_price_tick_give_one_event(db_session, life, svc):
    t = _watch(db_session, 95007, published=OLD)
    asyncio.run(life.process_watch_terminal_event(t.id, "EXPIRED"))     # what the price path does
    assert asyncio.run(svc._expire_stale_watch_items()) == 0
    _row, evs = _state(db_session, t)
    assert evs == ["WATCH_EXPIRED"]


def test_one_failing_item_does_not_stop_the_rest_and_nothing_raises(db_session, life, svc):
    a, b = _watch(db_session, 95008, published=OLD), _watch(db_session, 95009, published=OLD)
    real = life.process_watch_terminal_event
    calls = []

    async def flaky(item_id, reason, *args, **kw):
        calls.append(item_id)
        if item_id == a.id:
            raise RuntimeError("boom")
        return await real(item_id, reason, *args, **kw)
    life.process_watch_terminal_event = flaky
    assert asyncio.run(svc._expire_stale_watch_items()) == 1 and set(calls) == {a.id, b.id}
    assert _state(db_session, b)[0].status == UserTradeStatus.CANCELLED and _state(db_session, a)[0].status == UserTradeStatus.WATCHLIST


def test_a_read_failure_never_raises(svc, monkeypatch):
    def boom():
        raise RuntimeError("db down")
    monkeypatch.setattr(am, "independent_read_session", boom)
    assert asyncio.run(svc._expire_stale_watch_items()) == 0


def test_the_sweep_is_bounded_and_runs_in_the_index_sync_loop():
    assert AlertService.WATCH_EXPIRY_SWEEP_LIMIT == 50 and ".limit(self.WATCH_EXPIRY_SWEEP_LIMIT)" in inspect.getsource(AlertService._expire_stale_watch_items)
    assert "await self._expire_stale_watch_items()" in inspect.getsource(AlertService._run_index_sync)
    assert "process_watch_terminal_event(item_id, \"EXPIRED\")" in inspect.getsource(AlertService._expire_stale_watch_items)
    assert "UserTradeEvent(" not in inspect.getsource(AlertService._expire_stale_watch_items)


def test_the_sweep_takes_the_oldest_ids_first_so_a_bounded_pass_makes_progress(db_session, life, svc, monkeypatch):
    """Pins .order_by(UserTrade.id): with the bound lowered to 2, the two lowest ids end first and the next pass ends the third."""
    monkeypatch.setattr(AlertService, "WATCH_EXPIRY_SWEEP_LIMIT", 2)
    ts = [_watch(db_session, 95100 + i, published=OLD) for i in range(3)]
    ids = sorted(t.id for t in ts)
    assert asyncio.run(svc._expire_stale_watch_items()) == 2
    done = [i for i in ids if _state(db_session, db_session.get(UserTrade, i))[0].status == UserTradeStatus.CANCELLED]
    assert done == ids[:2]
    assert asyncio.run(svc._expire_stale_watch_items()) == 1


def test_the_sweep_query_orders_by_id_ascending_in_the_sql_it_sends(db_session, life, svc):
    """The natural row order is also id order in the test database, so the data test above cannot see a deleted ORDER BY; the SQL can."""
    from sqlalchemy import event
    seen = []
    eng = db_session.get_bind()
    fn = lambda conn, cur, stmt, *a: seen.append(stmt)
    event.listen(eng, "before_cursor_execute", fn)
    try:
        _watch(db_session, 95200, published=OLD)
        seen.clear()
        asyncio.run(svc._expire_stale_watch_items())
    finally:
        event.remove(eng, "before_cursor_execute", fn)
    sweep = [s for s in seen if "SELECT user_trades.id AS user_trades_id" in s and "tracking_kind" in s and "original_published_at <" in s]
    assert len(sweep) == 1 and "ORDER BY user_trades.id" in sweep[0] and "DESC" not in sweep[0].split("ORDER BY")[1]
