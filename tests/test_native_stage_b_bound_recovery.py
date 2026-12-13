from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_recovery import (
    StageBContinuity, StageBEligibilityBoundary, StageBPoint, StageBRecoveryWindow,
    StageBSeries, StageBStoredAcceptance, recover_stage_b_acceptance,
)

SERIES = StageBSeries('fixture', 'Spot', 'BTCUSDT', 'TRADE', 1)
POINTS = tuple(StageBPoint(SERIES, n, Decimal(n), n + 90) for n in (10, 11, 12, 13))
PRIOR, FIRST, SECOND, LAST = POINTS
STORED = StageBStoredAcceptance('rev1', 101, SERIES, StageBEligibilityBoundary(PRIOR, FIRST))
WINDOW = StageBRecoveryWindow('rev1', 101, SERIES, 13)


def _recover(**changed):
    args = dict(stored=STORED, window=WINDOW, points=(FIRST, SECOND, LAST))
    return recover_stage_b_acceptance(**(args | changed))


@pytest.mark.parametrize('checkpoint,n', [(None, 0), (FIRST, 1), (SECOND, 2), (LAST, 3)])
def test_resume_emits_only_suffix_of_bound_original_prefix(checkpoint, n):
    assert _recover(points=(LAST, FIRST, FIRST, SECOND), checkpoint=checkpoint) == StageBContinuity(
        (FIRST, SECOND, LAST)[n:], checkpoint,
    )
    assert _recover(points=(SECOND, LAST), checkpoint=checkpoint) is None


@pytest.mark.parametrize('replacement', [replace(FIRST, price=Decimal('99')), replace(FIRST, venue_ts_ms=102)])
@pytest.mark.parametrize('checkpoint', [None, SECOND, LAST])
def test_matching_sequence_cannot_substitute_price_or_time_of_first_eligible_point(replacement, checkpoint):
    assert _recover(points=(replacement, SECOND, LAST), checkpoint=checkpoint) is None


@pytest.mark.parametrize('changed', [dict(revision='rev2'), dict(eligible_at_ms=100), dict(eligible_at_ms=101.0),
                                     dict(series=replace(SERIES, market='Futures')),
                                     dict(series=replace(SERIES, generation=True)), dict(through=13.0),
                                     dict(through=10), dict(through=14)])
def test_window_cannot_change_stored_binding_or_infer_horizon(changed):
    assert _recover(window=replace(WINDOW, **changed)) is None


def test_neither_the_latest_available_point_nor_checkpoint_certifies_the_horizon():
    assert _recover(points=(FIRST, SECOND), checkpoint=SECOND) is None
    assert _recover(points=(FIRST, LAST), checkpoint=LAST) is None
    assert _recover(points=(FIRST, SECOND, LAST), checkpoint=replace(SECOND, price=Decimal('100'))) is None
    assert _recover(checkpoint=PRIOR) is None


def test_noncanonical_saved_bracket_is_rejected_before_recovering_points():
    bracket = StageBEligibilityBoundary(replace(PRIOR, venue_ts_ms=101), FIRST)
    assert _recover(stored=replace(STORED, original=bracket)) is None
