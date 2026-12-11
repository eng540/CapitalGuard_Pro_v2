"""Executable proposal for Stage B, not a test of native wiring or durability."""
from dataclasses import dataclass, replace

import pytest


@dataclass(frozen=True)
class _Accepted:
    revision: int
    source: str
    generation: int
    intended_start: int = 100
    floor: int | None = None
    checkpoint: int | None = None


def _accept(existing, *, revision, source, generation):
    # Delivery status and destination count are deliberately not inputs.
    candidate = _Accepted(revision, source, generation)
    if existing is None:
        return candidate
    if (existing.revision, existing.source, existing.generation) != (revision, source, generation):
        raise ValueError("contract conflict")
    return existing


def _attach_floor(accepted, *, revision, source, generation, cursor, attested, cut_after_commit, proven_no_eligible_points=False):
    if not attested or not cut_after_commit:
        return accepted
    if (accepted.revision, accepted.source, accepted.generation) != (revision, source, generation):
        return accepted
    if cursor != accepted.intended_start and not proven_no_eligible_points:
        return accepted
    if accepted.floor is not None:
        return accepted
    return replace(accepted, floor=cursor, checkpoint=cursor)


def _contiguous_prefix(state, ids):
    if state.checkpoint is None:
        return ()
    pending = set(ids)
    prefix = []
    cursor = state.checkpoint + 1
    while cursor in pending:
        prefix.append(cursor)
        cursor += 1
    return tuple(prefix)


def _observations_from_one_series(available):
    prices = {}
    for sequence, price in available:
        if sequence in prices and prices[sequence] != price:
            return None
        prices[sequence] = price
    return prices


@pytest.mark.parametrize("delivery", [(), ("queued",), ("failed",), ("unknown", "sent"), ("sent",)])
def test_native_contract_commit_is_independent_of_delivery_and_never_upgrades_delivery(delivery):
    snapshot = {"native": None, "delivery": delivery}
    new = _accept(snapshot["native"], revision=1, source="spot", generation=3)
    accepted_snapshot = {**snapshot, "native": new}
    assert accepted_snapshot == {"native": _Accepted(1, "spot", 3), "delivery": delivery}
    assert not _contiguous_prefix(new, [100, 101])


def test_revision_conflict_fails_and_acceptance_retry_does_not_erase_a_floor():
    existing = _Accepted(revision=1, source="spot", generation=3, floor=100, checkpoint=102)
    assert _accept(existing, revision=1, source="spot", generation=3) is existing
    with pytest.raises(ValueError, match="contract conflict"):
        _accept(existing, revision=2, source="spot", generation=3)


@pytest.mark.parametrize("change", [dict(attested=False), dict(cut_after_commit=False), dict(source="usdm"),
                                    dict(generation=4), dict(revision=2)])
def test_unproven_or_mixed_cut_leaves_source_pending(change):
    existing = _Accepted(1, "spot", 3)
    args = dict(revision=1, source="spot", generation=3, cursor=100, attested=True, cut_after_commit=True)
    assert _attach_floor(existing, **{**args, **change}) is existing


def test_floor_is_exclusive_fixed_and_checkpoint_does_not_jump_over_late_point():
    accepted = _Accepted(1, "spot", 3)
    args = dict(revision=1, source="spot", generation=3, attested=True, cut_after_commit=True)
    original = _attach_floor(accepted, cursor=100, **args)
    assert original.floor == original.checkpoint == 100
    assert _attach_floor(original, cursor=105, **args) is original
    assert _contiguous_prefix(original, [100, 103, 101, 101]) == (101,)
    checkpoint = replace(original, checkpoint=101)
    assert _contiguous_prefix(checkpoint, [103, 100, 101, 103]) == ()
    assert _contiguous_prefix(checkpoint, [103, 102, 101, 103]) == (102, 103)
    recovered = replace(checkpoint, checkpoint=103)
    assert recovered.floor == 100
    assert _contiguous_prefix(recovered, [101, 102, 103]) == ()


