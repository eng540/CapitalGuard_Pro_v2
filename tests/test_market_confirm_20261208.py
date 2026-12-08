"""M2 one-tap market confirm: same market only clears 'assumed'; a flip to Spot drops the Futures arrival and recaptures on Spot at the same post time."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest
import sqlalchemy as sa

from capitalguard.application.services import creation_service as cs
from capitalguard.infrastructure.db.models import UserTrade
from tests.test_user_trade_arrival_20261208 import AT, _create
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _row(s, tid, **extra):
    t = _create(s, tid, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT}, **extra)
    s.query(UserTrade).filter_by(id=t.id).update({"original_published_at": AT}); s.commit()
    return t


def _no_arrival(s, tid):
    t = _create(s, tid)
    s.query(UserTrade).filter_by(id=t.id).update({"original_published_at": AT}); s.commit()
    return t


def _core(r):
    return {k: v for k, v in r.items() if k not in ("asset", "old_market")}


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
    assert _core(r) == {"ok": True, "changed": False, "recapture": False}
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", False, Decimal("100")) and calls == []


def test_flip_to_spot_drops_arrival_and_recaptures_at_same_post_time(registry, calls):
    s = registry(); t = _row(s, 881002)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "SPOT"); s.commit()
    t = _fresh(s, t)
    assert _core(r) == {"ok": True, "changed": True, "recapture": True}
    assert (t.market, t.market_assumed) == ("Spot", False)
    assert (t.arrival_price, t.arrival_source, t.arrival_at) == (None, None, None)
    assert len(calls) == 1
    _, tid, asset, market, post = calls[0]
    assert (tid, asset, market, post.replace(tzinfo=None)) == (t.id, t.asset, "Spot", AT.replace(tzinfo=None))


def test_flip_before_any_arrival_exists_still_schedules_the_spot_capture(registry, calls):
    """The first Futures capture is still running, or failed: no arrival is stored yet, the Spot capture must still run."""
    s = registry(); t = _no_arrival(s, 881003)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    assert _core(r) == {"ok": True, "changed": True, "recapture": True} and _fresh(s, t).market == "Spot" and len(calls) == 1


def test_flip_without_any_post_time_changes_market_only(registry, calls):
    s = registry(); t = _create(s, 881007)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    assert _core(r) == {"ok": True, "changed": True, "recapture": False} and calls == []


def test_stale_futures_capture_after_a_flip_is_a_noop_but_a_spot_capture_lands(registry):
    s = registry(); t = _no_arrival(s, 881008)
    cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    f = {"arrival_price": Decimal("61000"), "arrival_source": "POST_TIME_CANDLE", "arrival_at": AT}
    assert cs._store_arrival_once(s, t.id, f, "Futures") == 0
    s.commit(); assert _fresh(s, t).arrival_price is None
    assert cs._store_arrival_once(s, t.id, dict(f, arrival_price=Decimal("60990")), "Spot") == 1
    s.commit(); assert _fresh(s, t).arrival_price == Decimal("60990")


def test_reverse_flip_spot_to_futures_drops_and_recaptures(registry, calls):
    s = registry(); t = _row(s, 881009, market="Spot")
    s.query(UserTrade).filter_by(id=t.id).update({"market_assumed": True}); s.commit()
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Futures"); s.commit()
    t = _fresh(s, t)
    assert _core(r) == {"ok": True, "changed": True, "recapture": True} and (t.market, t.arrival_price) == ("Futures", None)
    assert calls[0][3] == "Futures"


def test_two_concurrent_confirmations_schedule_one_recapture(registry, calls):
    s = registry(); t = _row(s, 881010)
    s.get(UserTrade, t.id)  # loaded: market_assumed True in memory
    s.execute(sa.update(UserTrade).where(UserTrade.id == t.id).values(market_assumed=False)); s.flush()  # the other confirmation won; this session did not expire
    s.identity_map[s.identity_key(UserTrade, t.id)].__dict__["market_assumed"] = True
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot")
    assert _core(r) == {"ok": True, "changed": False, "recapture": False} and calls == []


def test_already_confirmed_is_a_noop(registry, calls):
    s = registry(); t = _row(s, 881004)
    cs.confirm_user_trade_market(s, t.user_id, t.id, "Futures"); s.commit()
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    t = _fresh(s, t)
    assert _core(r) == {"ok": True, "changed": False, "recapture": False} and (t.market, t.arrival_price) == ("Futures", Decimal("100"))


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


def test_result_names_the_asset_and_the_market_it_left(registry, calls):
    s = registry(); t = _row(s, 881020)
    r = cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot")
    assert (r["asset"], r["old_market"]) == (t.asset, "Futures")


def test_capture_task_stores_a_spot_arrival_on_a_flipped_row_and_ignores_a_stale_futures_one(registry, monkeypatch):
    from contextlib import contextmanager
    import capitalguard.infrastructure.db.uow as uow

    @contextmanager
    def own():
        s2 = registry()
        yield s2
        s2.commit()

    monkeypatch.setattr(uow, "independent_write_session", own)
    seen = []

    async def fake(asset, market, post_time):
        seen.append(market)
        return {"price": "60990" if market == "Spot" else "61000", "source": "POST_TIME_CANDLE", "at": AT}

    monkeypatch.setattr(cs, "_capture_arrival", fake)
    s = registry(); t = _no_arrival(s, 881030)
    cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot"); s.commit()
    asyncio.run(cs._capture_and_store_arrival(t.id, t.asset, "Futures", AT))  # the stale first capture finishes late
    assert _fresh(s, t).arrival_price is None
    asyncio.run(cs._capture_and_store_arrival(t.id, t.asset, "Spot", AT))
    assert _fresh(s, t).arrival_price == Decimal("60990") and seen == ["Futures", "Spot"]


def test_a_closed_trade_cannot_be_flipped_by_a_stale_button(registry, calls):
    from capitalguard.infrastructure.db.models import UserTradeStatusEnum
    s = registry(); t = _row(s, 881040)
    s.query(UserTrade).filter_by(id=t.id).update({"status": UserTradeStatusEnum.CLOSED}); s.commit()
    assert cs.confirm_user_trade_market(s, t.user_id, t.id, "Spot") == {"ok": False, "reason": "closed"}
    t = _fresh(s, t)
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", True, Decimal("100")) and calls == []
