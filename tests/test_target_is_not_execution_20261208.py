"""M2 (Smart Forwarding): a target or stop touch on a WATCH item is never recorded as an execution or a closed trade.
WATCH items cannot be activated (M1b); this pins the second layer: even a WATCH row forced to ACTIVATED is not closed,
not partially closed and gets no TP/SL event. A personal row still processes as before (control)."""
import asyncio
from contextlib import nullcontext
from decimal import Decimal as D

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from tests.test_watch_never_auto_activates_20261207 import _trade, life  # noqa: F401


def _activated(db_session, tid, kind):
    t = _trade(db_session, tid, kind)
    t.status = UserTradeStatus.ACTIVATED  # the row state the guard must still refuse (only possible by a bypass)
    db_session.commit()
    return t


def _events(db_session, t):
    return [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id)]


@pytest.mark.parametrize("n,kind,processed", [(1, None, True), (2, "PERSONAL", True), (3, "WATCH", False)])
def test_target_touch_closes_only_a_personal_item(db_session, life, monkeypatch, n, kind, processed):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    t = _activated(db_session, 92000 + n, kind)
    asyncio.run(life.process_user_trade_tp_hit_event(t.id, 1, D("105")))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    if processed:
        assert saved.status == UserTradeStatus.CLOSED and saved.close_price == D("105") and "TP1_HIT" in _events(db_session, t)
    else:
        assert saved.status == UserTradeStatus.ACTIVATED and saved.close_price is None and saved.pnl_percentage is None
        assert saved.open_size_percent == D("100") and "TP1_HIT" not in _events(db_session, t)


@pytest.mark.parametrize("n,kind,processed", [(1, None, True), (2, "PERSONAL", True), (3, "WATCH", False)])
def test_stop_touch_closes_only_a_personal_item(db_session, life, monkeypatch, n, kind, processed):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    t = _activated(db_session, 92010 + n, kind)
    asyncio.run(life.process_user_trade_sl_hit_event(t.id, D("95")))
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    if processed:
        assert saved.status == UserTradeStatus.CLOSED and saved.close_price == D("95")
    else:
        assert saved.status == UserTradeStatus.ACTIVATED and saved.close_price is None and saved.pnl_percentage is None
