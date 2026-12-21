"""Continuous native Spot reader: capture never waits for a claim or writer.

Fakes cover only the venue socket, the venue REST page, the claim gate and the
dispatch. The real owner loops, spool, ordering checks and recovery run.
"""
import asyncio
import json
import threading
from contextlib import asynccontextmanager

import httpx
import pytest

from capitalguard.application.services import native_stage_b_spot_live as live

pytestmark = pytest.mark.asyncio

EPOCH = 1797182130123000


def _frame(i, price='100'):
    return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': i, 'T': EPOCH + i, 'p': price})


def _page_row(i, price='100'):
    return {'id': i, 'time': EPOCH + i, 'price': price}


class Gate:
    def __init__(self, held=True):
        self.held = held
        self.claim_calls = 0
        self.finished = []

    def claim_writer(self):
        self.claim_calls += 1
        if self.held:
            return None
        return 'claim-%d' % self.claim_calls

    def renew_writer(self, claim):
        return True

    def release_writer(self, claim):
        self.finished.append(claim)
        return True


class Dispatch:
    def __init__(self):
        self.calls = []

    def snapshot(self):
        return ((42, 'rev'),)

    async def apply(self, eligible, points, claim=None):
        self.calls.append((tuple(p.sequence for p in points), claim))

    def writer_settled(self):
        return True

    def close_admission(self):
        pass

    async def drain(self):
        pass

    def acceptance_order_verified_any(self):
        return False


class Rig:
    """Fake venue: one shared frame queue for every reconnect, one REST page."""

    def __init__(self, monkeypatch):
        self.frames = asyncio.Queue()
        self.page = []
        self.rest_calls = 0
        self.rest_limits = []
        self.rest_stall = None  # optional asyncio.Event gate on the first REST call
        self.gap_stall = None
        self.gap_started = asyncio.Event()

        rig = self

        class Socket:
            closed = False

            async def recv(self):
                return await rig.frames.get()

        @asynccontextmanager
        async def connect(url, **options):
            assert url == live.WS
            socket = Socket()
            try:
                yield socket
            finally:
                socket.closed = True

        async def handler(request):
            assert str(request.url).startswith(live.REST)
            rig.rest_calls += 1
            rig.rest_limits.append(request.url.params.get('limit'))
            if rig.rest_stall is not None and rig.rest_calls == 1:
                await rig.rest_stall.wait()
            rows = [(item + ('100',))[:2] for item in rig.page]
            return httpx.Response(200, json=[_page_row(i, p) for i, p in rows])

        monkeypatch.setattr(live.websockets, 'connect', connect)
        self.transport = httpx.MockTransport(handler)

        monkeypatch.setattr(live, '_RECONNECT_SECONDS', 0.01)
        monkeypatch.setattr(live, '_VERIFY_INTERVAL_SECONDS', 0.02)
        monkeypatch.setattr(live, '_GATE_RETRY_SECONDS', 0.02)
        monkeypatch.setattr(live, '_WRITER_IDLE_SECONDS', 0.02)

    def client(self):
        return httpx.AsyncClient(transport=self.transport, trust_env=False)

    async def feed(self, *frames):
        for frame in frames:
            await self.frames.put(_frame(*frame) if isinstance(frame, tuple) else _frame(frame))


async def _run(owner, rig, seconds=1.0, writer=True):
    tasks = [asyncio.create_task(owner._capture_loop(rig.client())),
             asyncio.create_task(owner._verify_loop(rig.client())),
             asyncio.create_task(owner._recover_capture_gaps(rig.client()), name="gap-test")]
    if writer:
        tasks.append(asyncio.create_task(owner._writer_loop()))
    await asyncio.sleep(seconds)
    owner.close_admission()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _spool_ids(owner):
    return [r['id'] for r in owner._spool]


async def test_capture_and_corroboration_never_wait_for_a_held_gate(monkeypatch):
    rig = Rig(monkeypatch)
    gate = Gate(held=True)
    dispatch = Dispatch()
    owner = live.LiveSpotEvidenceOwner(gate, dispatch)
    rig.page = [(i,) for i in range(10, 16)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11, 12, 13, 14)
    await task
    assert _spool_ids(owner) == [10, 11, 12, 13, 14]  # capture in order, no wait
    assert owner._checks[0] >= 1 and owner._checks[1] >= 1  # corroboration ran
    assert owner.diagnostics()['native_spot_transport_verified'] is True
    assert gate.claim_calls >= 1  # writer kept trying, in background
    assert dispatch.calls == []  # nothing written under another claim
    assert owner._verified_pending is not None  # verified page retained, not dropped


async def test_writer_resumes_after_release_with_latest_verified_page(monkeypatch):
    rig = Rig(monkeypatch)
    gate = Gate(held=True)
    dispatch = Dispatch()
    owner = live.LiveSpotEvidenceOwner(gate, dispatch)
    rig.page = [(i,) for i in range(10, 16)]
    task = asyncio.create_task(_run(owner, rig, seconds=2.0))
    await rig.feed(10, 11, 12)
    await asyncio.sleep(0.2)
    gate.held = False  # old claim expires: writer must claim and write
    await rig.feed(13, 14)
    await asyncio.sleep(0.5)
    owner.close_admission()
    await asyncio.sleep(0.1)
    await task
    await owner.drain()
    assert len(dispatch.calls) >= 1
    seqs, claim = dispatch.calls[-1]
    assert seqs[-1] == 14 and seqs[0] == 10  # full verified contiguous page, latest head
    assert claim and claim.startswith('claim-')
    assert all(c[1] and c[1].startswith('claim-') for c in dispatch.calls)
    assert gate.finished == [claim]  # graceful drain released the claim


async def test_mid_stream_gap_recovered_from_platform_immediately_in_order(monkeypatch):
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(i,) for i in range(10, 15)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11)
    await asyncio.sleep(0.1)
    await rig.feed(14)  # 12,13 missed on the wire; platform page covers them
    await task
    assert _spool_ids(owner) == [10, 11, 12, 13, 14]
    assert list(owner._spool_gaps) == []  # no gap record: recovery succeeded
    assert owner._verified_pending[0] == 14
    assert [r['id'] for r in owner._verified_pending[1]] == [10, 11, 12, 13, 14]


