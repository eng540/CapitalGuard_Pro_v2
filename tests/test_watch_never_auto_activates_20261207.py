"""M1b (Smart Forwarding): a tracking_kind 'WATCH' item is never activated by a price touch.
Two layers: the alert engine does not call the activation, and the lifecycle method refuses it on its own."""
import asyncio
from contextlib import nullcontext
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


class _Life:
    def __init__(self):
        self.activated = []

    async def process_user_trade_activation_event(self, item_id):
        self.activated.append(item_id)

    async def process_user_trade_invalidation_event(self, item_id, price):
        pass

    async def process_watch_terminal_event(self, item_id, reason, price=None):
        self.terminal = getattr(self, "terminal", []) + [(item_id, reason, price)]


def _eval(kind, status=UserTradeStatus.WATCHLIST, high="101", low="99"):
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    s._mark_mutated = lambda t: None
    trig = {"id": 7, "item_type": "user_trade", "status": status, "side": "LONG", "tracking_kind": kind,
            "entry": D("100"), "stop_loss": D("90"), "targets": [{"price": D("110")}], "processed_events": set(),
            "original_published_at": None}
    asyncio.run(s._evaluate_core_triggers(trig, D(high), D(low), None))
    return s.lifecycle_service.activated


@pytest.mark.parametrize("kind", [None, "PERSONAL"])
def test_engine_still_activates_a_personal_item_on_an_entry_touch(kind):
    assert _eval(kind) == [7]
    assert _eval(kind, UserTradeStatus.PENDING_ACTIVATION) == [7]


def test_engine_does_not_activate_a_watch_item_on_an_entry_touch():
    assert _eval("WATCH") == []
    assert _eval("WATCH", UserTradeStatus.PENDING_ACTIVATION) == []


@pytest.fixture
def life():
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc._notify_user_trade_update = AsyncMock()
    svc._notify_trade_event = AsyncMock()

    async def cd(session, obj, rebuild_alerts=True):
        session.commit()

    svc._commit_and_dispatch = AsyncMock(side_effect=cd)
    return svc


def _trade(db_session, tid, kind):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="W")
    user.is_active = True
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("95"),
                  targets=[{"price": "105", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST, tracking_kind=kind)
    db_session.add(t)
    db_session.commit()
    return t


@pytest.mark.parametrize("kind,expect_active", [(None, True), ("PERSONAL", True), ("WATCH", False)])
def test_lifecycle_activation_refuses_a_watch_item(db_session, life, monkeypatch, kind, expect_active):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    t = _trade(db_session, 91000 + (kind == "WATCH") * 1 + (kind == "PERSONAL") * 2, kind)
    asyncio.run(life.process_user_trade_activation_event(t.id))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    evs = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id, UserTradeEvent.event_type == "ACTIVATED").count()
    if expect_active:
        assert saved.status == UserTradeStatus.ACTIVATED and saved.activated_at is not None and evs == 1
    else:
        assert saved.status == UserTradeStatus.WATCHLIST and saved.activated_at is None and evs == 0


def test_both_trigger_builders_carry_tracking_kind(db_session):
    """The incremental builder and the full rebuild must both put tracking_kind into the trigger dict."""
    t = _trade(db_session, 91010, "WATCH")
    rows = RecommendationRepository().list_all_active_triggers_data(db_session)
    mine = [r for r in rows if r["item_type"] == "user_trade" and r["id"] == t.id]
    assert mine and mine[0]["tracking_kind"] == "WATCH"
    import inspect
    from capitalguard.application.services import alert_service
    assert '"tracking_kind": getattr(trade, "tracking_kind", None)' in inspect.getsource(alert_service)  # source-text check, weak
