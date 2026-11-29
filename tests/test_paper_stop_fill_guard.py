"""Prospective paper stop fill: never better than the stop. TP/entry untouched."""
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum as R

F = AlertService._paper_stop_fill


@pytest.mark.parametrize("side,stop,obs,exp", [
    ("LONG", "100", "95", "95"),    # gap through the stop: worse fill
    ("LONG", "100", "99", "99"),
    ("LONG", "100", "101", "100"),  # wick only, close back above: stop level
    ("LONG", "100", "100", "100"),
    ("SHORT", "100", "105", "105"),
    ("SHORT", "100", "101", "101"),
    ("SHORT", "100", "99", "100"),
    ("SHORT", "100", "100", "100"),
])
def test_fill_never_better_than_stop(side, stop, obs, exp):
    assert F(side, D(stop), D(obs)) == D(exp)


@pytest.mark.parametrize("obs", [None, D("NaN"), D("0"), D("-1"), D("Infinity")])
def test_unusable_observed_falls_back_to_stop(obs):
    assert F("LONG", D("100"), obs) == D("100")
    assert F("SHORT", D("100"), obs) == D("100")


def test_unknown_side_returns_stop():
    assert F(None, D("100"), D("90")) == D("100")


class _Life:
    def __init__(self):
        self.sl = []

    async def process_user_trade_sl_hit_event(self, item_id, price):
        self.sl.append((item_id, price))


def _svc():
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    return s


def _rec(side, entry, sl, tps=()):
    return {"id": 1, "item_type": "recommendation", "status": R.ACTIVE, "side": side,
            "entry": D(entry), "stop_loss": D(sl), "targets": [{"price": t} for t in tps],
            "processed_events": set()}


def test_be_stop_above_market_no_fictitious_win():
    # LONG entry 100, BE stop 100.05; market falls to 99.00 -> fill 99.00 (a loss), not 100.05.
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "100.05"), D("100.4"), D("98.9"), D("99.00")))
    assert [(a.reason, a.price) for a in acts] == [("SL_HIT", D("99.00"))]


def test_wick_through_stop_close_above_fills_at_stop():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("94"), D("98")))
    assert acts[0].price == D("95")


def test_short_gap_up_fills_worse():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("SHORT", "100", "105"), D("108"), D("100"), D("107")))
    assert acts[0].price == D("107")


def test_missing_close_keeps_stop_level_backward_compatible():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("90")))
    assert acts[0].price == D("95")


def test_no_stop_touch_no_close_and_tp_path_unchanged():
    s = _svc()
    acts = asyncio.run(s._evaluate_core_triggers(_rec("LONG", "100", "95"), D("101"), D("96"), D("97")))
    assert acts == []


def test_user_trade_sl_uses_same_fill():
    s = _svc()
    t = {"id": 7, "item_type": "user_trade", "status": __import__("capitalguard.infrastructure.db.models", fromlist=["x"]).UserTradeStatusEnum.ACTIVATED,
         "side": "LONG", "entry": D("100"), "stop_loss": D("95"), "targets": [], "processed_events": set()}
    asyncio.run(s._evaluate_core_triggers(t, D("101"), D("90"), D("92")))
    assert s.lifecycle_service.sl == [(7, D("92"))]