async def test_unrecoverable_prefix_is_declared_and_capture_rebases(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 3)  # full page below
    dispatch = Dispatch()
    owner = live.LiveSpotEvidenceOwner(Gate(held=False), dispatch)
    rig.page = [(13,), (14,), (15,)]  # 12 already outside the platform's recent window
    task = asyncio.create_task(_run(owner, rig, seconds=0.8))
    await rig.feed(10, 11)
    await asyncio.sleep(0.1)
    await rig.feed(14, 15)  # live chain after the uncovered prefix
    await task
    # The gap is declared, nothing inside it is fabricated, and capture
    # resumes from the live chain instead of waiting for a prefix the
    # forward-only recent window can never return again.
    assert list(owner._spool_gaps) == [(11, 13)]
    assert _spool_ids(owner) == [14, 15]
    assert owner._pending_live == {}
    diagnostics = owner.diagnostics()
    assert diagnostics['native_spot_capture_declared_gaps'] == 1
    assert diagnostics['native_spot_capture_unrecovered_gaps'] == 0
    assert diagnostics['native_spot_capture_rows_waiting_for_gap'] == 0
    assert diagnostics['native_spot_capture_hold_reason'] is None
    # Gap recovery asks the venue for its widest recent page.
    assert '3' in rig.rest_limits
    # Old-segment corroboration never certifies the new segment's card.
    assert owner.live_card_quote('BTCUSDT') is None
    # No writer page ever crosses the declared gap.
    for sequences, _claim in dispatch.calls:
        assert not ({10, 11} & set(sequences) and {14, 15} & set(sequences))


async def test_short_page_never_declares_a_recoverable_gap(monkeypatch):
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(13,), (14,), (15,)]  # short response: window not proven complete
    task = asyncio.create_task(_run(owner, rig, seconds=1.0))
    await rig.feed(10, 11)
    await asyncio.sleep(0.1)
    await rig.feed(14, 15)
    await asyncio.sleep(0.3)
    assert _spool_ids(owner) == [10, 11]  # still waiting, nothing declared
    assert list(owner._spool_gaps) == []
    rig.page = [(12,), (13,), (14,), (15,)]  # next page closes the gap
    await task
    assert _spool_ids(owner) == [10, 11, 12, 13, 14, 15]
    assert list(owner._spool_gaps) == []


async def test_conflicting_recovered_row_holds_evidence(monkeypatch):
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(13,), (14, '999')]  # platform contradicts the live 14 row
    task = asyncio.create_task(_run(owner, rig, seconds=0.8))
    await rig.feed(10, 11)
    await asyncio.sleep(0.1)
    await rig.feed(14)
    await task
    assert _spool_ids(owner) == [10, 11]  # never rebased past a conflict
    assert owner.diagnostics()['native_spot_capture_hold_reason'] == 'conflicting_recovered_trade'
    assert owner.diagnostics()['native_spot_capture_declared_gaps'] == 0


async def test_stale_anchor_never_rebases_backwards_over_live_rows(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 3)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.gap_stall = asyncio.Event()
    actual_fetch = owner._fetch_recent_page

    async def fetch(client, **kwargs):
        if asyncio.current_task().get_name() == 'gap-test' and not rig.gap_started.is_set():
            rig.gap_started.set()
            await rig.gap_stall.wait()
        return await actual_fetch(client, **kwargs)

    monkeypatch.setattr(owner, '_fetch_recent_page', fetch)
    rig.page = [(13,), (14,), (15,)]  # full page; only 12 is missing
    task = asyncio.create_task(_run(owner, rig, seconds=0.9))
    await rig.feed(10, 11, 14)
    await asyncio.wait_for(rig.gap_started.wait(), timeout=0.3)
    # Rows accepted on a reconnected socket while the page is in flight.
    for i in (13, 15):
        owner._pending_live[i] = live.LiveSpotEvidenceOwner._normalize_page_row(_page_row(i))
    rig.gap_stall.set()
    await task
    assert _spool_ids(owner) == [13, 14, 15]  # rebased at 13, nothing deleted
    assert list(owner._spool_gaps) == [(11, 12)]
    assert owner._pending_live == {}


async def test_late_page_never_changes_held_evidence(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 3)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.gap_stall = asyncio.Event()
    actual_fetch = owner._fetch_recent_page

    async def fetch(client, **kwargs):
        if asyncio.current_task().get_name() == 'gap-test' and not rig.gap_started.is_set():
            rig.gap_started.set()
            await rig.gap_stall.wait()
        return await actual_fetch(client, **kwargs)

    monkeypatch.setattr(owner, '_fetch_recent_page', fetch)
    rig.page = [(13,), (14,), (15,)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.9))
    await rig.feed(10, 11, 14)
    await asyncio.wait_for(rig.gap_started.wait(), timeout=0.3)
    # A conflicting retained row on a reconnected socket holds evidence
    # while the recovery page is still in flight.
    owner._hold_capture_evidence('conflicting_retained_trade')
    rig.gap_stall.set()
    await task
    assert _spool_ids(owner) == [10, 11]
    assert sorted(owner._pending_live) == [14]
    assert owner.diagnostics()['native_spot_capture_declared_gaps'] == 0


async def test_rebase_time_inversion_against_watermark_holds(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_SPOOL_MAX_ROWS', 3)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 2)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(20,), (21,)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11)
    for i in (14, 15, 16, 17):  # internally ordered, older than watermark 11
        await rig.frames.put(json.dumps(
            {'e': 'trade', 's': 'BTCUSDT', 't': i, 'T': EPOCH + 5 + (i - 14), 'p': '100'}))
    await task
    assert _spool_ids(owner) == [10, 11]
    assert owner._capture_hold_reason == 'nonmonotonic_order'
    assert owner.diagnostics()['native_spot_capture_declared_gaps'] == 0


async def test_armed_fence_fixes_first_row_and_capacity_head(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_SPOOL_MAX_ROWS', 3)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 2)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    owner._armed_acceptances[(1, 'rev')] = None
    rig.page = [(20,), (21,)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.9))
    await rig.feed(10)
    await asyncio.sleep(0.1)
    assert owner._armed_acceptances[(1, 'rev')] is None  # capture not qualified yet
    await rig.feed(11)
    await asyncio.sleep(0.1)
    assert owner._armed_acceptances[(1, 'rev')]['id'] == 11  # first qualified row
    await rig.feed(20, 21, 22)
    await asyncio.sleep(0.1)
    owner._armed_acceptances[(2, 'rev')] = None
    await rig.feed(23)  # fills the buffer and triggers the rebase
    await asyncio.sleep(0.1)
    assert owner._armed_acceptances[(2, 'rev')]['id'] == 23
    await task


async def test_armed_horizon_includes_pending_rows(monkeypatch):
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(14,)]  # short page: gap stays open, rows stay pending
    task = asyncio.create_task(_run(owner, rig, seconds=0.9))
    await rig.feed(10, 11, 14, 15)  # 14,15 known before the acceptance arms
    await asyncio.sleep(0.1)
    identity = (7, 'paper-rev')
    owner._armed_acceptances[identity] = None
    owner._armed_horizons[identity] = max(owner._last_live_id, *owner._pending_live)
    assert owner._armed_horizons[identity] == 15
    owner._fix_armed_acceptances(owner._pending_live[14])  # duplicate pre-commit row
    assert owner._armed_acceptances[identity] is None
    await rig.feed(16)  # first genuinely new row
    await asyncio.sleep(0.1)
    assert owner._armed_acceptances[identity]['id'] == 16
    await task


