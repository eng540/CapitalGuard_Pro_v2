"""The engine's BREAK_EVEN move (stop = entry +/- buffer) is applied: it is a profit-protecting engine move like TRAILING,
so the loss-side rule of a manual edit is skipped for it. A manual edit and an unknown mode keep the rule."""
import asyncio
from decimal import Decimal as D
from unittest.mock import MagicMock

import pytest

from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.entities import RecommendationStatus
from tests.test_lifecycle_valueerror_wrap import _life

T = [{"price": "110", "close_percent": 100}]
SHORT_T = [{"price": "90", "close_percent": 100}]


def _call(life, sl, **kw):
    return asyncio.run(life.update_sl_for_user_async(5, None, D(sl), MagicMock(), **kw))


def _short_life():
    life = _life(SHORT_T)
    rec = life.repo.get_for_update.return_value
    rec.side = "SHORT"; rec.stop_loss = D("105")
    return life


def test_break_even_at_entry_is_applied_long_and_short_and_event_mode_is_break_even():
    for life, sl in ((_life(T), "100"), (_short_life(), "100")):
        session = MagicMock()
        asyncio.run(life.update_sl_for_user_async(5, None, D(sl), session, engine_mode="BREAK_EVEN"))
        assert life.repo.get_for_update.return_value.stop_loss == D(sl)
        assert session.add.call_args[0][0].event_data["mode"] == "BREAK_EVEN"


def test_break_even_with_buffer_beyond_entry_is_applied():
    _call(_life(T), "100.3", engine_mode="BREAK_EVEN")
    _call(_short_life(), "99.7", engine_mode="BREAK_EVEN")


def test_manual_edit_at_or_beyond_entry_is_still_refused():
    with pytest.raises(ValueError, match="Invalid SL: LONG SL must be < Entry"):
        _call(_life(T), "100")
    with pytest.raises(ValueError, match="Invalid SL: SHORT SL must be > Entry"):
        _call(_short_life(), "100")


def test_unknown_engine_mode_gets_no_exemption_and_is_logged_as_manual():
    with pytest.raises(ValueError, match="Invalid SL"):
        _call(_life(T), "100", engine_mode="FIXED")


def test_break_even_still_refuses_closed_and_bad_values():
    life = _life(T)
    life.repo.get_for_update.return_value.status = RecommendationStatus.CLOSED
    with pytest.raises(ValueError, match="Closed"):
        _call(life, "100", engine_mode="BREAK_EVEN")
    with pytest.raises(ValueError, match="positive finite"):
        _call(_life(T), "0", engine_mode="BREAK_EVEN")


def _rec(side, entry, sl, buf="0"):
    return {"id": 7, "status": RecommendationStatus.ACTIVE, "side": side, "entry": D(entry), "stop_loss": D(sl),
            "profit_stop_mode": "BREAK_EVEN", "profit_stop_active": True,
            "break_even_after_profit_pct": D("2"), "break_even_buffer": D(buf)}


def _moves(side, entry, sl, price, buf="0"):
    eng = StrategyEngine(None)
    rec = _rec(side, entry, sl, buf)
    eng.initialize_state_for_recommendation(rec)
    acts = asyncio.run(eng.evaluate_batch([rec], {"high": price, "low": price, "close": price, "ts": 1}))
    return [a for a in acts if isinstance(a, MoveSLAction)]


def test_engine_emits_break_even_move_with_mode_for_long_and_short_and_it_lands_through_the_lifecycle():
    (m,) = _moves("LONG", "100", "95", "103")
    assert m.new_sl == D("100") and m.metadata["mode"] == "BREAK_EVEN"
    _call(_life(T), str(m.new_sl), engine_mode=m.metadata["mode"])
    (m,) = _moves("SHORT", "100", "105", "97")
    assert m.new_sl == D("100") and m.metadata["mode"] == "BREAK_EVEN"
    _call(_short_life(), str(m.new_sl), engine_mode=m.metadata["mode"])


def test_engine_break_even_below_threshold_or_already_protected_emits_nothing():
    assert _moves("LONG", "100", "95", "101") == []
    assert _moves("LONG", "100", "100", "103") == []
    assert _moves("SHORT", "100", "105", "99") == []
    assert _moves("SHORT", "100", "100", "97") == []


def test_unknown_engine_mode_is_recorded_as_manual():
    life = _life(T)
    session = MagicMock()
    asyncio.run(life.update_sl_for_user_async(5, None, D("99"), session, engine_mode="FIXED"))
    assert session.add.call_args[0][0].event_data["mode"] == "MANUAL"
