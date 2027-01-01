"""Live 2027-01-01 slowness/502 batch.

Proven cause chain: every public /ready ran the native-Spot
acceptance-order DB aggregation synchronously (100-750ms server-side
per probe, pool wait up to the 10s pool timeout under contention,
matching the 502 at 10.17s), background chain re-hashing was duty-
capped at 20% of one core (two-thirds of the compact quota), shadow
receipts were inserted one ORM row per aggTrade event, and a serial
outbox batch never yielded the API loop between deliveries.
"""
import asyncio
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

    async def apply(self, eligible, points, claim=None):
        self.applied = getattr(self, "applied", 0) + 1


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
    # Returns at once with the not-yet-known verdict, refresh in flight:
    # fail-closed, named unknown, no age to report yet.
    assert elapsed < 0.5
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "unknown"
    assert result["native_spot_acceptance_order_age_seconds"] is None
    assert dispatch.entered.wait(timeout=5)
    dispatch.release.set()
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)
    fresh = owner.diagnostics()
    assert fresh["native_spot_acceptance_order_state"] == "fresh"
    assert 0 <= fresh["native_spot_acceptance_order_age_seconds"] <= 30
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
    # The failed read lands fail-closed named read-error, never fresh:
    # no verdict was verified (reviewer note on dc787bc0).
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_state"] == "read-error")
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert 0 <= result["native_spot_acceptance_order_age_seconds"] <= 5
    # Within the short False window the failing query is not re-run.
    calls = dispatch.calls
    owner.diagnostics()
    assert dispatch.calls == calls


def test_fresh_false_expires_on_committed_evidence_and_sees_true():
    # CI PostgreSQL Stage B 2027-01-01: diagnostics called before the
    # marker committed cached a fresh False, and the 30s window hid
    # the marker committed seconds later. Committing evidence through
    # this owner expires that False at once.
    dispatch = _Dispatch(value=False)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner.diagnostics()
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_state"] == "fresh")
    assert owner.diagnostics()[
        "native_spot_acceptance_order_verified"] is False
    dispatch.value = True  # the marker the apply below commits
    asyncio.run(owner._apply_verified([], []))
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "unknown"
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)
    # New evidence never expires a fresh True into fail-closed flicker.
    calls = dispatch.calls
    asyncio.run(owner._apply_verified([], []))
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is True
    assert result["native_spot_acceptance_order_state"] == "fresh"
    assert dispatch.calls == calls


def test_false_verdict_expires_after_short_window():
    # Even when the marker is committed elsewhere, a cached False is
    # re-read after seconds, not after the full True window.
    dispatch = _Dispatch(value=True)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner._acceptance_order_cache = (
        False, time.monotonic() - 6, "fresh")
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "stale"
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)


def test_diagnostics_without_dispatch_is_false():
    owner = LiveSpotEvidenceOwner(_Gate(), None)
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "unavailable"
    assert result["native_spot_acceptance_order_age_seconds"] is None


def test_expired_true_is_fail_closed_with_age_while_refresh_hangs():
    # Reviewer 20288: a cached True older than the 30s window must not
    # keep reading as verified during its background refresh -- the DB
    # may since have turned False, or the refresh may hang. It reports
    # fail-closed, named stale, with the expired verdict's age, and
    # /ready still never waits on the query.
    dispatch = _Dispatch(value=True)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner.diagnostics()
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)
    # Expire the True; the refresh now hangs and would return False.
    dispatch.value = False
    dispatch.delay = 1
    dispatch.entered.clear()
    dispatch.release.clear()
    owner._acceptance_order_cache = (True, time.monotonic() - 45, "fresh")
    started = time.monotonic()
    result = owner.diagnostics()
    assert time.monotonic() - started < 0.5
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "stale"
    assert 45 <= result["native_spot_acceptance_order_age_seconds"] < 50
    # While the refresh hangs, repeated reads stay fail-closed and do
    # not pile up further refresh threads.
    assert dispatch.entered.wait(timeout=5)
    calls = dispatch.calls
    again = owner.diagnostics()
    assert again["native_spot_acceptance_order_verified"] is False
    assert again["native_spot_acceptance_order_state"] == "stale"
    assert again["native_spot_acceptance_order_age_seconds"] >= 45
    assert dispatch.calls == calls
    # The refresh lands False: a fresh verdict, no longer stale.
    dispatch.release.set()
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_state"] == "fresh")
    landed = owner.diagnostics()
    assert landed["native_spot_acceptance_order_verified"] is False
    assert landed["native_spot_acceptance_order_age_seconds"] <= 5


def test_chain_verify_duty_cap_yields_to_live_path():
    # At most ~5% of one core: sleep >= 19x the chunk duration.
    assert EventLogShadowWriter._chain_verify_duty_sleep(2.0) >= 38.0
    assert EventLogShadowWriter._chain_verify_duty_sleep(0.0) == 1.0
