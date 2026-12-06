"""H2 (owner approved): STOP_MARKET activates when price crosses entry in the stop direction
(LONG: price >= entry, SHORT: price <= entry); LIMIT is unchanged. The activation price is the first observed price
meeting the condition (entry when the tick range crosses it, the nearest observed bound on a gap). STOP activation
and an SL/TP jump in one tick are processed in one pass: activate first, then SL/TP."""
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import OrderTypeEnum as O, RecommendationStatusEnum as R


class _Life:
    def __init__(self):
        self.activations, self.tps, self.inval = [], [], []

    async def process_activation_event(self, item_id, activation_price=None, late=False):
        self.activations.append((item_id, activation_price, late))

    async def process_invalidation_event(self, item_id):
        self.inval.append(item_id)

    async def process_tp_hit_event(self, item_id, i, price):
        self.tps.append((item_id, i, price))


def _svc():
    s = AlertService.__new__(AlertService)
    s.lifecycle_service = _Life()
    s._mark_mutated = lambda t: None
    return s


def _rec(side, order, entry, sl, tps=("0",)):
    return {"id": 1, "item_type": "recommendation", "status": R.PENDING, "side": side, "order_type": order,
            "entry": D(entry), "stop_loss": D(sl), "targets": [{"price": D(t)} for t in tps], "processed_events": set()}


def _run(s, rec, high, low, close=None):
    return asyncio.run(s._evaluate_core_triggers(rec, D(high), D(low), None if close is None else D(close)))


# LONG STOP entry 100 sl 90: activates when price >= 100
@pytest.mark.parametrize("high,low,expect", [
    ("99", "95", None),            # untouched
    ("100", "98", D("100")),       # exact touch
    ("102", "98", D("100")),       # cross inside the tick
    ("105", "103", D("103")),      # gap above entry: first observed price (nearest bound)
])
def test_long_stop_activation(high, low, expect):
    s = _svc()
    s._first_eval_done = {("recommendation", 1)}  # not the first evaluation after start
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), high, low)
    got = [(p) for (_i, p, _l) in s.lifecycle_service.activations]
    assert got == ([] if expect is None else [expect])


@pytest.mark.parametrize("high,low,expect", [
    ("105", "101", None),
    ("102", "100", D("100")),
    ("102", "98", D("100")),
    ("97", "95", D("97")),
])
def test_short_stop_activation(high, low, expect):
    s = _svc()
    s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("SHORT", O.STOP_MARKET, "100", "110", ("90",)), high, low)
    got = [p for (_i, p, _l) in s.lifecycle_service.activations]
    assert got == ([] if expect is None else [expect])


def test_limit_semantics_unchanged():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.LIMIT, "100", "90"), "99", "95")     # LIMIT LONG: low <= entry activates
    assert len(s.lifecycle_service.activations) == 1
    s2 = _svc(); s2._first_eval_done = {("recommendation", 1)}
    _run(s2, _rec("LONG", O.LIMIT, "100", "90"), "105", "103")  # above entry: not a LIMIT LONG touch
    assert s2.lifecycle_service.activations == []


def test_gap_and_first_evaluation_are_flagged_late():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "102", "98")
    assert s.lifecycle_service.activations[0][2] is False          # clean cross at entry
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "105", "103")
    assert s.lifecycle_service.activations[0][2] is True           # gap
    s = _svc()
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "102", "98")
    assert s.lifecycle_service.activations[0][2] is True           # first evaluation after process start


def test_stop_activation_and_tp_jump_in_one_tick_same_pass():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    _run(s, _rec("LONG", O.STOP_MARKET, "100", "90", ("110",)), "112", "99")
    assert len(s.lifecycle_service.activations) == 1
    assert s.lifecycle_service.tps == [(1, 1, D("110"))]


def test_stop_activation_and_sl_jump_in_one_tick_activates_then_closes():
    s = _svc(); s._first_eval_done = {("recommendation", 1)}
    acts = _run(s, _rec("LONG", O.STOP_MARKET, "100", "90"), "101", "85", "88")
    assert len(s.lifecycle_service.activations) == 1 and s.lifecycle_service.inval == []
    assert [(a.reason) for a in acts] == ["SL_HIT"]
