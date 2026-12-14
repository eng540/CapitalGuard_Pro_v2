"""Fixture contract for the future handoff, not a lifecycle or return writer test."""
from dataclasses import dataclass
from decimal import Decimal

import pytest


@dataclass(frozen=True)
class _Observation:
    event: str
    price: Decimal
    proven: bool


def _candidate_command(*, kind, observation, levels):
    """Model only explicitly approved written-price effects and proven evidence."""
    if kind not in ('BREAKOUT', 'LIMIT') or not observation.proven:
        return None
    if observation.event == 'PRE_ENTRY_INVALIDATION':
        return ('CANCEL', None, observation.price) if kind == 'LIMIT' else None
    if observation.event not in ('ENTRY', 'TARGET', 'ORDINARY_STOP'):
        return None
    return observation.event, levels[observation.event], observation.price


@pytest.mark.parametrize('side,written,observed', [
    ('LONG', ('100', '120', '90'), ('103', '125', '87')),
    ('SHORT', ('100', '80', '110'), ('97', '75', '114')),
])
@pytest.mark.parametrize('kind', ['BREAKOUT', 'LIMIT'])
def test_detection_price_is_not_forwarded_as_written_execution_price(side, written, observed, kind):
    labels = ('ENTRY', 'TARGET', 'ORDINARY_STOP')
    levels = dict(zip(labels, map(Decimal, written), strict=True))
    events = labels if kind == 'BREAKOUT' else labels[1:]
    for event in events:
        idx = labels.index(event)
        point = _Observation(event, Decimal(observed[idx]), True)
        assert _candidate_command(kind=kind, observation=point, levels=levels) == (
            event, Decimal(written[idx]), Decimal(observed[idx]))
    if kind == 'LIMIT':
        # This fixture makes no claim that a missed LIMIT touch qualifies entry.
        point = _Observation('ENTRY', Decimal(written[0]), True)
        assert _candidate_command(kind=kind, observation=point, levels=levels) == (
            'ENTRY', Decimal(written[0]), Decimal(written[0]))


@pytest.mark.parametrize('kind,event,proven,expected', [
    ('LIMIT', 'PRE_ENTRY_INVALIDATION', True, ('CANCEL', None, Decimal('88'))),
    ('BREAKOUT', 'PRE_ENTRY_INVALIDATION', True, None),
    ('LIMIT', 'PRE_ENTRY_INVALIDATION', False, None),
    ('BREAKOUT', 'ENTRY', False, None),
    ('LIMIT', 'TARGET', False, None),
    ('BREAKOUT', 'ORDINARY_STOP', False, None),
    ('MARKET', 'ENTRY', True, None),
    ('STOP_MARKET', 'ENTRY', True, None),
    ('BREAKOUT', 'PROFIT_STOP', True, None),
    (None, 'ORDINARY_STOP', True, None),
])
def test_handoff_does_not_emit_an_unproved_or_out_of_scope_financial_command(kind, event, proven, expected):
    assert _candidate_command(kind=kind, observation=_Observation(event, Decimal('88'), proven), levels={}) == expected
