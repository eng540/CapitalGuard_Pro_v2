"""Exercise isolated recovery with synthetic series; no source is approved here."""
from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_recovery import (
    StageBContinuity, StageBPoint, StageBSeries, verify_stage_b_continuity,
)


SERIES = StageBSeries('fixture', 'Spot', 'BTCUSDT', 'TRADE', 1)
POINTS = tuple(StageBPoint(SERIES, i, Decimal(i), t) for i, t in [(11, 100), (12, 100), (13, 101)])


def _verify(**changes):
    args = dict(series=SERIES, eligible_at_ms=100, after=10, through=13, points=POINTS)
    return verify_stage_b_continuity(**(args | changes))


@pytest.mark.parametrize('checkpoint', [None, *POINTS])
def test_restart_delivers_the_same_sequence_once(checkpoint):
    assert _verify() == StageBContinuity(POINTS)
    length = 0 if checkpoint is None else checkpoint.sequence - 10
    prefix = _verify(through=10 + length, points=POINTS[:length])
    suffix = _verify(points=tuple(reversed(POINTS)) + (POINTS[1],), checkpoint=checkpoint)
    assert prefix == StageBContinuity(POINTS[:length])
    assert suffix == StageBContinuity(POINTS[length:], checkpoint)
    assert prefix.points + suffix.points == POINTS


@pytest.mark.parametrize('start', [10, 13])
def test_only_an_exact_empty_range_is_empty_evidence(start):
    assert _verify(after=start, through=start, points=()) == StageBContinuity(())
    assert _verify(after=start, through=start + 1, points=()) is None


@pytest.mark.parametrize('missing', [0, 1, 2])
def test_gap_cannot_be_bridged_by_persisted_predecessor(missing):
    assert _verify(points=POINTS[:missing] + POINTS[missing + 1:], checkpoint=POINTS[1]) is None


@pytest.mark.parametrize('altered', [dict(price=Decimal('12.5')), dict(venue_ts_ms=101)])
def test_redelivery_does_not_replace_the_durable_predecessor(altered):
    assert _verify(checkpoint=replace(POINTS[1], **altered)) is None


@pytest.mark.parametrize('delta', [
    dict(series=replace(SERIES, source='other')),
    dict(series=replace(SERIES, market='Futures')),
    dict(series=replace(SERIES, symbol='OTHERUSDT')),
    dict(series=replace(SERIES, price_type='MARK')),
    dict(series=replace(SERIES, generation=2)),
    dict(series=replace(SERIES, generation=True)),
    dict(sequence=11.0), dict(venue_ts_ms=99), dict(venue_ts_ms=True),
    dict(price=Decimal('NaN')), dict(price=Decimal('0')),
])
def test_off_contract_point_rejects_the_whole_batch(delta):
    assert _verify(points=(replace(POINTS[0], **delta), *POINTS[1:])) is None


@pytest.mark.parametrize('changed', [replace(POINTS[1], price=Decimal(99)), replace(POINTS[1], venue_ts_ms=101)])
def test_conflicting_duplicate_is_rejected_regardless_of_arrival_order(changed):
    assert _verify(points=(*POINTS, changed)) is None
    assert _verify(points=(changed, *POINTS)) is None


def test_clock_must_not_run_backwards_within_a_contiguous_series():
    assert _verify(points=(replace(POINTS[0], venue_ts_ms=101), *POINTS[1:])) is None


@pytest.mark.parametrize('changed', [dict(after=10.0), dict(through=13.0), dict(eligible_at_ms=0),
                                     dict(through=10**100), dict(series=replace(SERIES, market=''))])
def test_invalid_or_incomplete_boundary_is_not_continuity(changed):
    assert _verify(**changed) is None
