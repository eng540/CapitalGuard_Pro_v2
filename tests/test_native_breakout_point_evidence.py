"""Independent expectations for the native no-touch BREAKOUT evidence gate only."""
from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services import native_stage_b_evidence as alerts


@pytest.mark.parametrize(
    "side, before, after, qualifies",
    [("LONG", "98", "102", True), ("SHORT", "102", "98", True),
     ("LONG", "102", "98", False), ("SHORT", "98", "102", False),
     ("LONG", "102", "103", False), ("SHORT", "98", "97", False),
     ("LONG", "98", "100", False), ("SHORT", "102", "100", False),
     ("UNKNOWN", "98", "102", False)],
)
def test_only_correct_direction_strict_cross_proves_no_touch(side, before, after, qualifies):
    left = _point(price=before)
    right = replace(left, sequence=51, venue_ts_ms=1000, price=Decimal(after))
    assert _qualifies(left, right, side=side) is qualifies


def _point(price="98"):
    return alerts._BreakoutTradePoint(source="binance-um-futures-aggtrade", market="Futures", symbol="BTCUSDT",
                                      price_type="TRADE", sequence=50, venue_ts_ms=1000, price=Decimal(price))


def _qualifies(left, right, side="LONG", kind="BREAKOUT", contract=None):
    payload = dict(symbol="BTCUSDT", market="Futures", source="binance-um-futures-aggtrade", eligible_at_ms=1000,
                   side=side, entry=Decimal("100"), order_kind=kind)
    payload.update(contract or {})
    return alerts._has_native_breakout_cross_without_touch(left, right, **payload)


@pytest.mark.parametrize("left_changes,right_changes", [
    ({}, {"sequence": 52}), ({}, {"sequence": 50}), ({}, {"sequence": 49}),
    ({}, {"sequence": True}), ({"venue_ts_ms": 999}, {}), ({"venue_ts_ms": 1002}, {}),
    ({}, {"venue_ts_ms": None}), ({}, {"source": "binance-spot-aggtrade"}), ({}, {"market": "Spot"}),
    ({}, {"symbol": "ETHUSDT"}), ({}, {"price_type": "MARK"}), ({}, {"price_type": "OHLC"}),
    ({}, {"price": Decimal("NaN")}), ({}, {"price": Decimal("Infinity")}),
    ({"price": Decimal("0")}, {}), ({}, {"price": None}),
])
def test_bad_identity_sequence_time_or_point_never_proves_entry(left_changes, right_changes):
    left = replace(_point(), **left_changes)
    right = replace(_point("102"), **{**dict(sequence=51, venue_ts_ms=1001), **right_changes})
    assert not _qualifies(left, right)


@pytest.mark.parametrize("kind", ["LIMIT", "MARKET", "STOP_MARKET", "UNKNOWN", None])
def test_other_or_missing_type_never_uses_this_gate(kind):
    assert not _qualifies(_point(), replace(_point("102"), sequence=51), kind=kind)


def test_cross_market_series_must_be_explicit_and_supported_on_both_points():
    left = replace(_point(), market="Spot", source="binance-spot-aggtrade")
    right = replace(left, sequence=51, price=Decimal("102"))
    assert _qualifies(left, right, contract=dict(market="Spot", source="binance-spot-aggtrade"))
    assert not _qualifies(left, right, contract=dict(market="Futures", source="binance-spot-aggtrade"))
    assert not _qualifies(left, right, contract=dict(market="Spot", source="binance-spot-aggtrade", eligible_at_ms=None))


@pytest.mark.parametrize("policy,kind,stop,entry,outcome", [
    (True, "BREAKOUT", 50, None, False), (True, "BREAKOUT", 50, 51, False),
    (True, "LIMIT", 50, 51, True), (True, "LIMIT", 51, 50, False),
    (True, "LIMIT", 50, 50, False), (True, "LIMIT", None, 51, False),
    (True, "LIMIT", 50, None, False), (True, "LIMIT", True, 51, False),
    (True, "LIMIT", 50, 51.0, False), (False, "LIMIT", 50, 51, False),
    (True, "UNKNOWN", 50, 51, False), (True, "STOP_MARKET", 50, 51, False),
    (True, "MARKET", 50, 51, False),
])
def test_pre_entry_stop_rule_requires_explicit_policy_and_proven_order(policy, kind, stop, entry, outcome):
    proof = alerts._ProvenEventOrder(stop_sequence=stop, entry_sequence=entry) if stop is not None else None
    assert alerts._native_pre_entry_stop_invalidates(new_policy=policy, order_kind=kind, proof=proof) is outcome


@pytest.mark.parametrize("side,before,after", [("LONG", "96", "104"), ("SHORT", "104", "96")])
def test_both_crossing_points_must_be_at_or_above_explicit_time_floor(side, before, after):
    left = replace(_point(before), venue_ts_ms=1001)
    right = replace(_point(after), sequence=51, venue_ts_ms=1002)
    # A gap or one point from before the floor does not become proof because the later point qualifies.
    assert _qualifies(left, right, side=side, contract={"eligible_at_ms": 1001})
    assert not _qualifies(left, right, side=side, contract={"eligible_at_ms": 1002})
    assert not _qualifies(left, replace(right, sequence=52), side=side, contract={"eligible_at_ms": 1001})
    # These fixture assumptions exercise an explicit time bound; they do not select the runtime anchor.


@pytest.mark.parametrize("entry", [None, Decimal("0"), Decimal("NaN"), Decimal("Infinity"), "100"])
def test_non_decimal_or_invalid_entry_is_never_a_level(entry):
    assert not _qualifies(_point(), replace(_point("102"), sequence=51), contract={"entry": entry})
