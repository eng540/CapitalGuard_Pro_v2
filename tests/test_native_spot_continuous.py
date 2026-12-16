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

    def claim(self):
        self.claim_calls += 1
        if self.held:
            return None
        return 'claim-%d' % self.claim_calls

    def begin_observation(self, claim):
        return True

    def finish(self, claim, delay):
        self.finished.append((claim, delay))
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
    assert gate.finished == [(claim, 60)]  # graceful drain released the claim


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


async def test_unrecoverable_prefix_is_recorded_and_never_fabricated(monkeypatch):
    rig = Rig(monkeypatch)
    owner = live.LiveSpotEvidenceOwner(Gate(held=True), Dispatch())
    rig.page = [(13,), (14,)]  # 12 already outside the platform's recent window
    task = asyncio.create_task(_run(owner, rig, seconds=0.8))
    await rig.feed(10, 11)
    await asyncio.sleep(0.1)
    await rig.feed(14)
    await task
    assert _spool_ids(owner) == [10, 11]  # ordered watermark never crosses uncovered prefix
    assert sorted(owner._pending_live) == [14]  # raw live row is not lost or treated as verified
    assert list(owner._spool_gaps) == [(11, 13)]
    assert owner._verified_pending is None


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

    async def fetch(client):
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