async def test_capacity_never_declares_an_empty_gap(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_SPOOL_MAX_ROWS', 3)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 2)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(13,)]  # short page: recovery cannot declare or rebase
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11, 13, 14, 15)
    await asyncio.sleep(0.1)
    # Row 12 accepted on a reconnected socket completes the chain; the
    # next head must drain it before any capacity declaration.
    owner._pending_live[12] = live.LiveSpotEvidenceOwner._normalize_page_row(_page_row(12))
    await rig.feed(16)
    await task
    assert owner._last_live_id == 16 and _spool_ids(owner)[-1] == 16
    assert list(owner._spool_gaps) == []
    assert owner.diagnostics()['native_spot_capture_declared_gaps'] == 0


async def test_stalled_corroboration_does_not_stop_capture(monkeypatch):
    rig = Rig(monkeypatch)
    rig.rest_stall = asyncio.Event()
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(i,) for i in range(10, 17)]
    task = asyncio.create_task(_run(owner, rig, seconds=1.0))
    await rig.feed(10, 11)
    await asyncio.sleep(0.2)  # first REST call now parked inside the verify loop
    await rig.feed(12, 13, 14, 15)  # capture must keep accepting in order
    await asyncio.sleep(0.2)
    assert _spool_ids(owner) == [10, 11, 12, 13, 14, 15]
    assert owner._checks[1] == 0  # nothing verified while the page is stalled
    rig.rest_stall.set()
    await asyncio.sleep(0.3)
    await task
    assert _spool_ids(owner) == [10, 11, 12, 13, 14, 15]
    assert owner._checks[1] >= 1  # corroboration caught up afterwards
    assert owner._verified_pending[0] == 15


async def test_stalled_gap_recovery_keeps_receiving_live_rows(monkeypatch):
    rig = Rig(monkeypatch)
    rig.gap_stall = asyncio.Event()
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    actual_fetch = owner._fetch_recent_page

    async def fetch(client, **kwargs):
        if asyncio.current_task().get_name() == 'gap-test':
            rig.gap_started.set()
            await rig.gap_stall.wait()
        return await actual_fetch(client)

    monkeypatch.setattr(owner, '_fetch_recent_page', fetch)
    rig.page = [(i,) for i in range(10, 19)]
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11, 14)
    try:
        await asyncio.wait_for(rig.gap_started.wait(), timeout=0.3)
        await rig.feed(15, 16, 17, 18)
        await asyncio.sleep(0.05)
        assert _spool_ids(owner) == [10, 11]
        assert sorted(owner._pending_live) == [14, 15, 16, 17, 18]
    finally:
        rig.gap_stall.set()
        await task
    assert _spool_ids(owner) == list(range(10, 19))
    assert owner._pending_live == {}


# ----------------------------------------------------------------------
# Real-PostgreSQL proof: capture proceeds under a live foreign claim, and
# after it expires the writer binds, activates and closes 50% exactly once.
# ----------------------------------------------------------------------

import os as _os

import pytest as _pytest
from sqlalchemy import text as _text

from tests.test_pg_locking import engine, factory  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept

_PG_URL = _os.environ.get('CG_TEST_PG_URL', '')


