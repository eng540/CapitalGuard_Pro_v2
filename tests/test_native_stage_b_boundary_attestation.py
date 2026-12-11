"""Isolated contract for the asserted empty-prefix interval, not a venue attestor."""
from dataclasses import dataclass, replace

import pytest


SERIES = ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 1)


@dataclass(frozen=True)
class _EmptyPrefix:
    series: tuple
    original_cut: int
    covered_after: int
    covered_through: int
    verified: bool
    eligible_ids: tuple = ()


def _resume_cut(*, original, committed_cut, requested, series, certificate, observed):
    """Return only a proven cut; never mutate original or regress a committed cut."""
    if requested < original or (committed_cut is not None and requested != committed_cut):
        return None
    if requested == original:
        return original
    if (certificate is None or certificate.verified is not True or certificate.series != series
            or certificate.original_cut != original or certificate.covered_after != original
            or certificate.covered_through != requested or certificate.eligible_ids
            or any(original < seq <= requested for seq in observed)):
        return None
    return requested


def _candidate(**updates):
    args = dict(original=100, committed_cut=None, requested=103, series=SERIES,
                certificate=_EmptyPrefix(SERIES, 100, 100, 103, True), observed=(104,))
    return _resume_cut(**{**args, **updates})


def test_attested_empty_prefix_covers_only_after_original_eligibility():
    assert _candidate() == 103
    assert _candidate(committed_cut=103) == 103
    assert _candidate(requested=100, certificate=None) == 100


@pytest.mark.parametrize('change', [dict(verified=False), dict(original_cut=99), dict(covered_after=99),
                                    dict(covered_after=101), dict(covered_through=102),
                                    dict(covered_through=104), dict(eligible_ids=(102,)),
                                    dict(series=SERIES[:-1] + (2,))])
def test_empty_prefix_requires_matching_verified_interval_and_no_eligible_ids(change):
    cert = _EmptyPrefix(SERIES, 100, 100, 103, True)
    assert _candidate(certificate=replace(cert, **change)) is None


@pytest.mark.parametrize('updates', [dict(requested=99), dict(committed_cut=104), dict(committed_cut=100),
                                     dict(observed=(101, 104)), dict(observed=(103, 104)), dict(certificate=None)])
def test_boundary_rollback_replacement_or_conflict_never_resumes(updates):
    assert _candidate(**updates) is None
