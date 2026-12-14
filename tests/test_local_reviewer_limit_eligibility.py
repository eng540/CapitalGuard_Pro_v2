"""Reviewer fixture. Synthetic journal/outbox, with the exact head's stop predicate."""
import json
from decimal import Decimal

from capitalguard.application.services.native_stage_b_evidence import (
    _ProvenEventOrder, _native_pre_entry_stop_invalidates,
)


from tests.stage_b_typed_verifier import Point, Request, verify


SERIES = ('binance-spot-aggtrade', 'Spot', 'BTCUSDT', 'TRADE', 1)
OBS = [(101, '105'), (102, '95'), (103, '100')]
PENDING = ('PENDING', (), (), ())


def _rebuild(path):
    journal = json.loads(path.read_text())
    if journal['original_cut'] != 100:
        return PENDING
    verified = verify(Request(
        series=SERIES, original=journal['original_cut'], original_proven=journal['boundary_proven'],
        requested=journal['original_cut'], through=103,
        points=tuple(Point(tuple(series), seq, Decimal(price)) for series, seq, price in journal['points']),
    ))
    if verified is None:
        return PENDING
    prices = {p.sequence: p.price for p in verified.points}
    stop = next((seq for seq in sorted(prices) if Decimal(prices[seq]) == Decimal('95')), None)
    entry = next((seq for seq in sorted(prices) if Decimal(prices[seq]) == Decimal('100')), None)
    proof = _ProvenEventOrder(stop, entry)
    if not _native_pre_entry_stop_invalidates(new_policy=True, order_kind='LIMIT', proof=proof):
        return PENDING
    # Durable test fixture only: one logically keyed cancellation write request.
    key = str((SERIES, journal['original_cut'], stop, 'CANCEL'))
    requested = () if key in journal['effect_keys'] else (('PRE_ENTRY_CANCEL', stop),)
    if requested:
        journal['effect_keys'].append(key)
        path.write_text(json.dumps(journal))
    return 'CANCELLED', requested, (), ()  # activation and financial booking are separate outputs


def _journal(path, observations, *, boundary_proven=True, effect_keys=None):
    path.write_text(json.dumps({'original_cut': 100, 'boundary_proven': boundary_proven,
                                'points': [(SERIES, seq, price) for seq, price in observations],
                                'effect_keys': effect_keys or []}))


def test_reviewer_long_limit_later_touch_twice_with_earlier_gap_stays_pending(tmp_path):
    p = tmp_path / 'journal.json'
    _journal(p, [OBS[0]])
    assert _rebuild(p) == PENDING
    _journal(p, [OBS[0], OBS[2], OBS[2]])
    assert _rebuild(p) == PENDING
    assert json.loads(p.read_text())['effect_keys'] == []


def test_reviewer_long_limit_missing_stop_replay_matches_contiguous_once(tmp_path):
    late, ordered = tmp_path / 'late.json', tmp_path / 'ordered.json'
    _journal(late, [OBS[0], OBS[2], OBS[2]])
    assert _rebuild(late) == PENDING
    _journal(late, [OBS[0], OBS[2], OBS[2], OBS[1]])
    _journal(ordered, OBS)
    expected = ('CANCELLED', (('PRE_ENTRY_CANCEL', 102),), (), ())
    assert _rebuild(late) == _rebuild(ordered) == expected
    # A new Python process must read the saved synthetic effect key, not memory.
    import subprocess
    import sys
    script = 'import sys; from pathlib import Path; from tests.test_local_reviewer_limit_eligibility import _rebuild; print(repr(_rebuild(Path(sys.argv[1]))))'
    from pathlib import Path
    checkout = Path(__file__).resolve().parents[1]
    out = subprocess.check_output([sys.executable, "-c", script, str(late)], cwd=checkout,
                                  env={"PYTHONPATH": str(checkout / "src")}, text=True, timeout=10)
    assert out.strip() == repr(('CANCELLED', (), (), ()))
    assert _rebuild(late) == ('CANCELLED', (), (), ())
    keys = json.loads(late.read_text())['effect_keys']
    assert keys == json.loads(ordered.read_text())['effect_keys']
    assert keys == [str((SERIES, 100, 102, 'CANCEL'))]


def test_reviewer_long_limit_complete_sequence_without_proven_origin_stays_pending(tmp_path):
    p = tmp_path / 'journal.json'
    _journal(p, OBS, boundary_proven=False)
    assert _rebuild(p) == PENDING
    assert json.loads(p.read_text())['effect_keys'] == []
