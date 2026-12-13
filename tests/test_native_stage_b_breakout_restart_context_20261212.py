"""Synthetic seam from the ordered verifier to the real directional predicate."""
from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_evidence import (
    _BreakoutTradePoint, _has_native_breakout_cross_without_touch,
)
from tests.stage_b_typed_verifier import Point, Request, verify


SOURCE = 'binance-spot-aggtrade'
SERIES = (SOURCE, 'Spot', 'BTCUSDT', 'TRADE', 1)


def _crosses(verified, side, *, eligible_at_ms=1000):
    if verified is None:
        return ()
    context = (verified.predecessor,) if verified.predecessor is not None else ()
    candidates = context + verified.points
    parsed = tuple(_BreakoutTradePoint(*p.series[:4], p.sequence, p.venue_ts_ms, p.price) for p in candidates)
    return tuple(right.sequence for left, right in zip(parsed, parsed[1:])
                 if _has_native_breakout_cross_without_touch(
                     left, right, symbol=left.symbol, market=left.market, source=left.source,
                     eligible_at_ms=eligible_at_ms, side=side, entry=Decimal(100), order_kind='BREAKOUT',
                 ))


@pytest.mark.parametrize('side,prices', [('LONG', ('97','103','104')), ('SHORT', ('103','97','96'))])
@pytest.mark.parametrize('checkpoint', [100, 101, 102, 103])
def test_split_prefix_and_resume_match_the_uninterrupted_breakout(side, prices, checkpoint):
    points = tuple(Point(SERIES, sequence, Decimal(price), 1000 + sequence - 101) for sequence, price in enumerate(prices, 101))
    request = Request(SERIES, 100, True, 100, 103, points, eligible_at_ms=1000)
    prefix = verify(replace(request, through=checkpoint, points=tuple(p for p in points if p.sequence <= checkpoint)))
    resumed = verify(replace(request, checkpoint=checkpoint, points=tuple(reversed(points)) + (points[0],)))
    assert prefix is not None and resumed is not None and resumed.cut == 100
    assert all(p.sequence > checkpoint for p in resumed.points)
    assert (resumed.predecessor.sequence if resumed.predecessor else None) == (checkpoint if checkpoint > 100 else None)
    assert _crosses(prefix, side) + _crosses(resumed, side) == _crosses(verify(request), side) == (102,)


@pytest.mark.parametrize('mutated', ['missing', 'conflicting', 'wrong-generation'])
def test_restart_does_not_create_a_predecessor_from_unverified_history(mutated):
    points = tuple(Point(SERIES, n, Decimal(p), 1000 + n - 101) for n,p in [(101,'97'), (102,'103')])
    request = Request(SERIES, 100, True, 100, 102, points, checkpoint=101, eligible_at_ms=1000)
    if mutated == 'missing':
        request = replace(request, points=points[1:])
    elif mutated == 'conflicting':
        request = replace(request, points=points + (replace(points[0], price=Decimal('105')),))
    else:
        request = replace(request, points=(replace(points[0], series=SERIES[:-1]+(2,)), points[1]))
    assert verify(request) is None and _crosses(verify(request), 'LONG') == ()



@pytest.mark.parametrize('timestamps,proven', [((1000,1000),True), ((999,1001),False),
                                               ((1001,1000),False), ((None,1001),False)])
def test_checkpoint_context_preserves_source_time_not_a_synthetic_timestamp(timestamps, proven):
    points = tuple(Point(SERIES, n, Decimal(p), t) for (n,p),t in zip([(101,'97'), (102,'103')], timestamps))
    verified = verify(Request(SERIES, 100, True, 100, 102, points, checkpoint=101, eligible_at_ms=1000))
    assert _crosses(verified, 'LONG') == ((102,) if proven else ())
    if proven:
        assert verified.predecessor.venue_ts_ms == verified.points[0].venue_ts_ms == 1000
    else:
        assert verified is None


def test_same_sequence_different_reported_source_time_is_conflicting():
    points = (Point(SERIES, 101, Decimal(97), 1000), Point(SERIES, 102, Decimal(103), 1002))
    conflicting = replace(points[0], venue_ts_ms=1001)
    assert verify(Request(SERIES, 100, True, 100, 102, points + (conflicting,),
                          checkpoint=101, eligible_at_ms=1000)) is None
