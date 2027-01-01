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
from contextlib import contextmanager
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services import native_stage_b_spot_live as live
from capitalguard.application.services.event_log_shadow import (
    EventLogShadowWriter)
from capitalguard.application.services.native_stage_b_spot_live import (
    LiveSpotEvidenceOwner)
from capitalguard.application.services.native_stage_b_spot_sequence import (
    NativeSpotSequenceDispatch)


class _Gate:
    pass


class _Dispatch:
    def __init__(self, value=True, delay=0.0, fail=False, confirmed=False):
        self.value, self.delay, self.fail = value, delay, fail
        # apply() result: True only for a confirmed marker commit.
        self.confirmed = confirmed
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
        return self.confirmed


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
    # the marker committed seconds later. A confirmed marker commit
    # through this owner (apply returns True) expires that False at
    # once.
    dispatch = _Dispatch(value=False, confirmed=True)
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


@pytest.mark.parametrize("state", ["fresh", "read-error"])
@pytest.mark.parametrize("confirmed", [False, None])
def test_unconfirmed_apply_never_expires_false_cache(state, confirmed):
    # Reviewer 20335/20336: _note_acceptance_evidence_committed ran
    # unconditionally after apply, so a swallowed SQLAlchemyError, a
    # failed commit or a no-op return expired a fresh False/read-error
    # and re-ran the aggregation under pressure. Only a confirmed
    # marker commit (apply returns True) may expire it.
    dispatch = _Dispatch(value=True, confirmed=confirmed)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner._acceptance_order_cache = (False, time.monotonic(), state)
    asyncio.run(owner._apply_verified([(1, "rev")], [object()]))
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == state
    assert dispatch.calls == 0  # the aggregation was not re-run


class _FakeSession:
    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def execute(self, statement):
        return None


class _FakeLifecycle:
    """Entry-suffix staging double: behavior decides the outcome."""

    def __init__(self, behavior, rec):
        self.behavior = behavior
        self.repo = SimpleNamespace(get=lambda session, item_id: rec)

    async def stage_native_spot_entry_suffix(
            self, session, item_id, *, revision, points, paper_analyst):
        if self.behavior == "sql-error":
            raise SQLAlchemyError("staging failed")
        if self.behavior == "marker":
            rec = self.repo.get(session, item_id)
            rec.native_entry_progress = {
                **rec.native_entry_progress,
                "acceptance_order": {"v": 2, "revision": revision},
            }
            return True
        return False  # no-op: cursor-only / nothing staged, no marker

    async def bind_native_spot_sequence(
            self, session, item_id, *, revision, fence, paper_analyst):
        if self.behavior == "sql-error":
            raise SQLAlchemyError("bind failed")
        return self.behavior == "marker"  # True=fence written, False=no-op


def _real_dispatch_rig(behavior, *, commit_fails=False, rec="default"):
    if rec == "default":
        rec = SimpleNamespace(
            native_acceptance_revision="rev",
            native_entry_progress={"spot_entry_cursor": {"point": {}}},
            status=SimpleNamespace(value="PENDING"))
    session = _FakeSession()

    @contextmanager
    def write_scope():
        yield session
        if commit_fails:
            raise SQLAlchemyError("commit failed")

    dispatch = NativeSpotSequenceDispatch(
        _FakeLifecycle(behavior, rec), lambda: None, write_scope,
        paper_analyst=1)
    reads = {"calls": 0}

    def reader():
        reads["calls"] += 1
        return True

    dispatch.acceptance_order_verified_any = reader
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner._acceptance_order_cache = (False, time.monotonic(), "read-error")
    return dispatch, owner, reads


@pytest.mark.parametrize("behavior,commit_fails", [
    ("sql-error", False),   # SQLAlchemyError swallowed while staging
    ("marker", True),       # marker staged, commit failed
    ("noop", False),        # no-op return, no marker staged
])
def test_real_apply_without_confirmed_marker_keeps_cache(
        behavior, commit_fails):
    dispatch, owner, reads = _real_dispatch_rig(
        behavior, commit_fails=commit_fails)
    result = asyncio.run(
        dispatch.apply([(1, "rev")], (object(),)))
    assert result is False
    asyncio.run(owner._apply_verified([(1, "rev")], (object(),)))
    diagnostics = owner.diagnostics()
    assert diagnostics["native_spot_acceptance_order_verified"] is False
    assert diagnostics["native_spot_acceptance_order_state"] == "read-error"
    assert reads["calls"] == 0  # no re-query under pressure


def test_real_apply_confirmed_marker_commit_expires_cache():
    dispatch, owner, reads = _real_dispatch_rig("marker")
    assert asyncio.run(dispatch.apply([(1, "rev")], (object(),))) is True
    # The same confirmed settlement through the owner expires the
    # cached read-error False and the refresh sees the marker. A
    # fresh rig: re-applying over the already-committed marker is a
    # no-change page and correctly expires nothing.
    dispatch, owner, reads = _real_dispatch_rig("marker")
    asyncio.run(owner._apply_verified([(1, "rev")], (object(),)))
    assert owner.diagnostics()[
        "native_spot_acceptance_order_state"] == "unknown"
    assert _wait_for(
        lambda: owner.diagnostics()
        ["native_spot_acceptance_order_verified"] is True)
    assert reads["calls"] == 1


def test_real_apply_noop_returns_are_false():
    dispatch, owner, reads = _real_dispatch_rig("marker")
    assert asyncio.run(dispatch.apply([(1, "rev")], ())) is False
    assert asyncio.run(dispatch.apply([], (object(),))) is False
    held, _, _ = _real_dispatch_rig("marker", rec=None)  # scope held
    assert asyncio.run(held.apply([(1, "rev")], (object(),))) is False
    assert reads["calls"] == 0


def test_settled_fence_bind_never_expires_cache(monkeypatch):
    # A settled bind writes only the sequence fence (or is an
    # applied=False no-op); it never writes the acceptance-order
    # marker, so it must not expire False/read-error either. The
    # writer apply committing the marker is what expires the cache.
    dispatch = _Dispatch(value=True)
    owner = LiveSpotEvidenceOwner(_Gate(), dispatch)
    owner._acceptance_order_cache = (False, time.monotonic(), "read-error")
    owner._armed_acceptances[(1, "rev")] = {"id": 10}
    owner._acceptance_work.set()
    monkeypatch.setattr(
        live, "verified_sequence_points",
        lambda symbol, page: (SimpleNamespace(sequence=10),))

    def bind(ids, point):
        owner._closing = True  # one pass, then the lane exits
        return list(ids)

    dispatch.bind_acceptance_only = bind
    asyncio.run(owner._commit_live_acceptances(None))
    assert (1, "rev") not in owner._armed_acceptances  # settled, popped
    result = owner.diagnostics()
    assert result["native_spot_acceptance_order_verified"] is False
    assert result["native_spot_acceptance_order_state"] == "read-error"
    assert dispatch.calls == 0


@pytest.mark.parametrize("behavior,settled", [
    ("noop", [(1, "rev")]),    # applied=False no-op still settles the arm
    ("sql-error", []),         # swallowed SQLAlchemyError settles nothing
])
def test_bind_acceptance_only_settlement_contract(behavior, settled):
    dispatch, owner, reads = _real_dispatch_rig(behavior)
    point = SimpleNamespace(sequence=10)
    assert dispatch.bind_acceptance_only([(1, "rev")], point) == settled
    assert reads["calls"] == 0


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
