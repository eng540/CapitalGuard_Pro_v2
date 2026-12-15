import asyncio

import httpx
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate
from tests.test_pg_locking import engine, pytestmark  # noqa: F401


@pytest.fixture
def gate(engine):
    import runpy
    upgrade = runpy.run_path('alembic/versions/20261214c_spot_probe_gate.py')['upgrade']
    add_expiry = runpy.run_path('alembic/versions/20261214d_spot_claim_expiry.py')['upgrade']
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE IF EXISTS native_spot_probe_gate'))
        with Operations.context(MigrationContext.configure(conn)):
            upgrade()
            add_expiry()
    try:
        yield PostgresSpotProbeGate(engine)
    finally:
        with engine.begin() as conn:
            conn.execute(text('DROP TABLE native_spot_probe_gate'))


@pytest.mark.asyncio
async def test_concurrent_workers_and_restart_respect_persisted_retry_after(gate, monkeypatch):
    begun, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def rejected(self, client):
        seen.append(self)
        begun.set()
        await release.wait()
        request = httpx.Request('GET', 'https://data-api.binance.vision/api/v3/trades')
        response = httpx.Response(429, request=request, headers={'Retry-After': '180'})
        raise httpx.HTTPStatusError('throttle', request=request, response=response)

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', rejected)
    first = LiveSpotEvidenceOwner(gate)
    second = LiveSpotEvidenceOwner(PostgresSpotProbeGate(gate.engine))
    worker = asyncio.create_task(first.probe_once(None))
    try:
        await asyncio.wait_for(begun.wait(), 3)
        assert not await second.probe_once(None)
    finally:
        release.set()
        assert not await worker
    restarted = LiveSpotEvidenceOwner(PostgresSpotProbeGate(gate.engine))
    assert not await restarted.probe_once(None)
    assert seen == [first]
    with gate.engine.begin() as conn:
        remaining = conn.execute(text('SELECT extract(epoch FROM not_before - clock_timestamp()) '
                                      'FROM native_spot_probe_gate WHERE claim IS NULL')).scalar_one()
        assert 175 < remaining <= 180
        conn.execute(text("UPDATE native_spot_probe_gate SET not_before = clock_timestamp() - interval '1s'"))
    assert not await restarted.probe_once(None)
    assert seen == [first, restarted]


@pytest.mark.asyncio
@pytest.mark.parametrize('uncertainty', ['crash', 'locked', 'timeout', 'missing_retry_after'])
async def test_uncertainty_keeps_another_worker_from_network(gate, monkeypatch, uncertainty):
    seen = []

    async def response(self, client):
        seen.append(self)
        if uncertainty == 'timeout':
            raise TimeoutError
        request = httpx.Request('GET', 'https://data-api.binance.vision/api/v3/trades')
        raise httpx.HTTPStatusError('throttle', request=request, response=httpx.Response(418, request=request))

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', response)
    first = LiveSpotEvidenceOwner(gate)
    second = LiveSpotEvidenceOwner(PostgresSpotProbeGate(gate.engine))
    if uncertainty == 'locked':
        with gate.engine.begin() as conn:
            conn.execute(text('SELECT id FROM native_spot_probe_gate WHERE id=1 FOR UPDATE'))
            assert not await second.probe_once(None)
        assert not seen
    elif uncertainty == 'crash':
        assert gate.claim() is not None  # transaction commits before outbound I/O; no final status was recorded
        assert not await second.probe_once(None)
        assert not seen
    else:
        assert not await first.probe_once(None)
        assert not await second.probe_once(None)
        assert seen == [first]


@pytest.mark.asyncio
async def test_missing_gate_never_attempts_network(engine, monkeypatch):
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE IF EXISTS native_spot_probe_gate'))

    async def unreachable(self, client):
        pytest.fail('no committed claim means no provider request')

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', unreachable)
    assert not await LiveSpotEvidenceOwner(PostgresSpotProbeGate(engine)).probe_once(None)


def test_preflight_expiry_fences_stale_worker_and_finalizer(gate):
    from sqlalchemy.orm import Session

    old = gate.claim()
    assert old and gate.claim() is None
    with gate.engine.begin() as conn:
        conn.execute(text("UPDATE native_spot_probe_gate SET claim_expires_at=clock_timestamp()-interval '1 second'"))
    assert not gate.begin_observation(old)
    assert not gate.finish(old, 60)
    new = PostgresSpotProbeGate(gate.engine).claim()
    assert new and new != old and gate.begin_observation(new)
    with Session(gate.engine) as session, session.begin():
        assert not gate.fences_writer(session, old)
        assert gate.fences_writer(session, new)
    assert not gate.finish(old, 60)
    assert gate.finish(new, 60)
    assert gate.claim() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('response', ['timeout', 'indefinite_throttle', 'failed_finalize'])
