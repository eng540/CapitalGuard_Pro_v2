from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBPoint, StageBSeries, verify_stage_b_eligibility_boundary,
)

SERIES = StageBSeries('fixture', 'Spot', 'BTCUSDT', 'TRADE', 1)
BEFORE = StageBPoint(SERIES, 10, Decimal('94'), 99)
AFTER = StageBPoint(SERIES, 11, Decimal('100'), 100)


def _check(**changed):
    args = dict(series=SERIES, eligible_at_ms=100, prior=BEFORE, first_eligible=AFTER)
    return verify_stage_b_eligibility_boundary(**(args | changed))


@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('seq', [0, 10])
@pytest.mark.parametrize('first_time', [100, 101])
def test_adjacent_points_can_bracket_one_original_boundary(market, seq, first_time):
    series = replace(SERIES, market=market)
    before = replace(BEFORE, series=series, sequence=seq)
    after = replace(AFTER, series=series, sequence=seq+1, venue_ts_ms=first_time)
    proof = _check(series=series, prior=before, first_eligible=after)
    assert proof == StageBEligibilityBoundary(before, after)
    assert proof.exclusive_cut == seq


@pytest.mark.parametrize('changed', [
    dict(prior=None), dict(first_eligible=None), dict(eligible_at_ms=True), dict(eligible_at_ms=100.0),
    dict(prior=replace(BEFORE, venue_ts_ms=100)), dict(prior=replace(BEFORE, venue_ts_ms=101)),
    dict(first_eligible=replace(AFTER, venue_ts_ms=99)), dict(first_eligible=replace(AFTER, sequence=12)),
    dict(first_eligible=replace(AFTER, sequence=11.0)), dict(prior=replace(BEFORE, price=Decimal('NaN'))),
    dict(first_eligible=replace(AFTER, series=replace(SERIES, market='Futures'))),
    dict(prior=replace(BEFORE, series=replace(SERIES, generation=2))),
])
def test_later_or_ambiguous_observations_do_not_prove_the_original_cut(changed):
    assert _check(**changed) is None


def test_attested_cut_does_not_make_a_later_incomplete_batch_eligible():
    from capitalguard.application.services.native_stage_b_recovery import verify_stage_b_continuity

    proof = _check()
    assert proof is not None
    late = replace(AFTER, sequence=12, venue_ts_ms=101)
    args = dict(series=SERIES, eligible_at_ms=100, after=proof.exclusive_cut, through=12)
    assert verify_stage_b_continuity(**args, points=(late,)) is None
    recovered = verify_stage_b_continuity(**args, points=(late, proof.first_eligible))
    assert recovered is not None and recovered.points == (proof.first_eligible, late)
