"""Candidate entry is not activation; no source approval or live paths here."""
from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_evidence import (
    StageBEntryEvidence, find_stage_b_entry_evidence,
)
from capitalguard.application.services.native_stage_b_recovery import StageBPoint, StageBSeries

SERIES = StageBSeries('fixture', 'Spot', 'BTCUSDT', 'TRADE', 3)


def _evidence(prices, *, series=SERIES, **changes):
    points = tuple(StageBPoint(series, seq, Decimal(price), 10 + seq)
                   for seq, price in enumerate(prices, 21))
    args = dict(series=series, eligible_at_ms=31, after=20, through=20 + len(points),
                points=points, side='LONG', entry=Decimal('100'), order_kind='BREAKOUT')
    return points, find_stage_b_entry_evidence(**(args | changes))


@pytest.mark.parametrize('kind', ['BREAKOUT', 'LIMIT'])
@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('side', ['LONG', 'SHORT'])
def test_exact_point_proves_touch_under_either_explicit_kind(kind, market, side):
    points, result = _evidence(('100', '95'), series=replace(SERIES, market=market), order_kind=kind, side=side)
    assert result == StageBEntryEvidence(points[0], Decimal('100'), exact_touch=True)


@pytest.mark.parametrize('side,prices', [('LONG', ('95', '103', '100')), ('SHORT', ('103', '95', '100'))])
def test_first_valid_cross_uses_written_price_and_limit_waits_for_exact_touch(side, prices):
    pts, result = _evidence(prices, side=side)
    assert result == StageBEntryEvidence(pts[1], Decimal('100'), exact_touch=False)
    assert result.observation.price != result.written_price
    _, limit = _evidence(prices, side=side, order_kind='LIMIT')
    assert limit == StageBEntryEvidence(pts[2], Decimal('100'), exact_touch=True)
    _, unordered = _evidence(prices, side=side, points=(pts[2], pts[1], pts[0], pts[2]))
    assert unordered == result


@pytest.mark.parametrize('side,prices', [('SHORT', ('95', '103')), ('LONG', ('103', '95'))])
def test_opposite_direction_or_single_far_side_point_is_not_entry(side, prices):
    assert _evidence(prices, side=side)[1] is None
    assert _evidence(prices[1:], side=side)[1] is None


@pytest.mark.parametrize('kind', ['MARKET', 'STOP_MARKET', None, 'UNKNOWN'])
def test_never_infer_native_type(kind):
    assert _evidence(('95', '100', '103'), order_kind=kind)[1] is None


@pytest.mark.parametrize('kind', ['LIMIT', 'BREAKOUT'])
def test_later_touch_cannot_hide_missing_or_conflicting_predecessor(kind):
    pts, _ = _evidence(('95', '97', '100'))
    assert _evidence(('95', '97', '100'), order_kind=kind, points=pts[1:])[1] is None
    conflict = replace(pts[0], price=Decimal(96))
    assert _evidence(('95', '97', '100'), order_kind=kind, points=(conflict, *pts))[1] is None


@pytest.mark.parametrize('price_type', ['OHLC', 'MARK', 'INDEX'])
def test_non_trade_observation_cannot_supply_an_exact_touch(price_type):
    assert _evidence(('100',), series=replace(SERIES, price_type=price_type))[1] is None
