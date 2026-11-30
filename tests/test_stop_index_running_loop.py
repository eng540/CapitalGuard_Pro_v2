"""Real AlertService background thread + loop: scheduling, execution and failure of the post-commit index rebuild.
Closes the coverage gap where schedule_rebuild_index was stubbed (hop onto the loop never exercised)."""
import contextlib
import time
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService


class _Streamer:
    def start(self, *a, **k): pass
    def stop(self): pass


class _Repo:
    def __init__(self):
        self.stop = "1650"
        self.fail = 0
        self.reads = 0

    def list_all_active_triggers_data(self, session):
        self.reads += 1
        if self.fail:
            self.fail -= 1
            raise ConnectionError("postgresql://u:HUNTER2@h/x")
        return [{"id": 1, "item_type": "recommendation", "asset": "ETHUSDT", "market": "Futures", "stop_loss": self.stop}]


def _wait_loop(s, t=5.0):
    """is_running() is only "thread alive": the loop may not exist or run yet, and an early schedule_rebuild_index()
    would return False (and queue an extra missed-rebuild read). Wait for the loop itself."""
    end = time.monotonic() + t
    while time.monotonic() < end:
        loop = getattr(s, "_bg_loop", None)
        if s.is_running() and loop is not None and loop.is_running():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setattr(als, "session_scope", contextlib.nullcontext)
    monkeypatch.setattr(als, "independent_read_session", contextlib.nullcontext)  # reconcile reads use the independent session
    monkeypatch.setattr(als, "_REBUILD_RETRY_DELAYS", (0, 0.05, 0.05))
    repo = _Repo()
    s = AlertService(MagicMock(), MagicMock(), repo, MagicMock(), streamer=_Streamer())
    s.repo_stub = repo
    s.start()
    assert _wait_loop(s)
    yield s
    s.stop()


def _wait(pred, t=5.0):
    end = time.monotonic() + t
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _stop(s):
    return s.active_triggers["ETHUSDT:Futures"][0]["stop_loss"] if s.active_triggers else None


def test_running_loop_executes_scheduled_rebuild(svc):
    svc.repo_stub.stop = "1667"
    assert svc.schedule_rebuild_index() is True
    assert _wait(lambda: str(_stop(svc)) == "1667")
    assert svc._rebuild_missed is False


def test_running_loop_rebuild_retries_transient_db_failure(svc):
    svc.repo_stub.stop = "1667"
    svc.repo_stub.fail = 1
    assert svc.schedule_rebuild_index() is True
    assert _wait(lambda: str(_stop(svc)) == "1667")
    assert svc.repo_stub.reads == 2


def test_running_loop_rebuild_exhausts_retries_keeps_old_index_and_stays_alive(svc, caplog):
    svc.repo_stub.stop = "1650"
    svc.repo_stub.reads = 0
    svc.repo_stub.fail = 99
    caplog.set_level("DEBUG")
    assert svc.schedule_rebuild_index() is True
    assert _wait(lambda: svc.repo_stub.reads >= 3)
    time.sleep(0.3)
    assert svc.repo_stub.reads == 3 and svc.is_running()
    assert "HUNTER2" not in caplog.text
    svc.repo_stub.fail = 0
    svc.repo_stub.stop = "1667"
    assert svc.schedule_rebuild_index() is True  # loop still serves later rebuilds
    assert _wait(lambda: str(_stop(svc)) == "1667")


def test_dead_loop_scheduling_returns_false_marks_missed_and_patch_still_applies(svc):
    svc.repo_stub.stop = "1667"
    # make the initial index, then stop the loop
    assert svc.schedule_rebuild_index() and _wait(lambda: _stop(svc) is not None)
    svc.stop()
    assert _wait(lambda: not svc.is_running())
    assert svc.schedule_rebuild_index() is False
    assert svc._rebuild_missed is True
    assert svc.apply_committed_stop("recommendation", 1, "1700") is True
    assert str(_stop(svc)) == "1700"


def test_miss_before_start_is_rebuilt_by_the_starting_loop(monkeypatch):
    monkeypatch.setattr(als, "session_scope", contextlib.nullcontext)
    monkeypatch.setattr(als, "independent_read_session", contextlib.nullcontext)  # reconcile reads use the independent session
    repo = _Repo()
    repo.stop = "1667"
    s = AlertService(MagicMock(), MagicMock(), repo, MagicMock(), streamer=_Streamer())
    assert s.schedule_rebuild_index() is False  # startup window: loop not running yet
    assert s._rebuild_missed is True
    s.start()
    try:
        assert _wait(lambda: str(_stop(s)) == "1667")
        assert s._rebuild_missed is False
    finally:
        s.stop()


def test_real_thread_edit_during_a_loop_rebuild_read_is_not_lost(svc):
    """Deterministic: the loop thread's rebuild is blocked inside its DB read while another thread commits+patches."""
    import threading
    in_read, release = threading.Event(), threading.Event()
    real = svc.repo_stub.list_all_active_triggers_data

    def slow(session):
        rows = real(session)  # stale rows (stop 1650)
        in_read.set()
        assert release.wait(5)
        return rows
    svc.repo_stub.list_all_active_triggers_data = slow
    svc.repo_stub.stop = "1650"
    assert svc.schedule_rebuild_index() is True
    assert in_read.wait(5)
    svc.apply_committed_stop("recommendation", 1, "1667")  # edit commits while the read is blocked
    assert ("recommendation", 1) in svc._recent_patches
    release.set()
    assert _wait(lambda: _stop(svc) is not None)
    assert _wait(lambda: str(_stop(svc)) == "1667")
    assert _wait(lambda: svc._recent_patches == {} and svc._inflight_reads == [])


def test_loop_rebuild_repoints_the_streamer(monkeypatch):
    monkeypatch.setattr(als, "session_scope", contextlib.nullcontext)
    monkeypatch.setattr(als, "independent_read_session", contextlib.nullcontext)  # reconcile reads use the independent session

    class S(_Streamer):
        ref = None

        def set_active_triggers_ref(self, d):
            S.ref = d
    s = AlertService(MagicMock(), MagicMock(), _Repo(), MagicMock(), streamer=S())
    s.start()
    try:
        assert _wait_loop(s)
        assert s.schedule_rebuild_index() is True
        assert _wait(lambda: S.ref is not None and S.ref is s.active_triggers and s.active_triggers)
    finally:
        s.stop()


def test_slow_loop_startup_is_waited_for_not_raced(monkeypatch):
    """Deterministic version of the startup race behind the intermittent failures: with a slow loop creation the thread is
    alive (is_running) well before the loop runs; scheduling in that window returns False. Waiting for the loop itself
    removes the race."""
    import asyncio
    import threading

    monkeypatch.setattr(als, "session_scope", contextlib.nullcontext)
    monkeypatch.setattr(als, "independent_read_session", contextlib.nullcontext)
    real_new_loop = asyncio.new_event_loop

    def slow_new_loop():
        if threading.current_thread() is not threading.main_thread():
            time.sleep(0.3)
        return real_new_loop()

    monkeypatch.setattr(asyncio, "new_event_loop", slow_new_loop)
    s = AlertService(MagicMock(), MagicMock(), _Repo(), MagicMock(), streamer=_Streamer())
    s.start()
    try:
        assert _wait(lambda: s.is_running(), 2)
        loop = getattr(s, "_bg_loop", None)
        assert loop is None or not loop.is_running()  # the window the old wait missed
        assert s.schedule_rebuild_index() is False
        assert _wait_loop(s)
        assert s.schedule_rebuild_index() is True
    finally:
        s.stop()