@_pytest.fixture
def gate_table(engine):
    import runpy
    upgrade = runpy.run_path('alembic/versions/20261214c_spot_probe_gate.py')['upgrade']
    add_expiry = runpy.run_path('alembic/versions/20261214d_spot_claim_expiry.py')['upgrade']
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    with engine.begin() as conn:
        conn.execute(_text('DROP TABLE IF EXISTS native_spot_probe_gate'))
        with Operations.context(MigrationContext.configure(conn)):
            upgrade()
            add_expiry()
    from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate
    try:
        yield PostgresSpotProbeGate(engine)
    finally:
        with engine.begin() as conn:
            conn.execute(_text('DROP TABLE native_spot_probe_gate'))


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_pg_capture_under_foreign_claim_then_writer_commits_once(factory, gate_table, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    rid = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    gate = gate_table
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate.fences_writer)
    stalled, release = threading.Event(), threading.Event()
    armed = threading.Event()
    apply_sync = dispatch._apply_sync

    def stalled_writer(*args, **kwargs):
        if armed.is_set() and not stalled.is_set():
            stalled.set()
            assert release.wait(4), "test did not release the writer"
        return apply_sync(*args, **kwargs)

    monkeypatch.setattr(dispatch, "_apply_sync", stalled_writer)
    foreign = await asyncio.to_thread(gate.claim)
    assert foreign, 'fixture could not take the claim'

    rig = Rig(monkeypatch)
    rig.page = [(10, '95'), (11, '96')]
    owner = live.LiveSpotEvidenceOwner(gate, dispatch)
    tasks = [asyncio.create_task(owner._capture_loop(rig.client())),
             asyncio.create_task(owner._verify_loop(rig.client())),
             asyncio.create_task(owner._writer_loop())]
    try:
        await rig.feed((10, '95'), (11, '96'))
        await asyncio.sleep(0.5)
        with factory() as s:
            rec = s.get(Recommendation, rid)
            assert rec.status.value == 'PENDING' and rec.native_entry_progress is None
        assert _spool_ids(owner) == [10, 11]  # capture and corroboration never waited

        # The foreign claim expires (the owner-observed 12:09:17 scenario).
        def _expire_foreign():
            with gate.engine.begin() as conn:
                conn.execute(_text('UPDATE native_spot_probe_gate SET claim=NULL, claim_expires_at=NULL WHERE id=1'))
        await asyncio.to_thread(_expire_foreign)
        for _ in range(50):
            await asyncio.sleep(0.1)
            with factory() as s:
                if s.get(Recommendation, rid).native_entry_progress is not None:
                    break
        else:
            raise AssertionError('writer never bound the fence after the claim expired')
        with factory() as s:
            marker = s.get(Recommendation, rid).native_entry_progress['sequence_fence']
            assert marker['point']['sequence'] == 11

        armed.set()
        await rig.feed((12, '99'))
        assert await asyncio.to_thread(stalled.wait, 2)
        # A newer REST window no longer contains the committed fence. Capture
        # still observes both later rows and the writer uses the retained prefix.
        rig.page = [(13, '101'), (14, '120')]
        await rig.feed((13, '101'), (14, '120'))
        for _ in range(30):
            if _spool_ids(owner) == [10, 11, 12, 13, 14]:
                break
            await asyncio.sleep(0.01)
        assert _spool_ids(owner) == [10, 11, 12, 13, 14]
        with factory() as s:
            assert s.get(Recommendation, rid).status.value == 'PENDING'
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.1)
            with factory() as s:
                events = [e.event_type for e in s.get(Recommendation, rid).events]
                if 'PARTIAL' in events:
                    break
        else:
            raise AssertionError('writer never committed the ordered sequence')
        with factory() as s:
            rec = s.get(Recommendation, rid)
            events = [e.event_type for e in rec.events]
            assert events.count('ACTIVATED') == 1 and events.count('TP1_HIT') == 1
            assert events.count('PARTIAL') == 1
            assert rec.open_size_percent == 50

        def take_over_expired_writer():
            with gate.engine.begin() as conn:
                previous = conn.execute(_text('SELECT claim FROM native_spot_probe_gate WHERE id=1')).scalar_one()
                conn.execute(_text('UPDATE native_spot_probe_gate SET claim_expires_at=clock_timestamp() WHERE id=1'))
            other = gate.claim()
            assert other and previous and previous != other
            assert gate.begin_observation(other)
            assert gate.ownership(previous) is False and gate.ownership(other) is True
            return other

        other = await asyncio.to_thread(take_over_expired_writer)
        await rig.feed((15, '89'))
        await _await_state(lambda: len(_spool_ids(owner)) == 6)
        # Wait for the actual locked writer to refuse the stale token, before
        # expiring the new external holder. The stop stays pending meanwhile.
        await _await_state(lambda: owner._writer_trace is None or owner._writer_trace.fence_refused())
        assert await asyncio.to_thread(gate.ownership, other) is True
        with factory() as s:
            assert s.get(Recommendation, rid).open_size_percent == 50
        await asyncio.to_thread(_expire_foreign)

        def terminal():
            with factory() as s:
                row = s.get(Recommendation, rid)
                return ([e for e in sorted(row.events, key=lambda e: e.id)]
                        if row.status.value == 'CLOSED' else None)

        events = await _await_state(terminal)
        assert [e.event_type for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        final = events[-1].event_data
        assert final['sequence'] == 15 and final['remaining_close_percent'] == '50'
        with factory() as s:
            assert s.get(Recommendation, rid).exit_price == 90
    finally:
        release.set()
        owner.close_admission()
        for task in tasks:
            task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException) and not isinstance(r, asyncio.CancelledError):
                import traceback
                traceback.print_exception(r)
        await owner.drain()
    with gate.engine.begin() as conn:
        leftover = conn.execute(_text('SELECT claim FROM native_spot_probe_gate WHERE id=1')).scalar_one()
    # Shutdown may interrupt an in-flight SQL await. Its claim must stay held
    # unless the writer observed settlement before stopping.
    if owner._writer_safe_to_finish:
        assert leftover is None