def test_delayed_valid_floor_cannot_discard_unverified_original_interval():
    accepted = _Accepted(1, "spot", 3)
    args = dict(revision=1, source="spot", generation=3, cursor=105, attested=True, cut_after_commit=True)
    assert _attach_floor(accepted, **args) is accepted
    later = _attach_floor(accepted, **args, proven_no_eligible_points=True)
    assert (later.intended_start, later.floor, later.checkpoint) == (100, 105, 105)
    # When eligible points existed, proof must instead recover from the original floor.
    original = _attach_floor(accepted, **{**args, "cursor": 100})
    assert _contiguous_prefix(original, [105, 104, 101]) == (101,)


@pytest.mark.parametrize("kind,points,expected", [
    ("LIMIT", [(101, 88), (102, 100), (103, 89)], (("CANCEL", 101, None),)),
    ("LIMIT", [(101, 105), (102, 100), (103, 89)], (("ENTRY", 102, 100), ("STOP", 103, 90))),
    ("BREAKOUT", [(101, 88), (102, 105), (103, 89)], (("ENTRY", 102, 100), ("STOP", 103, 90))),
    ("BREAKOUT", [(101, 105), (102, 100), (103, 89)], (("ENTRY", 102, 100), ("STOP", 103, 90))),
])
def test_missing_prefix_blocks_later_touch_and_stop_until_ordered_recovery(kind, points, expected):
    from decimal import Decimal

    from capitalguard.application.services import native_stage_b_evidence as alerts

    def outcome(available):
        # Fixture-only: independent written levels and ordered outcomes; full recompute
        # here stands in for loading committed evidence after a restart, not a DB test.
        state = _Accepted(1, "spot", 3, floor=100, checkpoint=100)
        prices = _observations_from_one_series(available)
        if prices is None:
            return ()
        prefix = _contiguous_prefix(state, prices)
        events, previous, pre_entry_stop = [], None, None
        for seq in prefix:
            price = prices[seq]
            if events:
                if events[-1][0] == "ENTRY" and price <= 90:
                    events.append(("STOP", seq, 90))
                continue
            if price <= 90 and pre_entry_stop is None:
                pre_entry_stop = seq
            crossed = False
            if kind == "BREAKOUT" and previous is not None:
                left = alerts._BreakoutTradePoint("binance-spot-aggtrade", "Spot", "BTCUSDT", "TRADE",
                                                  previous, 1000, Decimal(prices[previous]))
                right = replace(left, sequence=seq, price=Decimal(price))
                crossed = alerts._has_native_breakout_cross_without_touch(
                    left, right, symbol="BTCUSDT", market="Spot", source="binance-spot-aggtrade",
                    eligible_at_ms=1000, side="LONG", entry=Decimal(100), order_kind=kind,
                )
            if price == 100 or crossed:
                proof = alerts._ProvenEventOrder(pre_entry_stop, seq) if pre_entry_stop else None
                if alerts._native_pre_entry_stop_invalidates(new_policy=True, order_kind=kind, proof=proof):
                    events.append(("CANCEL", pre_entry_stop, None))
                else:
                    events.append(("ENTRY", seq, 100))
            previous = seq
        return tuple(events)

    assert outcome(points[1:]) == ()  # later exact touch or stop cannot authorize skipping the gap
    assert outcome(points) == expected
    assert outcome(points[1:] + points[:1] + points[1:]) == expected


@pytest.mark.parametrize("points", [
    [(101, 88), (102, 100), (103, 89)],
    [(101, 98), (102, 105), (103, 89)],
])
def test_conflicting_point_for_same_sequence_is_not_resolved_by_arrival_order(points):
    # The fixture assumes one approved source and one generation. A conflicting
    # duplicate cannot be resolved by taking whichever value arrived last.
    conflict = [(101, 101)]
    assert _observations_from_one_series(points + points) == dict(points)
    assert _observations_from_one_series(points + conflict) is None
    assert _observations_from_one_series(conflict + points) is None
