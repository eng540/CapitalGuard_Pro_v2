"""Trailing stop progression through the real engine: the stop only ratchets in the protective direction.
A pullback never loosens it, a move that is not better than the current stop emits nothing, LONG and SHORT."""
import asyncio
from decimal import Decimal as D

import pytest

from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.entities import RecommendationStatus


def _rec(side, entry, sl):
    return {"id": 7, "status": RecommendationStatus.ACTIVE, "side": side, "entry": D(entry), "stop_loss": D(sl),
            "profit_stop_mode": "TRAILING", "profit_stop_active": True, "profit_stop_trailing_value": D("1"),
            "profit_stop_trailing_unit": "percentage"}


def _drive(side, entry, sl, prices):
    """Feeds prices one by one, applying each emitted stop to the record like the lifecycle does. Returns the stop history."""
    eng = StrategyEngine(None)
    rec = _rec(side, entry, sl)
    eng.initialize_state_for_recommendation(rec)
    history = []
    for i, p in enumerate(prices):
        acts = asyncio.run(eng.evaluate_batch([rec], {"high": p, "low": p, "close": p, "ts": i + 1}))
        moves = [a for a in acts if isinstance(a, MoveSLAction)]
        assert len(moves) <= 1
        if moves:
            rec["stop_loss"] = moves[0].new_sl
        history.append((p, rec["stop_loss"], bool(moves)))
    return history


def test_long_ratchets_up_through_entry_and_never_loosens_on_pullback():
    h = _drive("LONG", "100", "95", ["102", "105", "103", "101", "110", "108"])
    stops = [s for _, s, _ in h]
    assert stops == [D("100.98"), D("103.95"), D("103.95"), D("103.95"), D("108.9"), D("108.9")]
    assert [m for _, _, m in h] == [True, True, False, False, True, False]
    assert all(b >= a for a, b in zip(stops, stops[1:]))
    assert stops[0] > D("100")          # first move already above entry (the case #630 allows)


def test_short_ratchets_down_through_entry_and_never_loosens_on_bounce():
    h = _drive("SHORT", "100", "105", ["98", "95", "97", "99", "90", "92"])
    stops = [s for _, s, _ in h]
    assert stops == [D("98.98"), D("95.95"), D("95.95"), D("95.95"), D("90.9"), D("90.9")]
    assert [m for _, _, m in h] == [True, True, False, False, True, False]
    assert all(b <= a for a, b in zip(stops, stops[1:]))
    assert stops[0] < D("100")


def test_no_move_when_the_trail_is_not_better_than_the_current_stop():
    # trail from 100.5 is 99.495, below the existing stop 99.9 (LONG) / above 100.1 (SHORT)
    assert [m for _, _, m in _drive("LONG", "100", "99.9", ["100.5"])] == [False]
    assert [m for _, _, m in _drive("SHORT", "100", "100.1", ["99.5"])] == [False]