async def _await_state(check, seconds=3):
    async with asyncio.timeout(seconds):
        while not (value := check()):
            await asyncio.sleep(0.01)
        return value


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
@_pytest.mark.parametrize('stall', ['alert', 'index', 'writer', 'gap-recovery', 'capture', 'audit'])
async def test_runtime_records_ordered_ws_after_stall_or_observer_death(factory, gate_table, monkeypatch, stall):
    from unittest.mock import MagicMock
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from capitalguard.interfaces.api import main as api

    rec_id = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    repo = RecommendationRepository()
    life = LifecycleService(repo, MagicMock())
    alert = AlertService(life, MagicMock(), repo, MagicMock())
    life.alert_service = alert
    alert.price_queue = asyncio.Queue()
    dispatch = NativeSpotSequenceDispatch(life, factory, factory.begin, paper_analyst=3696045,
                                          writer_fence=gate_table.fences_writer)
    owner = live.LiveSpotEvidenceOwner(gate_table, dispatch)
    alert.native_stage_b_evidence_owner = owner
    rig = Rig(monkeypatch)
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **kwargs: client)
    # Prove the buffered page commits its bound cut, entry and partial
    # without borrowing a retry/idle tick from the writer.
    monkeypatch.setattr(live, '_WRITER_IDLE_SECONDS', 30.0)
    monkeypatch.setattr(live, '_WORKER_RESTART_MIN_SECONDS', 0.01)
    rig.rest_stall = None if stall == 'audit' else asyncio.Event()
    if stall in ('gap-recovery', 'audit'):
        fetch_page = owner._fetch_recent_page
        failed = False

        async def kill_on_fetch(client, **kwargs):
            nonlocal failed
            if not failed and asyncio.current_task().get_name() == f'native-spot-{stall}':
                failed = True
                raise RuntimeError('fixture: observer died after consuming its wake')
            return await fetch_page(client, **kwargs)

        monkeypatch.setattr(owner, '_fetch_recent_page', kill_on_fetch)
    started = asyncio.Event()
    index_release = threading.Event()
    writer_release = threading.Event()
    ownership_started = asyncio.Event()
    alert_release = asyncio.Event()
    loop = asyncio.get_running_loop()
    children = []
    monkeypatch.setattr(api, '_register_background_task', children.append)

    async def index():
        if stall == 'index':
            loop.call_soon_threadsafe(started.set)
            assert index_release.wait(5), 'startup index parked the capture loop'
        return True

    async def alert_send(_key, _payload):
        started.set()
        await alert_release.wait()

    monkeypatch.setattr(alert, 'build_triggers_index', index)
    monkeypatch.setattr(alert, '_dispatch_to_symbol', alert_send)
    def start_alert():
        alert._triggers_lock = asyncio.Lock()
        alert.active_triggers = {'ETHUSDT:Futures': [{'id': 1}]}
        children.append(asyncio.create_task(alert._route_ticks()))

    monkeypatch.setattr(alert, 'start', start_alert)
    startup = asyncio.create_task(api._start_market_observers(alert, owner))
    try:
        if stall == 'alert':
            await asyncio.wait_for(startup, 2)
            await alert.price_queue.put({'symbol': 'ETHUSDT', 'market': 'Futures', 'low': 9, 'high': 10, 'close': 10})
        if stall in ('alert', 'index'):
            await asyncio.wait_for(started.wait(), 2)
        if stall == 'index':
            assert not startup.done()

        def stored():
            with factory() as session:
                rec = session.get(Recommendation, rec_id)
                return rec.native_entry_progress, rec.open_size_percent, [
                    e.event_type for e in sorted(rec.events, key=lambda e: e.id)]

        with factory() as session:
            revision = session.get(Recommendation, rec_id).native_acceptance_revision
        owner.arm_paper_acceptance(rec_id, revision)
        await rig.feed((10, '95'), (11, '96'))
        await _await_state(lambda: (stored()[0] or {}).get('sequence_fence'))
        if stall == 'writer':
            original_snapshot = dispatch.snapshot
            original_owns = gate_table.ownership
            invoked = threading.Event()

            def broken_snapshot():
                if not invoked.is_set():
                    invoked.set()
                    raise RuntimeError('fixture: writer died')
                return original_snapshot()

            def delayed_ownership(claim):
                loop.call_soon_threadsafe(ownership_started.set)
                assert writer_release.wait(4), 'fixture did not release reconciliation'
                return original_owns(claim)

            monkeypatch.setattr(dispatch, 'snapshot', broken_snapshot)
            monkeypatch.setattr(gate_table, 'ownership', delayed_ownership)
            await rig.feed((12, '99'))
            await asyncio.wait_for(ownership_started.wait(), 2)
            await rig.feed((13, '101'), (14, '120'))
            await _await_state(lambda: _spool_ids(owner) == [10, 11, 12, 13, 14])
            assert stored()[2] == ['CREATED_PENDING']
            assert owner._writer_restarts == 0 and owner._writer_status == 'reconciling_claim'
            writer_release.set()
        elif stall == 'gap-recovery':
            # No subsequent WS wake: the restarted recovery must re-arm the
            # consumed signal and recover 12 and 13 from this exact page.
            rig.page = [(12, '99'), (13, '101'), (14, '120')]
            await rig.feed((14, '120'))
        elif stall == 'capture':
            record = owner._record_live_row
            failed = False

            def kill_after_record(row):
                nonlocal failed
                record(row)
                if row['id'] == 12 and not failed:
                    failed = True
                    raise RuntimeError('fixture: unexpected socket-loop failure')

            monkeypatch.setattr(owner, '_record_live_row', kill_after_record)
            await rig.feed((12, '99'))
            await _await_state(lambda: owner._observer_restarts['capture'] == 1)
            await rig.feed((13, '101'), (14, '120'))
            await _await_state(lambda: owner._generation >= 2)
        else:
            if stall == 'audit':
                rig.page = [(10, '95'), (11, '96'), (12, '99'), (13, '101'), (14, '120')]
                await _await_state(lambda: owner._observer_restarts['audit'] == 1 and owner._checks[1] >= 1)
            await rig.feed((12, '99'), (13, '101'), (14, '120'))
        await _await_state(lambda: 'PARTIAL' in stored()[2])
        if stall in owner._observer_restarts:
            assert owner.diagnostics()['native_spot_observer_restarts'][stall] == 1
        if stall == 'writer':
            assert owner._writer_restarts == 1 and owner._writer_status == 'recording'
            await rig.feed((14, '120'), (15, '121'))
            await _await_state(lambda: _spool_ids(owner)[-1] == 15)
            await asyncio.sleep(0.05)  # let the newly queued batch reach the idempotent writer

        assert _spool_ids(owner) == [10, 11, 12, 13, 14] + ([15] if stall == "writer" else [])
        assert stored()[1:] == (50, ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL'])
        if stall != 'audit':
            assert owner._checks[1] == 0
        assert not index_release.is_set() and not alert_release.is_set()
    finally:
        index_release.set()
        writer_release.set()
        alert_release.set()
        if rig.rest_stall is not None:
            rig.rest_stall.set()
        await asyncio.gather(startup, return_exceptions=True)
        owner.close_admission()
        for task in children:
            task.cancel()
        await asyncio.gather(*children, return_exceptions=True)
        await owner.drain()


async def test_gap_overflow_declares_gap_and_rebases_instead_of_holding(monkeypatch):
    rig = Rig(monkeypatch)
    monkeypatch.setattr(live, '_SPOOL_MAX_ROWS', 3)
    monkeypatch.setattr(live, '_GAP_RECOVERY_PAGE_ROWS', 2)  # full page below
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(20,), (21,)]  # no missing prefix in the recent window
    task = asyncio.create_task(_run(owner, rig, seconds=0.6))
    await rig.feed(10, 11, 20, 21, 22, 23)
    await _await_state(lambda: (owner._last_live_id or 0) >= 23)
    prior = owner._last_live_at
    await rig.feed(24, 25)
    await _await_state(lambda: owner._last_live_at > prior and owner._last_live_id == 25)
    # Evidence is not held for the life of the process: the uncovered
    # prefix is declared once and capture continues on the live segment.
    assert list(owner._spool_gaps) == [(11, 19)]
    assert _spool_ids(owner)[-1] == 25
    assert owner._pending_live == {}
    diagnostics = owner.diagnostics()
    assert diagnostics['native_spot_capture_hold_reason'] is None
    assert diagnostics['native_spot_capture_declared_gaps'] == 1
    assert diagnostics['native_spot_capture_rows_waiting_for_gap'] == 0
    await task


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_runtime_paper_save_binds_postacceptance_fence_under_foreign_claim(factory, gate_table, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    # _accept uses the real paper CreationService transaction and commits the
    # same CREATED_PENDING record used by the Telegram paper save callback.
    rec_id = await asyncio.to_thread(_accept, factory, paper=True)
    foreign = await asyncio.to_thread(gate_table.claim)
    assert foreign and await asyncio.to_thread(gate_table.begin_observation, foreign)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate_table.fences_writer)
    owner = live.LiveSpotEvidenceOwner(gate_table, dispatch)
    rig = Rig(monkeypatch)
    rig.rest_stall = asyncio.Event()  # acceptance anchoring is not an audit
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **kwargs: client)
    original_snapshot = dispatch.snapshot
    snapshot_done = asyncio.Event()
    loop = asyncio.get_running_loop()
    def mark_snapshot():
        rows = original_snapshot()
        loop.call_soon_threadsafe(snapshot_done.set)
        return rows
    monkeypatch.setattr(dispatch, 'snapshot', mark_snapshot)
    runner = asyncio.create_task(owner.run())
    try:
        await rig.feed((10, '95'), (11, '96'))
        await asyncio.wait_for(snapshot_done.wait(), 2)
        await _await_state(lambda: not owner._acceptance_live_event.is_set())
        await rig.feed((12, '98'))
        def progress():
            with factory() as session:
                return session.get(Recommendation, rec_id).native_entry_progress
        matched = await _await_state(progress)
        assert matched['sequence_fence']['point']['sequence'] == 12
        # Publish a later entry crossing; the foreign hold still fences every
        # financial effect. The anchor cannot change or manufacture activation.
        await rig.feed((13, '99'), (14, '101'), (15, '125'))
        await _await_state(lambda: _spool_ids(owner)[-1] == 15)
        assert await asyncio.to_thread(gate_table.ownership, foreign) is True
        with factory() as session:
            rec = session.get(Recommendation, rec_id)
            assert rec.status.value == 'PENDING' and rec.open_size_percent == 100
            assert [e.event_type for e in rec.events] == ['CREATED_PENDING']
            assert rec.native_entry_progress == matched
        assert owner.diagnostics()['native_spot_writer_status'] == 'awaiting_claim'
    finally:
        owner.close_admission()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await owner.drain()


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_abandoned_short_writer_expires_naturally_and_records_while_audit_stays_parked(factory, gate_table, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    rec_id = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    rig = Rig(monkeypatch)
    rig.rest_stall = asyncio.Event()
    monkeypatch.setattr(type(gate_table), 'WRITER_LEASE_SECONDS', 2)
    monkeypatch.setattr(live, '_WRITER_RENEW_SECONDS', 0.5)
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **kwargs: client)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate_table.fences_writer)
    owner = live.LiveSpotEvidenceOwner(gate_table, dispatch)
    sampled = asyncio.Event()
    suspended = asyncio.Event()
    original = dispatch.snapshot
    loop = asyncio.get_running_loop()

    def snapshot():
        rows = original()
        loop.call_soon_threadsafe(sampled.set)
        return rows

    async def abandoned_writer():
        token = await asyncio.to_thread(gate_table.claim_writer)
        assert token
        suspended.set()
        await asyncio.Future()  # never renews or releases while successor writes

    def record():
        with factory() as session:
            row = session.get(Recommendation, rec_id)
            return row.native_entry_progress, row.open_size_percent, sorted(row.events, key=lambda e: e.id)

    monkeypatch.setattr(dispatch, 'snapshot', snapshot)
    old = asyncio.create_task(abandoned_writer())
    await asyncio.wait_for(suspended.wait(), 2)
    with gate_table.engine.connect() as conn:
        old_token = conn.execute(_text('SELECT claim FROM native_spot_probe_gate')).scalar_one()
    successor = asyncio.create_task(owner.run())
    try:
        await rig.feed((10, '95'), (11, '96'))
        await asyncio.wait_for(sampled.wait(), 2)
        await _await_state(lambda: not owner._acceptance_live_event.is_set())
        await rig.feed((12, '98'))
        fence = await _await_state(lambda: record()[0])
        assert fence['sequence_fence']['point']['sequence'] == 12
        await rig.feed((13, '99'), (14, '101'), (15, '125'))
        assert await asyncio.to_thread(gate_table.ownership, old_token) is True
        assert [event.event_type for event in record()[2]] == ['CREATED_PENDING']
        await _await_state(lambda: record()[1] == 50, seconds=5)
        await rig.feed((16, '89'))
        await _await_state(lambda: any(e.event_type == 'FINAL_CLOSE' for e in record()[2]))
        _, size, rows = record()
        assert size == 0
        assert [e.event_type for e in rows] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        assert rows[1].event_data['sequence'] == 14 and rows[-1].event_data['sequence'] == 16
        assert rows[-1].event_data['remaining_close_percent'] == '50'
        assert not old.done() and rig.rest_calls == 1 and owner._checks[0] == 0
        assert not await asyncio.to_thread(gate_table.renew_writer, old_token)
        assert not await asyncio.to_thread(gate_table.release_writer, old_token)
    finally:
        owner.close_admission()
        for task in (old, successor):
            task.cancel()
        await asyncio.gather(old, successor, return_exceptions=True)
        await owner.drain()


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_postcommit_first_socket_row_binds_during_stalled_effect_and_discovery(factory, gate_table, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    old_id = await asyncio.to_thread(_accept, factory, paper=True)
    rig = Rig(monkeypatch)
    rig.rest_stall = asyncio.Event()
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **_: client)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate_table.fences_writer)
    owner = live.LiveSpotEvidenceOwner(gate_table, dispatch)
    started, release = threading.Event(), threading.Event()
    original_apply = dispatch._apply_sync

    async def parked_discovery(_client):
        await asyncio.Future()

    def parked_old_effect(item_id, *args, **kwargs):
        if item_id == old_id and not started.is_set():
            started.set()
            assert release.wait(5), 'fixture waited too long to continue the effect writer'
        return original_apply(item_id, *args, **kwargs)

    monkeypatch.setattr(owner, '_discover_committed_acceptances', parked_discovery)
    monkeypatch.setattr(dispatch, '_apply_sync', parked_old_effect)
    runner = asyncio.create_task(owner.run())
    try:
        await rig.feed((10, '95'), (11, '96'))
        assert await asyncio.to_thread(started.wait, 2)
        # The existing paper CreationService actually commits at this point;
        # Telegram's real post-commit callback arms the same owner method.
        rec_id = await asyncio.to_thread(_accept, factory, paper=True, targets=[
            {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
        ])
        with factory() as session:
            revision = session.get(Recommendation, rec_id).native_acceptance_revision
        owner.arm_paper_acceptance(rec_id, revision)
        await rig.feed((12, '97'), (13, '99'), (14, '101'), (15, '125'))

        def stored():
            with factory() as session:
                row = session.get(Recommendation, rec_id)
                return row.native_entry_progress or {}, row.open_size_percent, sorted(row.events, key=lambda e: e.id)

        fence = await _await_state(lambda: stored()[0].get('sequence_fence'))
        assert fence['point']['sequence'] == 12  # not the latest batch head or the first post-release row
        assert not release.is_set() and owner._checks[0] == 0
        assert [event.event_type for event in stored()[2]] == ['CREATED_PENDING']
        release.set()
        await _await_state(lambda: stored()[1] == 50)
        _, size, events = stored()
        assert size == 50
        assert [event.event_type for event in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL']
        assert events[1].event_data['sequence'] == 14
    finally:
        release.set()
        owner.close_admission()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await owner.drain()


def _captured_row(i=10, price='95'):
    from capitalguard.application.services.native_stage_b_spot_source import BoundedSpotEvidenceSource
    source = BoundedSpotEvidenceSource('BTCUSDT', 1)
    assert source.observe_stream_trade(json.loads(_frame(i, price)), generation=1, time_unit='us')
    return source.freeze_horizon()[0]


def _fence_sequence(factory, rec_id):
    from capitalguard.infrastructure.db.models import Recommendation
    with factory() as session:
        progress = session.get(Recommendation, rec_id).native_entry_progress or {}
    point = (progress.get('sequence_fence') or {}).get('point') or {}
    return point.get('sequence')


def _acceptance_lane_owner(factory, gate_table, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    rig = Rig(monkeypatch)
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **_: client)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate_table.fences_writer)
    return rig, dispatch, live.LiveSpotEvidenceOwner(gate_table, dispatch)


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_frozen_acceptance_rewakes_after_overflow_without_new_admission(factory, gate_table, monkeypatch):
    from capitalguard.infrastructure.db.models import Recommendation

    rec_id = await asyncio.to_thread(_accept, factory, paper=True)
    rig, dispatch, owner = _acceptance_lane_owner(factory, gate_table, monkeypatch)
    bind_calls = []
    original_bind = dispatch.bind_acceptance_only

    def counting_bind(ids, point):
        bind_calls.append((tuple(ids), point.sequence))
        return original_bind(ids, point)

    monkeypatch.setattr(dispatch, 'bind_acceptance_only', counting_bind)
    owner._capture_overflow = True  # capture evidence held when the lane first wakes
    with factory() as session:
        revision = session.get(Recommendation, rec_id).native_acceptance_revision
    identity = (rec_id, revision)
    owner._armed_acceptances[identity] = _captured_row()
    owner._acceptance_work.set()
    runner = asyncio.create_task(owner.run())
    try:
        await asyncio.sleep(0.15)  # several _GATE_RETRY_SECONDS passes (0.02)
        assert bind_calls == []  # overflow skips attempts but must not consume the wake
        owner._capture_overflow = False
        await _await_state(lambda: _fence_sequence(factory, rec_id) == 10)
        assert bind_calls == [((identity,), 10)]  # same frozen row, no new admission
    finally:
        owner.close_admission()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await owner.drain()


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
async def test_frozen_acceptance_rewakes_after_bind_task_restart(factory, gate_table, monkeypatch):
    from capitalguard.infrastructure.db.models import Recommendation

    rec_id = await asyncio.to_thread(_accept, factory, paper=True)
    rig, dispatch, owner = _acceptance_lane_owner(factory, gate_table, monkeypatch)
    attempts = []
    original_bind = dispatch.bind_acceptance_only

    def dying_bind(ids, point):
        attempts.append(point.sequence)
        if len(attempts) == 1:
            raise ValueError('fixture: acceptance lane died')
        return original_bind(ids, point)

    monkeypatch.setattr(dispatch, 'bind_acceptance_only', dying_bind)
    with factory() as session:
        revision = session.get(Recommendation, rec_id).native_acceptance_revision
    owner.arm_paper_acceptance(rec_id, revision)
    runner = asyncio.create_task(owner.run())
    try:
        await rig.feed((9, '94'), (10, '95'))  # capture qualifies on the second contiguous row
        # The supervisor restarts the lane; the same frozen row is retried.
        await _await_state(lambda: _fence_sequence(factory, rec_id) == 10)
        assert owner._observer_restarts['acceptance-bind'] == 1
        assert attempts == [10, 10]
    finally:
        owner.close_admission()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await owner.drain()


@_pytest.mark.skipif(not _PG_URL, reason='disposable PostgreSQL only')
@_pytest.mark.parametrize('broken_timing_sink', (False, True))
async def test_effect_timing_commits_from_live_rows_while_evidence_checks_are_parked(
    factory, gate_table, monkeypatch, caplog, broken_timing_sink,
):
    import logging
    import re
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    rec_id = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    rig = Rig(monkeypatch)
    rig.rest_stall = asyncio.Event()
    client = rig.client()
    monkeypatch.setattr(live.httpx, 'AsyncClient', lambda **_: client)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                          factory.begin, paper_analyst=3696045, writer_fence=gate_table.fences_writer)
    owner = live.LiveSpotEvidenceOwner(gate_table, dispatch)
    discovery_parked = asyncio.Event()

    async def parked_proof(_client):
        discovery_parked.set()
        await asyncio.Future()

    monkeypatch.setattr(owner, '_discover_committed_acceptances', parked_proof)
    caplog.set_level(logging.INFO, logger='uvicorn.error.capitalguard.native_spot')
    dropped = []
    info = live._log.info

    def sink(message, *args, **kwargs):
        if broken_timing_sink and message.startswith('native_spot effect_timing ') and not dropped:
            dropped.append(args[1])
            raise OSError('fixture: diagnostics sink closed')
        return info(message, *args, **kwargs)

    monkeypatch.setattr(live._log, 'info', sink)
    with factory() as session:
        revision = session.get(Recommendation, rec_id).native_acceptance_revision
    owner.arm_paper_acceptance(rec_id, revision)

    def effects():
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith('native_spot effect_timing ')]

    runner = asyncio.create_task(owner.run())
    try:
        await asyncio.wait_for(discovery_parked.wait(), 2)
        await rig.feed((9, '94'), (10, '95'))
        await _await_state(lambda: _fence_sequence(factory, rec_id) == 10)
        # One transport, no later audit response or proof discovery required.
        # One row is enough to advance each effect; do not send an extra tick
        # after the result that the test is waiting for.
        await rig.feed((11, '99'), (12, '101'))
        await _await_state(lambda: dropped if broken_timing_sink else len(effects()) == 1)
        with factory() as session:
            assert sum(e.event_type == 'ACTIVATED' for e in session.get(Recommendation, rec_id).events) == 1
        assert owner._writer_restarts == 0  # logging failed after commit, not the writer
        await rig.feed((13, '121'))
        await _await_state(lambda: len(effects()) == 3 - int(broken_timing_sink))
        await rig.feed((14, '89'))
        await _await_state(lambda: len(effects()) == 4 - int(broken_timing_sink))
        assert owner._writer_restarts == 0
        assert dropped == (['ACTIVATED'] if broken_timing_sink else [])
        assert owner._effect_timing_log_failures == int(broken_timing_sink)
        assert not rig.rest_stall.is_set() and owner._checks[0] == 0
        with factory() as session:
            rec = session.get(Recommendation, rec_id)
            stored = sorted(rec.events, key=lambda event: event.id)
            assert rec.open_size_percent == 0
            assert [(row.event_type, row.event_data.get('sequence')) for row in stored[1:]] == [
                ('ACTIVATED', 12), ('TP1_HIT', 13), ('PARTIAL', 13), ('FINAL_CLOSE', 14),
            ]
        expected = [('ACTIVATED', 12), ('TP1_HIT', 13), ('PARTIAL', 13), ('FINAL_CLOSE', 14)]
        for message, (kind, sequence) in zip(effects(), expected[int(broken_timing_sink):]):
            assert f'item={rec_id} event={kind} sequence={sequence} venue_us={EPOCH + sequence}' in message
            durations = dict(re.findall(r'(\w+)_ms=(\d+\.\d+)', message))
            assert set(durations) == {'receipt_to_contiguous', 'contiguous_to_batch', 'batch_to_apply',
                                      'apply_to_staged', 'staged_to_commit', 'receipt_to_commit'}
            measured = sum(float(value) for key, value in durations.items() if key != 'receipt_to_commit')
            assert abs(measured - float(durations['receipt_to_commit'])) < .005
            assert revision not in message
    finally:
        owner.close_admission()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await owner.drain()


