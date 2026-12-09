"""v4.1 M4 acceptance (line 262/182): 'no event lost and none duplicated across an interruption and a restart'.
A replay writes some events, the process dies, and the SAME replay runs again from the start. Through the real writers
(process_watch_target_event, process_watch_terminal_event, add_keyed_event) and the real unique index, every event ends up
stored exactly once, none is lost, and the item ends in the same state as an uninterrupted run. The only stub is the
notifier / alert service (as in test_replay_boundary_20261208). Declared limit: the 'crash' is the run being called twice
over a prefix of its events; no real process kill."""
import asyncio
from datetime import timedelta
from decimal import Decimal as D

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTradeStatus
from tests.test_replay_boundary_20261208 import MARKER, _state, _watch, life  # noqa: F401

T1, T2, T3 = MARKER - timedelta(minutes=30), MARKER - timedelta(minutes=20), MARKER - timedelta(minutes=10)


def _run(life, t, upto):
    """The replay's event sequence: TP1 at T1, TP2 at T2, then the stop at T3. `upto` events are applied before an 'interruption'."""
    steps = [lambda: life.process_watch_target_event(t.id, 1, D("105"), event_time=T1, source="REPLAY"),
             lambda: life.process_watch_target_event(t.id, 2, D("108"), event_time=T2, source="REPLAY"),
             lambda: life.process_watch_terminal_event(t.id, "STOP_TOUCHED", D("90"), event_time=T3, source="REPLAY")]
    for step in steps[:upto]:
        asyncio.run(step())


def _names(evs):
    return sorted(e.event_type for e in evs)


def test_an_uninterrupted_run_is_the_reference(db_session, life):
    t = _watch(db_session, 94001)
    _run(life, t, 3)
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and _names(evs) == ["WATCH_STOP_TOUCHED", "WATCH_TP1_HIT", "WATCH_TP2_HIT"]


def test_a_restart_after_each_prefix_gives_the_same_events_once(db_session, life):
    for i, cut in enumerate((1, 2)):
        t = _watch(db_session, 94010 + i)
        _run(life, t, cut)                 # interrupted after `cut` events
        _run(life, t, 3)                   # restarted from the beginning
        row, evs = _state(db_session, t)
        assert row.status == UserTradeStatus.CANCELLED, cut
        assert _names(evs) == ["WATCH_STOP_TOUCHED", "WATCH_TP1_HIT", "WATCH_TP2_HIT"], cut      # none lost, none doubled
        assert len({e.event_key for e in evs}) == len(evs) == 3


def test_restarting_a_finished_run_changes_nothing(db_session, life):
    t = _watch(db_session, 94020)
    _run(life, t, 3)
    _, before = _state(db_session, t)
    _run(life, t, 3)
    _run(life, t, 3)
    row, after = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and sorted(e.id for e in after) == sorted(e.id for e in before)


def test_the_database_key_alone_stops_a_duplicate_when_the_writer_check_is_bypassed(db_session, life):
    t = _watch(db_session, 94030)
    assert LifecycleService.add_keyed_event(db_session, t, "WATCH_TP1_HIT", T1, {}) is True
    assert LifecycleService.add_keyed_event(db_session, t, "WATCH_TP1_HIT", T1, {}) is False
    db_session.commit()
    _, evs = _state(db_session, t)
    assert _names(evs) == ["WATCH_TP1_HIT"]
