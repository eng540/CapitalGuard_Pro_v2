"""B3b: streamer start failure and router-task death must be fail-visible.

Extends B3 (F-11): after B3, /ready reflects thread liveness, but a failed
PriceStreamer start or a dead router task left the thread alive with /ready
green while no tick could ever be processed. These tests use the real
background thread and event loop (no mocking of the lifecycle itself).
"""
import time
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService


def _make_svc(streamer):
    return AlertService(
        lifecycle_service=MagicMock(),
        price_service=MagicMock(),
        repo=MagicMock(),
        strategy_engine=MagicMock(),
        streamer=streamer,
    )


def _wait_dead(svc, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not svc.is_running():
            return True
        time.sleep(0.02)
    return False


def _wait_alive(svc, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if svc.is_running():
            return True
        time.sleep(0.02)
    return False


class _FailingStreamer:
    def start(self, *args, **kwargs):
        raise RuntimeError("simulated streamer start failure")

    def stop(self):
        pass


class _OkStreamer:
    def __init__(self):
        self.started = False

    def start(self, *args, **kwargs):
        self.started = True

    def stop(self):
        pass


def test_streamer_start_failure_kills_thread():
    svc = _make_svc(_FailingStreamer())
    svc.start()
    assert _wait_dead(svc), "thread stayed alive after streamer start failure"
    assert svc.is_running() is False


def test_router_task_death_kills_thread():
    svc = _make_svc(_OkStreamer())

    async def boom():
        raise RuntimeError("simulated router death")

    svc._route_ticks = boom  # runner resolves the attribute at start time
    svc.start()
    assert _wait_dead(svc), "thread stayed alive after router task died"
    assert svc.is_running() is False


def test_healthy_start_running_then_clean_stop():
    svc = _make_svc(_OkStreamer())
    svc.start()
    try:
        assert _wait_alive(svc), "thread did not start"
        deadline = time.monotonic() + 5.0
        # svc.streamer is assigned inside the background thread (alert_service
        # start path); on a slow host the main thread can reach this point
        # before the assignment. Wait for it instead of dereferencing None.
        while time.monotonic() < deadline and svc.streamer is None:
            time.sleep(0.02)
        assert svc.streamer is not None, "streamer never assigned by start()"
        while time.monotonic() < deadline and not svc.streamer.started:
            time.sleep(0.02)
        assert svc.streamer.started is True
        assert svc.is_running() is True
    finally:
        svc.stop()
    assert _wait_dead(svc), "thread did not exit on stop()"


def test_start_failure_logs_type_only_no_secret_no_traceback(capsys, caplog):
    """B2 rule end-to-end on the new fail-visible path: an exception whose
    message carries a secret must not leak via logs, exc_info, or the
    thread's stderr dump - while the thread still dies (fail-visible)."""
    import logging

    canary = "redis://:CANARYSECRET@internal-host:6379/0"

    class _SecretStreamer:
        def start(self, *args, **kwargs):
            raise RuntimeError("connect failed: " + canary)

        def stop(self):
            pass

    svc = _make_svc(_SecretStreamer())
    with caplog.at_level(logging.DEBUG):
        svc.start()
    assert _wait_dead(svc), "thread stayed alive after streamer start failure"

    out, err = capsys.readouterr()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for blob in (logged, out, err):
        assert "CANARYSECRET" not in blob
    assert "Traceback" not in err
    assert "Exception in thread" not in err
    svc_records = [r for r in caplog.records if r.name.startswith("capitalguard")]
    assert svc_records, "no service log records captured"
    assert all(r.exc_info is None for r in svc_records), "traceback logged"
    # type-only metadata is still surfaced
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)
