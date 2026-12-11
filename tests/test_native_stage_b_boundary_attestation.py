"""Isolated contract for the asserted empty-prefix interval, not a venue attestor."""
from dataclasses import replace
from decimal import Decimal

import pytest

from tests.stage_b_typed_verifier import EmptyInterval, Point, Request, verify


SERIES = ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 1)


def _candidate(**updates):
    args = dict(original=100, committed_cut=None, requested=103, series=SERIES,
                certificate=EmptyInterval(SERIES, 100, 100, 103, True), observed=(104,),
                original_proven=True)
    args.update(updates)
    observed = args.pop('observed')
    requested = args['requested']
    result = verify(Request(**args, through=max([requested, *observed]),
                            points=tuple(Point(SERIES, seq, Decimal(100)) for seq in observed)))
    return result.cut if result is not None else None


def test_attested_empty_prefix_covers_only_after_original_eligibility():
    assert _candidate() == 103
    assert _candidate(committed_cut=103) == 103
    assert _candidate(requested=100, certificate=None, observed=()) == 100


@pytest.mark.parametrize('change', [dict(verified=False), dict(original_cut=99), dict(covered_after=99),
                                    dict(covered_after=101), dict(covered_through=102),
                                    dict(covered_through=104), dict(eligible_ids=(102,)),
                                    dict(series=SERIES[:-1] + (2,))])
def test_empty_prefix_requires_matching_verified_interval_and_no_eligible_ids(change):
    cert = EmptyInterval(SERIES, 100, 100, 103, True)
    assert _candidate(certificate=replace(cert, **change)) is None


@pytest.mark.parametrize('updates', [dict(requested=99), dict(committed_cut=104), dict(committed_cut=100),
                                     dict(observed=(101, 104)), dict(observed=(103, 104)), dict(certificate=None),
                                     dict(original_proven=False)])
def test_boundary_rollback_replacement_or_conflict_never_resumes(updates):
    assert _candidate(**updates) is None


def test_exact_empty_interval_does_not_certify_a_missing_suffix():
    assert _candidate(observed=(105,)) is None
    assert _candidate(observed=(105, 104, 104)) == 103
