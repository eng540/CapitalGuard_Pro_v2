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
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE IF EXISTS native_spot_probe_gate'))
        with Operations.context(MigrationContext.configure(conn)):
            upgrade()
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