def test_effect_timing_does_not_emit_rolled_back_or_unconfirmed_samples():
    from contextlib import contextmanager
    from types import SimpleNamespace
    from capitalguard.application.services.native_stage_b_spot_trace import (
        _ACTIVE, ProbeTrace, note_timed_effect, timed_effect_savepoint, timed_effect_write_scope,
    )

    @contextmanager
    def committed():
        yield object()

    @contextmanager
    def unconfirmed():
        yield object()
        raise RuntimeError('no commit confirmation')

    trace = ProbeTrace(((71, 'fixture'),), batch_start_ns=1)
    point = SimpleNamespace(sequence=12, venue_ts_us=EPOCH + 12)
    token = _ACTIVE.set(trace)
    try:
        with pytest.raises(RuntimeError), timed_effect_write_scope(unconfirmed, 71):
            note_timed_effect('ACTIVATED', point)
        assert trace.committed_effects == []
        with timed_effect_write_scope(committed, 71):
            with pytest.raises(ValueError), timed_effect_savepoint():
                note_timed_effect('PARTIAL', point)
                raise ValueError('savepoint rolled back')
            assert trace.committed_effects == []
            with timed_effect_savepoint():
                note_timed_effect('ACTIVATED', point)
        _, _, _, effects = trace.committed_effects[0]
        assert [(kind, sequence) for kind, sequence, _, _ in effects] == [('ACTIVATED', 12)]
    finally:
        _ACTIVE.reset(token)


