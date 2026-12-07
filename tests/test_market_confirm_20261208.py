"""M2 one-tap market confirm: same market only clears 'assumed'; a flip to Spot drops the Futures arrival and recaptures on Spot at the same post time."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services import creation_service as cs
from capitalguard.infrastructure.db.models import UserTrade
from tests.test_user_trade_arrival_20261208 import AT, _create
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _row(s, tid, **extra):
    t = _create(s, tid, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT}, **extra)
    return t


def _fresh(s, t):
    s.expire_all()
    return s.get(UserTrade, t.id)


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(cs, "_schedule_arrival_after_commit", lambda *a: seen.append(a))
    return seen


def test_same_market_clears_assumed_and_keeps_arrival(registry, calls):
    s = registry(); t = _row(s, 881001)
    assert t.market_assumed is True
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Futures"); s.commit()
    t = _fresh(s, t)
    assert r == {"ok": True, "changed": False, "recapture": False}
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", False, Decimal("100")) and calls == []


def test_flip_to_spot_drops_arrival_and_recaptures_at_same_post_time(registry, calls):
    s = registry(); t = _row(s, 881002)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "SPOT"); s.commit()
    t = _fresh(s, t)
    assert r == {"ok": True, "changed": True, "recapture": True}
    assert (t.market, t.market_assumed) == ("Spot", False)
    assert (t.arrival_price, t.arrival_source, t.arrival_at) == (None, None, None)
    assert len(calls) == 1
    _, tid, asset, market, post = calls[0]
    assert (tid, asset, market, post.replace(tzinfo=None)) == (t.id, t.asset, "Spot", AT.replace(tzinfo=None))


def test_flip_without_stored_arrival_changes_market_only(registry, calls):
    s = registry(); t = _create(s, 881003)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    assert r == {"ok": True, "changed": True, "recapture": False} and _fresh(s, t).market == "Spot" and calls == []


def test_already_confirmed_is_a_noop(registry, calls):
    s = registry(); t = _row(s, 881004)
    cs.confirm_user_trade_market(s, t.user_id, t.id, "Futures"); s.commit()
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    t = _fresh(s, t)
    assert r == {"ok": True, "changed": False, "recapture": False} and (t.market, t.arrival_price) == ("Futures", Decimal("100"))


def test_other_users_row_and_bad_market_change_nothing(registry, calls):
    s = registry(); t = _row(s, 881005)
    assert cs.confirm_user_trade_market(s, t.user_id + 999, t.id, "Spot")["ok"] is False
    assert cs.confirm_user_trade_market(s, t.user_id, t.id, "Margin") == {"ok": False, "reason": "bad_market"}
    t = _fresh(s, t)
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", True, Decimal("100"))


def test_watch_row_is_refused(registry, calls):
    s = registry(); t = _row(s, 881006)
    s.query(UserTrade).filter_by(id=t.id).update({"tracking_kind": "WATCH"}); s.commit()
    assert cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot") == {"ok": False, "reason": "not_found"}
    assert _fresh(s, t).market == "Futures"
