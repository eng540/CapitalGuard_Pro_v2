"""Weekly tracked-items awareness notice (owner 86489571, replacing the deleted automatic endings):
a lingering WATCH item (older than the removed 30-day line) or a personal trade that never activated
(past the removed 7-day line) asks its OWNER weekly — Cancel / Continue, A6-style. The system never
ends anything on its own. Row-owner delivery is Waffar's declared applied interpretation (policy PR text).
Real session, real service functions; notifier and clock are the only fixtures."""
import asyncio
import inspect
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services import pending_reminder_service as prs
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram import management_handlers as mh

NOW = datetime.now(timezone.utc)
OLD40 = NOW - timedelta(days=40)
OLD10 = NOW - timedelta(days=10)
FRESH = NOW - timedelta(days=1)


def _mk(db_session, tg, status, kind=None, published=None, created=None):
    user = UserRepository(db_session).find_or_create(telegram_id=tg, first_name="T")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("95"),
                  targets=[{"price": "110", "close_percent": 100}], status=status, tracking_kind=kind,
                  original_published_at=published, created_at=created or NOW)
    db_session.add(t)
    db_session.commit()
    return user, t


def _notifier():
    n = MagicMock()
    n.send_private_text = AsyncMock(return_value=True)
    return n


def _life(db_session, monkeypatch):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    svc._notify_trade_event = AsyncMock()
    return svc


def test_the_sweep_lists_only_lingering_tracked_rows(db_session):
    u1, old_watch = _mk(db_session, 97001, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    _u, fresh_watch = _mk(db_session, 97001, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=FRESH, created=FRESH)
    _u, old_personal = _mk(db_session, 97001, UserTradeStatusEnum.WATCHLIST, kind=None, created=OLD10)
    _u, fresh_personal = _mk(db_session, 97001, UserTradeStatusEnum.WATCHLIST, kind=None, created=FRESH)
    _u, active = _mk(db_session, 97001, UserTradeStatusEnum.ACTIVATED, kind="WATCH", published=OLD40, created=OLD40)
    u2, other = _mk(db_session, 97002, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    due = prs.due_tracked_by_owner(db_session, NOW, timedelta(days=7))
    assert {t.id for t in due[u1.id]} == {old_watch.id, old_personal.id}
    assert {t.id for t in due[u2.id]} == {other.id}                       # per-owner grouping, no leakage


def test_a_notice_is_sent_once_per_interval_and_records_the_event(db_session):
    u, t = _mk(db_session, 97003, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    n = _notifier()
    assert asyncio.run(prs.run_tracked_reminders(n, db_session, NOW)) == 1
    text = str(n.send_private_text.await_args.args[1])
    assert "المرجع غير متاح · BTCUSDT شراء LONG · متابعة فقط · قيد المتابعة · بانتظار القرار منذ" in text
    assert "waiting since" not in text and "WATCH" not in text
    assert f"#{t.id}" not in text
    evs = [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]
    assert evs == [prs.TRACKED_EVENT_TYPE]
    assert asyncio.run(prs.run_tracked_reminders(n, db_session, NOW + timedelta(hours=1))) == 0   # dedupe inside the interval
    assert n.send_private_text.await_count == 1


def test_a_failed_send_records_nothing_and_retries(db_session):
    u, t = _mk(db_session, 97004, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    n = _notifier()
    n.send_private_text = AsyncMock(return_value=None)
    assert asyncio.run(prs.run_tracked_reminders(n, db_session, NOW)) == 0
    assert db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0


def test_cancel_watch_ends_it_through_the_one_writer(db_session, monkeypatch):
    u, t = _mk(db_session, 97005, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    life = _life(db_session, monkeypatch)
    out = asyncio.run(mh.resolve_tracked_reminder_callback("cancel", t.id, u, db_session, life))
    assert "🚫" in out
    db_session.expire_all()
    row = db_session.get(UserTrade, t.id)
    assert row.status == UserTradeStatusEnum.CANCELLED and row.pnl_percentage is None
    evs = [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]
    assert evs == ["WATCH_CANCELLED"]


def test_cancel_personal_pending_records_no_market_result(db_session, monkeypatch):
    u, t = _mk(db_session, 97006, UserTradeStatusEnum.WATCHLIST, kind=None, created=OLD10)
    life = _life(db_session, monkeypatch)
    out = asyncio.run(mh.resolve_tracked_reminder_callback("cancel", t.id, u, db_session, life))
    assert "🚫" in out
    db_session.expire_all()
    assert db_session.get(UserTrade, t.id).status == UserTradeStatusEnum.CANCELLED


def test_continue_changes_nothing(db_session, monkeypatch):
    u, t = _mk(db_session, 97007, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    life = _life(db_session, monkeypatch)
    out = asyncio.run(mh.resolve_tracked_reminder_callback("continue", t.id, u, db_session, life))
    assert "👁" in out
    assert db_session.get(UserTrade, t.id).status == UserTradeStatusEnum.WATCHLIST
    assert db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0


def test_another_users_row_is_refused(db_session, monkeypatch):
    u, t = _mk(db_session, 97008, UserTradeStatusEnum.WATCHLIST, kind="WATCH", published=OLD40, created=OLD40)
    other = UserRepository(db_session).find_or_create(telegram_id=97009, first_name="X")
    life = _life(db_session, monkeypatch)
    try:
        asyncio.run(mh.resolve_tracked_reminder_callback("cancel", t.id, other, db_session, life))
        assert False, "expected PermissionError"
    except PermissionError:
        pass
    assert db_session.get(UserTrade, t.id).status == UserTradeStatusEnum.WATCHLIST


def test_the_loop_sweeps_tracked_rows_too_and_nothing_auto_ends():
    src = inspect.getsource(prs.pending_reminder_loop)
    assert "run_tracked_reminders" in src
    # No automatic ending exists anywhere in the notice path: the only writes are notices and notice events.
    assert "process_watch_terminal_event" not in inspect.getsource(prs)
    assert "cancel_pending_user_trade_async" not in inspect.getsource(prs)
