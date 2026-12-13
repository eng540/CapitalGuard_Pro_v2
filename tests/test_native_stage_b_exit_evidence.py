from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.application.services.native_stage_b_evidence import find_stage_b_exit_evidence
from capitalguard.application.services.native_stage_b_recovery import StageBPoint, StageBSeries


@pytest.mark.parametrize('side,prices,stop,targets', [
    ('LONG', ['121', '89', '150'], '90', ['120', '130']),
    ('SHORT', ['79', '111', '60'], '110', ['80', '70']),
])
def test_target_observation_precedes_written_stop_and_post_stop_is_ignored(side, prices, stop, targets):
    series = StageBSeries('fixture', 'Futures', 'BTCUSDT', 'TRADE', 1)
    a, b, c = (StageBPoint(series, idx, Decimal(p), 1000) for idx, p in enumerate(prices, 20))
    levels = tuple((i, Decimal(p)) for i, p in enumerate(targets, 1))
    args = dict(side=side, stop=Decimal(stop), pending_targets=levels)
    planned = find_stage_b_exit_evidence(points=(a, b, c), **args)
    assert [(d.kind, d.observation.sequence, d.written_price, d.target_index) for d in planned] == [
        ('TARGET', 20, levels[0][1], 1), ('STOP', 21, Decimal(stop), None),
    ]
    planned = find_stage_b_exit_evidence(points=(replace(b, sequence=20), replace(a, sequence=21)), **args)
    assert [(d.kind, d.observation.sequence) for d in planned] == [('STOP', 20)]


def test_malformed_levels_that_could_hit_target_and_stop_on_one_point_hold():
    assert find_stage_b_exit_evidence(points=(), side='LONG', stop=Decimal(120),
                                      pending_targets=((1, Decimal(110)),)) is None
