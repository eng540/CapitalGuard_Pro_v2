"""M2 gates A and B (Waffar): before the first WATCH writer, a WATCH item (tracking_kind 'WATCH') is
A) not invalidated/closed by a stop touch before entry (engine skips it, lifecycle refuses it), and
B) not entered into the portfolio by explicit (Continuum) activation. Personal rows (NULL / PERSONAL) are unchanged."""
import asyncio
from contextlib import nullcontext
from decimal import Decimal as D

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from tests.test_watch_never_auto_activates_20261207 import _Life, _trade, life  # noqa: F401
from capitalguard.application.services.alert_service import AlertService


class _Calls(_Life):
    def __init__(self):
        super().__init__()
        self.invalidated = []

    async def process_user_trade_invalidation_event(self, item_id, price):
        self.invalidated.append(item_id)


def _engine(kind, status=UserTradeStatus.WATCHLIST):
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Calls()
    s._mark_mutated = lambda t: None
    trig = {"id": 7, "item_type": "user_trade", "status": status, "side": "LONG", "tracking_kind": kind,
            "entry": D("100"), "stop_loss": D("90"), "targets": [{"price": D("110")}], "processed_events": set(),
            "original_published_at": None}
    asyncio.run(s._evaluate_core_triggers(trig, D("89"), D("88"), None))  # the stop is touched before the entry
    return s.lifecycle_service


@pytest.mark.parametrize("kind", [None, "PERSONAL"])
@pytest.mark.parametrize("status", [UserTradeStatus.WATCHLIST, UserTradeStatus.PENDING_ACTIVATION])
def test_engine_still_invalidates_a_personal_item(kind, status):
    assert _engine(kind, status).invalidated == [7]


@pytest.mark.parametrize("status", [UserTradeStatus.WATCHLIST, UserTradeStatus.PENDING_ACTIVATION])
def test_engine_does_not_invalidate_a_watch_item(status):
    """M3 (migrated from "does nothing on a stop touch"): a WATCH item is still never invalidated or activated; the stop touch
    now ends it through its own terminal call (CANCELLED/WATCH_STOP_TOUCHED), covered in test_watch_final_state_20261208."""
    life_ = _engine("WATCH", status)
    assert life_.invalidated == [] and life_.activated == []
    assert life_.terminal == [(7, "STOP_TOUCHED", D("90"))]


@pytest.mark.parametrize("n,kind,closed", [(1, None, True), (2, "PERSONAL", True), (3, "WATCH", False)])
def test_lifecycle_invalidation_refuses_a_watch_item(db_session, life, monkeypatch, n, kind, closed):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    t = _trade(db_session, 93000 + n, kind)
    asyncio.run(life.process_user_trade_invalidation_event(t.id, D("94")))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    evs = [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id)]
    if closed:
        assert saved.status == UserTradeStatus.CLOSED and saved.close_price == D("94") and "INVALIDATED" in evs
    else:
        assert saved.status == UserTradeStatus.WATCHLIST and saved.close_price is None and saved.closed_at is None and evs == []


@pytest.mark.parametrize("n,kind", [(1, None), (2, "PERSONAL")])
def test_explicit_activation_still_works_for_a_personal_item(db_session, life, n, kind):
    t = _trade(db_session, 93010 + n, kind)
    out = asyncio.run(life.activate_pending_user_trade_async(str(93010 + n), t.id, D("100"), db_session))
    assert out.status == UserTradeStatus.ACTIVATED


def test_explicit_activation_refuses_a_watch_item(db_session, life):
    t = _trade(db_session, 93020, "WATCH")
    with pytest.raises(ValueError, match="WATCH"):
        asyncio.run(life.activate_pending_user_trade_async("93020", t.id, D("100"), db_session))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    assert saved.status == UserTradeStatus.WATCHLIST and saved.activated_at is None
    assert not [e for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id)]
