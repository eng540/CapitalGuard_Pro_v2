"""v4.1 M4 (line 182/262): replay owns events strictly BEFORE replay_marker_at; live owns the marker and after. test_replay_boundary_20261208
covers the terminal events (stop, last target). This covers the NON-terminal target touch WATCH_TP{n}_HIT (process_watch_target_event):
a replayed touch ON the marker is refused, one microsecond before is written once under its own key, one after is refused;
a LIVE touch is refused while now < marker. The notifier/alert service is stubbed (as in the boundary tests)."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from tests.test_replay_boundary_20261208 import MARKER, US, _state, _watch, life  # noqa: F401


def _tp(life, t, at, source):
    return asyncio.run(life.process_watch_target_event(t.id, 1, D("105"), event_time=at, source=source))


def test_a_replayed_touch_on_the_marker_is_refused(db_session, life):
    t = _watch(db_session, 95001)
    assert _tp(life, t, MARKER, "REPLAY") is False
    assert _state(db_session, t)[1] == []


def test_a_replayed_touch_one_tick_before_the_marker_is_written_once_under_its_key(db_session, life):
    t = _watch(db_session, 95002)
    at = MARKER - US
    assert _tp(life, t, at, "REPLAY") is True
    assert _tp(life, t, at, "REPLAY") is False
    _, evs = _state(db_session, t)
    assert [e.event_type for e in evs] == ["WATCH_TP1_HIT"] and evs[0].event_key == LifecycleService.event_key(t.id, "WATCH_TP1_HIT", at)


def test_a_replayed_touch_after_the_marker_is_refused(db_session, life):
    t = _watch(db_session, 95003)
    assert _tp(life, t, MARKER + US, "REPLAY") is False
    assert _state(db_session, t)[1] == []


def test_a_live_touch_before_a_future_marker_is_refused_and_after_a_past_one_written(db_session, life):
    future = _watch(db_session, 95004, marker=datetime.now(timezone.utc) + timedelta(hours=1))
    assert asyncio.run(life.process_watch_target_event(future.id, 1, D("105"))) is False
    assert _state(db_session, future)[1] == []
    past = _watch(db_session, 95005)                              # MARKER is in the past
    assert asyncio.run(life.process_watch_target_event(past.id, 1, D("105"))) is True
    assert [e.event_type for e in _state(db_session, past)[1]] == ["WATCH_TP1_HIT"]