async def test_timing_emitter_cannot_mask_original_writer_error(monkeypatch):
    dispatch = Dispatch()
    failure = RuntimeError('original writer settlement error')

    async def failed_apply(*args, **kwargs):
        raise failure

    def failed_log(_trace):
        raise OSError('unavailable timing emitter')

    owner = live.LiveSpotEvidenceOwner(Gate(held=False), dispatch)
    owner._spool.append(_captured_row())
    owner._capture_qualified = True
    owner._page_event.set()
    monkeypatch.setattr(dispatch, 'apply', failed_apply)
    monkeypatch.setattr(owner, '_log_committed_timing', failed_log)
    with pytest.raises(RuntimeError) as exc:
        await owner._writer_loop()
    assert exc.value is failure
    assert not owner._writer_safe_to_finish
    assert owner._effect_timing_log_failures == 1


def test_timing_clock_failure_before_commit_does_not_stop_write(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from capitalguard.application.services import native_stage_b_spot_trace as trace

    def unavailable_clock():
        raise OSError('timing clock unavailable')

    committed = []

    @contextmanager
    def write():
        yield object()
        committed.append(True)

    stamps = iter((1, None, 3))

    def sampled_clock():
        stamp = next(stamps)
        return stamp if stamp is not None else unavailable_clock()

    context = trace.ProbeTrace(((71, 'fixture'),), batch_start_ns=1)
    token = trace._ACTIVE.set(context)
    try:
        monkeypatch.setattr(trace.time, 'monotonic_ns', sampled_clock)
        with trace.timed_effect_write_scope(write, 71):
            trace.note_timed_effect('ACTIVATED', SimpleNamespace(sequence=12, venue_ts_us=EPOCH + 12))
        assert committed == [True]
        assert context.committed_effects == []
    finally:
        trace._ACTIVE.reset(token)


async def test_display_reads_current_corroborated_socket_only_without_writer(monkeypatch):
    from datetime import datetime, timezone
    from decimal import Decimal

    monkeypatch.setitem(globals(), 'EPOCH', int(datetime.now(timezone.utc).timestamp() * 1_000_000))
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(), Dispatch())
    rig.page = [(101, '42798.10'), (102, '42801.25')]
    async with rig.client() as client:
        capture = asyncio.create_task(owner._capture_loop(client))
        audit = asyncio.create_task(owner._verify_loop(client))
        try:
            await rig.feed((101, '42798.10'), (102, '42801.25'))
            async with asyncio.timeout(1):
                while owner.live_card_quote('BTCUSDT') is None:
                    await asyncio.sleep(0.005)
            quote = owner.live_card_quote('BTCUSDT')
            assert (quote.market, quote.source, quote.price) == ('Spot', 'BINANCE_WS', Decimal('42801.25'))
            assert quote.observed_at == datetime.fromtimestamp((EPOCH + 102) / 1_000_000, timezone.utc)
            assert owner.live_card_quote('ETHUSDT') is None
            await rig.feed((104, '42802.50'))
            async with asyncio.timeout(1):
                while not owner._pending_live:
                    await asyncio.sleep(0.005)
            assert owner.live_card_quote('BTCUSDT') is None  # a buffered jump is not display proof
            assert not owner._on_verified_page.calls
            assert not owner._gate.claim_calls
        finally:
            for task in (capture, audit):
                task.cancel()
            await asyncio.gather(capture, audit, return_exceptions=True)
    assert owner._card_live_tick is None