async def test_in_flight_or_ambiguous_hold_blocks_takeover_within_bounded_window(gate, monkeypatch, response):
    # Declared departure 2026-12-15: the ambiguous-outcome hold was never-expiring, so any
    # stranded claim froze the probe until a manual row deletion. The hold is now bounded
    # (one hour): takeover stays blocked for the full window, and recovery is in-band.
    async def observe(owner, client):
        with gate.engine.connect() as conn:
            row = conn.execute(text(
                'SELECT claim_expires_at IS NOT NULL AND claim_expires_at > clock_timestamp() + interval \'59 minutes\''
                ' FROM native_spot_probe_gate')).scalar_one()
            assert row
        assert PostgresSpotProbeGate(gate.engine).claim() is None
        if response == 'timeout':
            raise TimeoutError
        if response == 'indefinite_throttle':
            req = httpx.Request('GET', 'https://example.invalid')
            raise httpx.HTTPStatusError('throttled', request=req, response=httpx.Response(429, request=req))
        return True

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', observe)
    if response == 'failed_finalize':
        monkeypatch.setattr(gate, 'finish', lambda *args: False)
    assert not await LiveSpotEvidenceOwner(gate).probe_once(None)
    assert PostgresSpotProbeGate(gate.engine).claim() is None


@pytest.mark.asyncio
async def test_bounded_observation_hold_recovers_after_window(gate, monkeypatch):
    async def timeout(owner, client):
        raise TimeoutError

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', timeout)
    assert not await LiveSpotEvidenceOwner(gate).probe_once(None)
    other = PostgresSpotProbeGate(gate.engine)
    assert other.claim() is None  # blocked inside the window
    with gate.engine.begin() as conn:
        conn.execute(text("UPDATE native_spot_probe_gate SET claim_expires_at = clock_timestamp() - interval '1s'"))
    assert other.claim() is not None  # recovered in-band after the window, row intact


@pytest.mark.asyncio
async def test_unconfirmed_observation_handoff_never_contacts_provider(gate, monkeypatch):
    async def forbidden(*args):
        pytest.fail('outbound I/O cannot precede committed handoff')

    monkeypatch.setattr(LiveSpotEvidenceOwner, '_observe', forbidden)
    monkeypatch.setattr(gate, 'begin_observation', lambda token: False)
    owner = LiveSpotEvidenceOwner(gate)
    assert not await owner.probe_once(None)
    assert owner.diagnostics()['native_spot_probe_attempts'] == 0


@pytest.mark.parametrize('shape,expected', [
    ('DELETE FROM native_spot_probe_gate WHERE id=1', 'row_missing'),
    ("UPDATE native_spot_probe_gate SET not_before=clock_timestamp()+interval '1 day' WHERE id=1", 'provider_cooldown'),
    ("UPDATE native_spot_probe_gate SET claim='fixture-secret' WHERE id=1", 'unbounded_claim'),
    ("UPDATE native_spot_probe_gate SET claim='fixture-secret', claim_expires_at=clock_timestamp()+interval '1 day' WHERE id=1", 'bounded_claim'),
])
def test_committed_nonmatch_snapshot_is_read_only_and_never_promotes_attempt(gate, caplog, monkeypatch, shape, expected):
    import logging
    from capitalguard.infrastructure.db.native_spot_probe_gate import log

    def contents():
        with gate.engine.connect() as c:
            return c.execute(text('SELECT * FROM native_spot_probe_gate')).all()

    with gate.engine.begin() as c:
        c.execute(text(shape))
    before = contents()
    calls = []
    read = gate._read_nonmatch_snapshot

    def recorded():
        calls.append(True)
        return read()

    monkeypatch.setattr(gate, "_read_nonmatch_snapshot", recorded)
    with caplog.at_level(logging.INFO, logger=log.name):
        assert gate.claim() is None
        assert gate.claim() is None
    assert contents() == before and len(calls) == 1
    assert [r.message for r in caplog.records if r.name == log.name] == [
        'native_spot gate operation=claim outcome=committed_no_match',
        f'native_spot gate operation=post_nonmatch_snapshot outcome={expected}',
    ]
