"""M3 PR6 (b): the plan-slot check on conversion runs only on a real WATCH to PERSONAL transition. No-effect paths
(already personal, a second press, an ended item, another user's row) must not run it."""
import asyncio
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


@pytest.fixture
def life(monkeypatch):
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    calls = []
    monkeypatch.setattr(CreationService, "_shadow_tracked_rec_cap", staticmethod(lambda s, t: calls.append(t.id)))
    svc.shadow_calls = calls
    return svc


def _trade(db_session, tid, kind, status=UserTradeStatus.WATCHLIST):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="S")
    user.is_active = True
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110", "close_percent": 100.0}], status=status, tracking_kind=kind)
    db_session.add(t)
    db_session.commit()
    return t


def _conv(life, s, tid, trade_id):
    return asyncio.run(life.convert_watch_to_personal_async(str(tid), trade_id, s))


def test_a_real_transition_runs_the_slot_check_once(db_session, life):
    t = _trade(db_session, 98001, "WATCH")
    _conv(life, db_session, 98001, t.id)
    assert life.shadow_calls == [t.id]


def test_a_second_press_does_not_run_it_again(db_session, life):
    t = _trade(db_session, 98002, "WATCH")
    _conv(life, db_session, 98002, t.id)
    _conv(life, db_session, 98002, t.id)
    assert life.shadow_calls == [t.id]


@pytest.mark.parametrize("n,kind", [(3, None), (4, "PERSONAL")])
def test_an_already_personal_item_does_not_run_it(db_session, life, n, kind):
    t = _trade(db_session, 98000 + n, kind)
    _conv(life, db_session, 98000 + n, t.id)
    assert life.shadow_calls == []


def test_a_refused_item_does_not_run_it(db_session, life):
    t = _trade(db_session, 98005, "WATCH", UserTradeStatus.CANCELLED)
    with pytest.raises(ValueError):
        _conv(life, db_session, 98005, t.id)
    other = _trade(db_session, 98006, "WATCH")
    with pytest.raises(ValueError):
        _conv(life, db_session, 98005, other.id)
    assert life.shadow_calls == []


def test_the_real_check_never_refuses_a_conversion(db_session):
    """Shadow: with the real check (unpatched) the conversion still succeeds; it logs and refuses nothing."""
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    t = _trade(db_session, 98007, "WATCH")
    out = _conv(svc, db_session, 98007, t.id)
    assert out.tracking_kind == "PERSONAL"
