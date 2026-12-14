"""Direct regressions for the reviewer's non-blocking verifier requests."""
from dataclasses import replace
from decimal import Decimal

import pytest

from tests.stage_b_typed_verifier import Point, Request, verify

SERIES = ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 1)
POINTS = tuple(Point(SERIES, i, Decimal('100')) for i in (101, 102, 103))
REQUEST = Request(SERIES, 100, True, 100, 103, POINTS, checkpoint=102)


@pytest.mark.parametrize('mixed', [
    ('binance-um-futures-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 1),
    ('binance-spot-aggtrade', 'Futures', 'BTCUSDT', 'TRADE', 1),
    ('binance-spot-aggtrade', 'Spot', 'ETHUSDT', 'TRADE', 1),
    ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'MARK', 1),
    ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 2),
])
def test_mixed_series_or_generation_fails_even_before_checkpoint(mixed):
    assert verify(replace(REQUEST, points=(replace(POINTS[0], series=mixed), *POINTS[1:]))) is None


def test_conflicting_duplicate_fails_in_either_order_even_before_checkpoint():
    conflict = replace(POINTS[0], price=Decimal('101'))
    for points in (POINTS + (conflict,), (conflict,) + POINTS):
        assert verify(replace(REQUEST, points=points)) is None
    assert verify(replace(REQUEST, points=POINTS + POINTS)).points == POINTS[2:]


@pytest.mark.parametrize('mutations', [dict(points=POINTS[1:]), dict(points=POINTS[2:]),
                                       dict(original_proven=False), dict(checkpoint=104),
                                       dict(checkpoint=99), dict(checkpoint=True)])
def test_checkpoint_cannot_replace_original_proof_or_bridge_a_gap(mutations):
    assert verify(replace(REQUEST, **mutations)) is None


def test_verified_resume_returns_only_suffix_and_does_not_move_floor():
    verified = verify(replace(REQUEST, points=(POINTS[2], POINTS[0], POINTS[1])))
    assert verified.cut == 100
    assert verified.points == POINTS[2:]


@pytest.mark.parametrize('field,value', [('original', False), ('original', Decimal(100)),
                                         ('requested', Decimal(100)), ('through', 103.0),
                                         ('committed_cut', Decimal(100)), ('requested', '100')])
def test_fixture_rejects_coerced_boundaries(field, value):
    assert verify(replace(REQUEST, **{field: value})) is None


@pytest.mark.parametrize('field,value', [('sequence', Decimal(101)), ('sequence', 101.0), ('price', 100)])
def test_fixture_rejects_coerced_observations_even_before_checkpoint(field, value):
    assert verify(replace(REQUEST, points=(replace(POINTS[0], **{field: value}), *POINTS[1:]))) is None
