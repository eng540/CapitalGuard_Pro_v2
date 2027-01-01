"""Live 2027-01-01 slowness/502 batch.

Proven cause chain: every public /ready ran the native-Spot
acceptance-order DB aggregation synchronously (100-750ms server-side
per probe, pool wait up to the 10s pool timeout under contention,
matching the 502 at 10.17s), background chain re-hashing was duty-
capped at 20% of one core (two-thirds of the compact quota), shadow
receipts were inserted one ORM row per aggTrade event, and a serial
outbox batch never yielded the API loop between deliveries.
"""
import threading
import time

from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.application.services.native_stage_b_spot_live import (
    LiveSpotEvidenceOwner)


class _Gate:
    pass


class _Dispatch:
    def __init__(self, value=True, delay=0.0, fail=False):
        self.value, self.delay, self.fail = value, delay, fail
        self.calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def acceptance_order_verified_any(self):
        self.calls += 1
        self.entered.set()
        if self.delay:
            self.release.wait(timeout=5)
        if self.fail:
            raise RuntimeError("db down")
        return self.value


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_diagnostics_never_blocks_on_acceptance_order_query():
    dispatch = _Dispatch(value=True, delay=1)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    started = time.monotonic()
    result = owner.diagnostics()
    elapsed = time.monotonic() - started
    # Returns at once with the not-yet-known verdict, refresh in flight.
    assert elapsed < 0.5
    assert result["native_spot_acceptance_order_verified"] is False
    assert dispatch.entered.wait(timeout=5)
    dispatch.release.set()
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)
    # Within the cache window the DB aggregation is not re-run.
    calls = dispatch.calls
    owner.diagnostics()
    owner.diagnostics()
    assert dispatch.calls == calls


def test_diagnostics_read_failure_stays_false():
    dispatch = _Dispatch(fail=True)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    assert owner.diagnostics()[
        "native_spot_acceptance_order_verified"] is False
    assert _wait_for(lambda: dispatch.calls >= 1)
    time.sleep(0.1)
    assert owner.diagnostics()[
        "native_spot_acceptance_order_verified"] is False


def test_diagnostics_without_dispatch_is_false():
    owner = LiveSpotEvidenceOwner(_Gate(), None)
    assert owner.diagnostics()[
        "native_spot_acceptance_order_verified"] is False


def test_chain_verify_duty_cap_yields_to_live_path():
    # At most ~5% of one core: sleep >= 19x the chunk duration.
    assert EventLogShadowWriter._chain_verify_duty_sleep(2.0) >= 38.0
    assert EventLogShadowWriter._chain_verify_duty_sleep(0.0) == 1.0
