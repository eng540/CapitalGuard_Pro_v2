"""Analyst Recommendation: manual breakeven SL move, index rebuild, then a tick below the new LONG stop.

Real lifecycle method + real AlertService index (SQLite) + real _symbol_worker. Only the notifier/outbox reply is
stubbed and the background-loop hop of schedule_rebuild_index is simulated (as in test_f33_refresh_behavior).
Offline, fake candle: it proves the in-process data flow, not the live runtime."""
import asyncio
import contextlib
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

pytestmark = pytest.mark.asyncio


class _Life:
    def __init__(self):
        self.calls = []

    async def close_recommendation_async(self, **kw):
        self.calls.append((kw["rec_id"], kw["reason"], kw["exit_price"]))

    def __getattr__(self, n):
        async def f(*a, **k):
            return None
        return f


async def _setup(db_session, monkeypatch):
    @contextlib.contextmanager
    def sc():
        yield db_session
    monkeypatch.setattr(als, "session_scope", sc)
    monkeypatch.setattr(als, "independent_read_session", sc)  # reconcile reads use the independent session
    user = UserRepository(db_session).find_or_create(telegram_id=7702, first_name="A")
    rec = Recommendation(analyst_id=user.id, asset="ETHUSDT", side="LONG", entry=Decimal("1668"), stop_loss=Decimal("1650"),
                         targets=[{"price": "1673", "close_percent": 0}, {"price": "1678", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures")
    db_session.add(rec)
    db_session.commit()
    repo = RecommendationRepository()
    closer = _Life()
    svc = AlertService(closer, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life = LifecycleService(repo=repo, notifier=MagicMock())
    life.alert_service = svc

    async def _be_price(asset, market):
        # BE guard (v6.1) needs a live Binance price strictly above the new stop; the stub is above 1668.834
        return Decimal("1700")
    monkeypatch.setattr(life, "_fetch_breakeven_price", _be_price)

    async def _no_reply(*a, **k):
        return None
    monkeypatch.setattr(life, "notify_reply", _no_reply)
    pending = []
    svc.schedule_rebuild_index = lambda: pending.append(1) or True
    await svc.build_triggers_index()
    return user, rec, svc, life, closer, pending


async def _tick(svc, low, high):
    q = asyncio.Queue()
    q.put_nowait({"symbol": "ETHUSDT", "market": "Futures", "low": low, "high": high, "close": low})
    task = asyncio.ensure_future(svc._symbol_worker("ETHUSDT:Futures", q))
    await asyncio.wait_for(q.join(), 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_breakeven_move_schedules_rebuild_and_next_tick_hits_new_stop(db_session, monkeypatch):
    user, rec, svc, life, closer, pending = await _setup(db_session, monkeypatch)
    assert svc.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] == Decimal("1650")
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    assert pending, "the move must ask AlertService to rebuild its index"
    assert Decimal(str(rec.stop_loss)) == Decimal("1668.834")
    await svc.build_triggers_index()  # the scheduled rebuild, honoured
    assert svc.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] == Decimal("1668.834")
    await _tick(svc, "1667.71", "1668.2")
    assert closer.calls == [(rec.id, "SL_HIT", Decimal("1667.71"))]  # v6.1 fill: min(stop 1668.834, observed close 1667.71)


async def test_without_the_rebuild_the_in_place_patch_alone_makes_the_tick_hit_the_new_stop(db_session, monkeypatch):
    """Union semantics (stop-index rev1+): the committed stop is patched into the live index immediately, so even a
    rebuild that is never honoured no longer leaves the stale 1650 stop. (The old pre-hardening assertion, stale index and
    no SL_HIT, no longer holds and must not be kept.)"""
    user, rec, svc, life, closer, pending = await _setup(db_session, monkeypatch)
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    assert svc.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] == Decimal("1668.834")  # rebuild NOT honoured
    await _tick(svc, "1667.71", "1668.2")
    assert closer.calls == [(rec.id, "SL_HIT", Decimal("1667.71"))]


async def test_negative_control_without_the_patch_and_rebuild_the_old_gap_is_reproduced(db_session, monkeypatch):
    """Documents the original failure mode, only reachable here by disabling the new patch: stale 1650 stop, no SL_HIT."""
    user, rec, svc, life, closer, pending = await _setup(db_session, monkeypatch)
    monkeypatch.setattr(svc, "apply_committed_stop", lambda *a, **k: None)
    monkeypatch.setattr(svc, "reconcile_stop_from_db", lambda *a, **k: "ok")
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    await _tick(svc, "1667.71", "1668.2")
    assert svc.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] == Decimal("1650")
    assert closer.calls == []


async def test_background_loop_down_real_scheduler_returns_false_but_index_is_patched_and_tick_closes(db_session, monkeypatch):
    """Was the documented gap (stale stop until the 10-minute sync). Now: the scheduler still cannot schedule (False),
    but the loop-independent patch puts the new stop in the index and the tick fires SL_HIT."""
    user, rec, svc, life, closer, pending = await _setup(db_session, monkeypatch)
    svc.schedule_rebuild_index = AlertService.schedule_rebuild_index.__get__(svc)
    svc._bg_loop = None
    assert svc.schedule_rebuild_index() is False
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    assert Decimal(str(rec.stop_loss)) == Decimal("1668.834")
    assert svc.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] == Decimal("1668.834")
    await _tick(svc, "1667.71", "1668.2")
    assert closer.calls == [(rec.id, "SL_HIT", Decimal("1667.71"))]
