"""A trailing move that puts the stop at or beyond entry is applied (it locks profit); a manual edit keeps the
loss-side rule. The stop index follows the new stop; a closed trade is still refused."""
import asyncio
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService, _validate_recommendation_data
from capitalguard.application.strategy.engine import MoveSLAction
from capitalguard.domain.entities import RecommendationStatus
from tests.test_stop_index_hardening import _setup, KEY, _stop, _tick, caplog  # noqa: F401
from tests.test_lifecycle_valueerror_wrap import _life

D = Decimal
T = [{"price": "110", "close_percent": 100}]
SHORT_T = [{"price": "90", "close_percent": 100}]


def _call(life, sl, **kw):
    return asyncio.run(life.update_sl_for_user_async(5, None, D(sl), MagicMock(), **kw))


def _short_life():
    life = _life(SHORT_T)
    rec = life.repo.get_for_update.return_value
    rec.side = "SHORT"; rec.stop_loss = D("105")
    return life


def test_validator_skip_flag_only_drops_the_stop_side_rule():
    with pytest.raises(ValueError, match="LONG SL must be < Entry"):
        _validate_recommendation_data("LONG", D("100"), D("101"), T)
    _validate_recommendation_data("LONG", D("100"), D("101"), T, skip_stop_side=True)
    with pytest.raises(ValueError, match="SHORT SL must be > Entry"):
        _validate_recommendation_data("SHORT", D("100"), D("99"), SHORT_T)
    _validate_recommendation_data("SHORT", D("100"), D("99"), SHORT_T, skip_stop_side=True)
    # everything else still runs with the flag
    with pytest.raises(ValueError, match="positive finite"):
        _validate_recommendation_data("LONG", D("100"), D("0"), T, skip_stop_side=True)
    with pytest.raises(ValueError, match="targets must be > Entry"):
        _validate_recommendation_data("LONG", D("100"), D("101"), [{"price": "99"}], skip_stop_side=True)
    with pytest.raises(ValueError, match="Targets must be a non-empty"):
        _validate_recommendation_data("LONG", D("100"), D("101"), [], skip_stop_side=True)


def test_manual_edit_above_entry_is_still_refused_long_and_short():
    with pytest.raises(ValueError, match="Invalid SL: LONG SL must be < Entry"):
        _call(_life(T), "100.2")
    with pytest.raises(ValueError, match="Invalid SL: SHORT SL must be > Entry"):
        _call(_short_life(), "99.8")


def test_trailing_move_beyond_entry_is_applied_long_and_short():
    life = _life(T)
    _call(life, "100.2", engine_mode="TRAILING")
    assert life.repo.get_for_update.return_value.stop_loss == D("100.2")
    life = _short_life()
    _call(life, "99.8", engine_mode="TRAILING")
    assert life.repo.get_for_update.return_value.stop_loss == D("99.8")


def test_closed_trade_is_still_refused_for_a_trailing_move():
    life = _life(T)
    life.repo.get_for_update.return_value.status = RecommendationStatus.CLOSED
    with pytest.raises(ValueError, match="Closed"):
        _call(life, "100.2", engine_mode="TRAILING")


def test_event_mode_is_trailing_only_for_the_trailing_move():
    life = _life(T)
    session = MagicMock()
    asyncio.run(life.update_sl_for_user_async(5, None, D("100.2"), session, engine_mode="TRAILING"))
    assert session.add.call_args[0][0].event_data["mode"] == "TRAILING"
    session = MagicMock()
    asyncio.run(life.update_sl_for_user_async(5, None, D("99"), session))
    assert session.add.call_args[0][0].event_data["mode"] == "MANUAL"


@pytest.mark.asyncio
async def test_dispatch_passes_the_engine_mode_through(db_session, monkeypatch):
    user, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    calls = []

    class L:
        async def update_sl_for_user_async(self, **kw):
            calls.append(kw)
    svc.lifecycle_service = L()
    trig = svc.active_triggers[KEY]
    await svc._dispatch_actions([MoveSLAction(rec_id=rec.id, new_sl=D("1670"), metadata={"mode": "TRAILING"})], trig)
    await svc._dispatch_actions([MoveSLAction(rec_id=rec.id, new_sl=D("1670"), metadata={"mode": "BREAK_EVEN"})], trig)
    await svc._dispatch_actions([MoveSLAction(rec_id=rec.id, new_sl=D("1670"), metadata=None)], trig)
    assert [c["engine_mode"] for c in calls] == ["TRAILING", "BREAK_EVEN", None]


@pytest.mark.asyncio
async def test_engine_tick_moves_the_stop_above_entry_and_the_index_follows(db_session, monkeypatch):
    """End to end: a tick above entry drives the real engine, the real dispatch and the real lifecycle write."""
    user, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    import contextlib
    import capitalguard.application.services.lifecycle_service as ls

    @contextlib.contextmanager
    def sc():
        yield db_session
    monkeypatch.setattr(ls, "session_scope", sc)

    async def _close(**kw):
        closer.calls.append((kw["rec_id"], kw["reason"], kw["exit_price"]))
    monkeypatch.setattr(life, "close_recommendation_async", _close)
    rec.profit_stop_mode = "TRAILING"; rec.profit_stop_active = True
    rec.profit_stop_trailing_value = D("0.1"); rec.profit_stop_trailing_unit = "percentage"
    db_session.commit()
    svc.lifecycle_service = life
    await svc.build_triggers_index()
    assert _stop(svc) == D("1650")
    await _tick(svc, "1671", "1671")
    assert D(str(rec.stop_loss)) == D("1669.329")  # 1671 minus 0.1%, above the 1668 entry
    assert _stop(svc) == D("1669.329")
    events = [e for e in rec.events if e.event_type == "SL_UPDATED"]
    assert events and events[-1].event_data["mode"] == "TRAILING"
    # the moved stop is a live stop: a drop through it closes the trade
    await _tick(svc, "1669", "1669")
    assert [c[:2] for c in closer.calls] == [(rec.id, "SL_HIT")]
