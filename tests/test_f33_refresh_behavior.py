import asyncio, contextlib
from decimal import Decimal
from unittest.mock import MagicMock

class _PS:
    """Fresh safe-side price for the BE guard (entry 100 LONG fixtures)."""
    async def get_binance_live_price(self, symbol, market="Futures"):
        return 105.0
import pytest
from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

pytestmark = pytest.mark.asyncio


class _Rec:
    def __init__(self): self.calls = []
    def __getattr__(self, n):
        async def f(*a, **k): self.calls.append((n, a[0] if a else None))
        return f


async def _setup(db_session, monkeypatch, sl="95", targets=True):
    @contextlib.contextmanager
    def sc():
        yield db_session
    monkeypatch.setattr(als, "session_scope", sc)
    monkeypatch.setattr(als, "independent_read_session", sc)  # reconcile reads use the independent session
    user = UserRepository(db_session).find_or_create(telegram_id=7701, first_name="R")
    t = UserTrade(user_id=user.id, asset="SOLUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal(sl),
                  targets=[{"price": "200", "close_percent": 100}], status=UserTradeStatus.ACTIVATED)
    db_session.add(t); db_session.commit()
    repo = RecommendationRepository()
    rec = _Rec()
    svc = AlertService(rec, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock(); svc._workers_lock = asyncio.Lock()
    life = LifecycleService(repo=repo, notifier=MagicMock())
    life.alert_service = svc
    svc.price_service = _PS()
    pending = []
    svc.schedule_rebuild_index = lambda: pending.append(1) or True
    await svc.build_triggers_index()
    return user, t, svc, life, rec, pending


async def _tick(svc):
    key = [k for k in svc.active_triggers][0]
    q = asyncio.Queue(); q.put_nowait({"symbol": "SOLUSDT", "market": "Futures", "low": "98", "high": "99", "close": "98.5"})
    task = asyncio.ensure_future(svc._symbol_worker(key, q))
    await asyncio.wait_for(q.join(), 5); task.cancel()


async def test_breakeven_edit_then_tick_equals_rebuild_then_tick(db_session, monkeypatch):
    user, t, svc, life, rec, pending = await _setup(db_session, monkeypatch)
    assert svc.active_triggers["SOLUSDT:Futures"][0]["stop_loss"] == Decimal("95")
    await life.move_user_trade_stop_to_breakeven_async(str(user.telegram_user_id), t.id, db_session)
    # simulate the background loop honouring the scheduled rebuild
    if pending:
        await svc.build_triggers_index()
    edit_then_tick = None
    await _tick(svc)
    edit_then_tick = list(rec.calls)
    # reference: explicit rebuild then tick on a fresh worker set
    rec.calls.clear(); svc._symbol_queues.clear(); svc._symbol_workers.clear()
    await svc.build_triggers_index(); await _tick(svc)
    assert edit_then_tick == rec.calls and rec.calls, (edit_then_tick, rec.calls)


async def test_pending_entry_edit_then_tick_equals_rebuild_then_tick(db_session, monkeypatch):
    """Pending entry 100 edited to 97: a tick low 98 / high 99 must NOT activate at the new entry (stale 100 would)."""
    user, t, svc, life, rec, pending = await _setup(db_session, monkeypatch)
    t.status = UserTradeStatus.PENDING_ACTIVATION
    db_session.commit()
    await svc.build_triggers_index()
    await life.update_pending_user_trade_entry_async(str(user.telegram_user_id), t.id, Decimal("97"), db_session)
    if pending:
        await svc.build_triggers_index()
    await _tick(svc)
    edit_then_tick = list(rec.calls)
    rec.calls.clear(); svc._symbol_queues.clear(); svc._symbol_workers.clear()
    await svc.build_triggers_index(); await _tick(svc)
    assert edit_then_tick == rec.calls == [], (edit_then_tick, rec.calls)
    assert svc.active_triggers["SOLUSDT:Futures"][0]["entry"] == Decimal("97")
