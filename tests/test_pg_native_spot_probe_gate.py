import asyncio

import httpx
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from tests.venue_symbol_fixture import fixture_venue_catalog
from sqlalchemy import text

from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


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
    import re
    from types import SimpleNamespace
    from capitalguard.infrastructure.db import native_spot_probe_gate as gate_module

    log = gate_module.log
    clock = [100.0]
    monkeypatch.setattr(gate_module, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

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
        clock[0] = 399.999
        assert gate.claim() is None
        assert len(calls) == 1
        clock[0] = 400.0
        assert gate.claim() is None
        assert gate.claim() is None
    assert contents() == before and len(calls) == 2
    rows = [r.message for r in caplog.records if r.name == log.name]
    assert rows[:2] == [
        'native_spot gate operation=claim outcome=committed_no_match',
        f'native_spot gate operation=post_nonmatch_snapshot outcome={expected}',
    ]
    assert len(rows) == 4  # one transition each, two bounded samples of the repeated decision
    assert all(re.fullmatch(fr'native_spot gate operation=claim_check outcome=committed_no_match snapshot={expected} '
                            r'checked_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00', row)
               for row in rows[2:])
    assert 'fixture-secret' not in caplog.text


@pytest.mark.asyncio
async def test_committed_private_web_breakout_reaches_existing_sequence_writer_without_ephemeral_handoff(
    gate, factory, monkeypatch,
):
    import json
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from unittest.mock import AsyncMock, Mock

    from capitalguard.application.services import creation_service, native_stage_b_spot_live as live
    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.application.services.audit_service import AuditService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.application.services.web_command_service import WebCommandService
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, Recommendation, UserTrade
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from tests.test_pg_stage_b_native_evaluator import _events

    analyst_tg = 771925
    repo = RecommendationRepository()
    creator = CreationService(repo, None, fixture_venue_catalog(), None)
    creator.native_stage_b_acceptance_enabled = True
    creator.native_spot_sequence_only = True
    creator.native_spot_paper_analyst = analyst_tg
    creator.outbox_service = Mock()
    creator.alert_service = Mock()
    # Simulate losing all in-process activation tasks after the committed save.
    dropped = AsyncMock(return_value=False)
    monkeypatch.setattr(creator, 'background_publish_and_index', dropped)
    monkeypatch.setattr(creation_service, 'session_scope', factory.begin)
    dispatcher = NativeSpotSequenceDispatch(
        LifecycleService(repo, None), factory, factory.begin,
        paper_analyst=analyst_tg, writer_fence=gate.fences_writer,
    )
    epoch = 1797182130123000
    prices = {10: '103', 11: '100', 12: '103', 13: '97', 14: '103'}
    stream_ids = iter(prices)

    class Socket:
        async def recv(self):
            sequence = next(stream_ids, None)
            if sequence is None:
                raise TimeoutError
            return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': sequence,
                               'T': epoch + sequence, 'p': prices[sequence]})

    @asynccontextmanager
    async def connect(url, **kwargs):
        assert url == live.WS
        socket = Socket()
        socket.closed = False
        try:
            yield socket
        finally:
            socket.closed = True

    def response(req):
        assert req.url.params['symbol'] == 'BTCUSDT'
        assert req.headers['X-MBX-TIME-UNIT'] == 'MICROSECOND'
        return httpx.Response(200, json=[{'id': n, 'time': epoch + n, 'price': prices[n]} for n in prices])

    monkeypatch.setattr(live.websockets, 'connect', connect)
    opts = {'asset': 'BTCUSDT', 'market': 'Spot', 'side': 'LONG', 'order_type': 'BREAKOUT',
            'entry': Decimal('100'), 'stop_loss': Decimal('90'), 'targets': [{'price': Decimal('120'), 'close_percent': 100}]}
    with factory.begin() as session:
        analyst = UserRepository(session).find_or_create(telegram_id=analyst_tg, first_name='Synthetic analyst')
        analyst.user_type = UserType.ANALYST
        analyst.is_active = True
    with factory.begin() as session:
        from capitalguard.config import settings as _settings
        monkeypatch.setattr(_settings, "API_KEY", "test-preview-binding-key")
        from tests.test_webapp_preview_binding_20261217 import issue_bound_token
        result = await WebCommandService().confirm_analyst_recommendation(
            session, actor_telegram_id=analyst_tg, idempotency_key='paper-atomic-confirm-regression',
            creation_service=creator, recommendation=opts,
            preview_token=issue_bound_token(analyst_tg, opts),
        )
        assert result['publication'] == {'state': 'SAVED', 'queued_delivery_count': 0}
        record = session.query(Recommendation).filter_by(public_ref=result['public_ref']).one()
        rid, revision = record.id, record.native_acceptance_revision
        assert dispatcher.snapshot() == ()  # uncommitted case cannot use a venue observation
    if creator.__dict__.get('_activation_tasks'):
        await asyncio.gather(*creator._activation_tasks)

    audit = AuditService(repo, UserRepository)

    def proof():
        with factory() as session:
            _, flags = audit.get_recommendation_events_with_basis_for_user(
                rid, str(analyst_tg), session=session, paper_proof=True,
            )
            return flags['paper_proof']

    assert proof() == {'stage': 'NO_FENCE'}
    observed_stages = []
    apply = dispatcher.apply

    async def read_after_write(*args, **kwargs):
        await apply(*args, **kwargs)
        observed_stages.append(proof())

    monkeypatch.setattr(dispatcher, 'apply', read_after_write)
    owner = LiveSpotEvidenceOwner(gate, dispatcher)
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        assert await owner.probe_once(client)
    status, _, effects = _events(factory, rid)
    assert status.value == 'ACTIVE', proof()
    assert [stage['stage'] for stage in observed_stages] == ['FENCE_ONLY', 'CUT_BOUND', 'ACTIVATION_PROVED']
    assert observed_stages[0] == {'stage': 'FENCE_ONLY', 'fence': 11}
    assert observed_stages[1] == {'stage': 'CUT_BOUND', 'fence': 11, 'first': 12, 'bound': 14}
    assert proof()['activation_sequence'] == 14
    assert [(ev['revision'], ev['sequence']) for ev in effects] == [(revision, 14)]
    # Diagnostics never blocks on the DB aggregation: the verdict is
    # background-refreshed, so poll for it to land.
    import time as _time
    _deadline = _time.monotonic() + 10
    while owner.diagnostics()['native_spot_acceptance_order_verified'] is not True:
        assert _time.monotonic() < _deadline
        _time.sleep(0.05)
    with factory() as session:
        record = session.get(Recommendation, rid)
        assert record.native_entry_progress['sequence_fence']['point']['sequence'] == 11
        assert record.native_entry_progress['cut']['first_eligible']['sequence'] == 12
        assert not repo.list_all_active_triggers_data(session)
        assert all(session.query(model).count() == 0 for model in (PublicationDelivery, PublishedMessage, UserTrade))
    assert creator.outbox_service.mock_calls == creator.alert_service.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('uncertainty, malformed', [
    (None, True), ('open_transport', True), ('pending_writer', True), ('sql_unconfirmed', True),
    ('open_transport', False), ('pending_writer', False), ('sql_unconfirmed', False),
])
async def test_verified_unconfirmed_probe_releases_only_settled_gate_and_next_cycle_writes_fence(
    gate, factory, monkeypatch, uncertainty, malformed,
):
    import json
    from contextlib import asynccontextmanager

    from capitalguard.application.services import native_stage_b_spot_live as live
    from capitalguard.application.services.audit_service import AuditService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.application.services.native_stage_b_spot_trace import Write, note
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from tests.test_pg_stage_b_native_evaluator import _accept, _events

    prior_id = await asyncio.to_thread(_accept, factory, paper=True)
    if uncertainty == 'sql_unconfirmed':
        # The internal uncertainty must survive multi-candidate receipt redaction.
        await asyncio.to_thread(_accept, factory, paper=True)
    repo = RecommendationRepository()
    dispatch = NativeSpotSequenceDispatch(LifecycleService(repo, None), factory, factory.begin,
                                          paper_analyst=3696045, writer_fence=gate.fences_writer)
    owner = LiveSpotEvidenceOwner(gate, dispatch)
    epoch = 1797182130123000
    samples = {10: '97', 11: '99'}
    open_sockets = []
    pending = None

    class Socket:
        closed = False

        def __init__(self):
            self.packets = iter(samples)

        async def recv(self):
            nonlocal pending
            seq = next(self.packets, None)
            if seq is None:
                if len(open_sockets) == 1:
                    if uncertainty == 'pending_writer':
                        pending = asyncio.get_running_loop().create_future()
                        dispatch._writer = pending
                    elif uncertainty == 'sql_unconfirmed':
                        note(Write.SQL_UNCONFIRMED)
                    if malformed:
                        return 'malformed-after-corroboration'
                # End the extension normally, so _observe returns its verified page.
                raise TimeoutError
            return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': seq, 'T': epoch + seq, 'p': samples[seq]})

    @asynccontextmanager
    async def connect(*args, **kwargs):
        socket = Socket()
        open_sockets.append(socket)
        try:
            yield socket
        finally:
            socket.closed = uncertainty != 'open_transport'

    def response(request):
        return httpx.Response(200, json=[{'id': n, 'time': epoch + n, 'price': p} for n, p in samples.items()])

    def gate_state():
        with gate.engine.begin() as c:
            return c.execute(text('''SELECT claim IS NULL AS released,
                extract(epoch FROM not_before - clock_timestamp()) AS cooldown,
                extract(epoch FROM claim_expires_at - clock_timestamp()) AS hold
                FROM native_spot_probe_gate WHERE id=1''')).one()

    def proof(item_id):
        with factory() as session:
            audit = AuditService(repo, UserRepository)
            _, flags = audit.get_recommendation_events_with_basis_for_user(item_id, '3696045', session=session,
                                                                          paper_proof=True)
            return flags['paper_proof']

    monkeypatch.setattr(live.websockets, 'connect', connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        assert not await owner.probe_once(client)
        assert owner.diagnostics()['native_spot_probe_matches'] == 0
        assert proof(prior_id) == {'stage': 'FENCE_ONLY', 'fence': 11}
        if pending is not None:
            pending.set_result(None)  # release the controlled executor stand-in after observing the decision
        state = gate_state()
        if uncertainty:
            assert not state.released and state.hold > 3500
            assert not await owner.probe_once(client)
            assert len(open_sockets) == 1
            return
        assert state.released and 0 < state.cooldown <= 60, state
        new_id = await asyncio.to_thread(_accept, factory, paper=True)
        assert proof(new_id) == {'stage': 'NO_FENCE'}
        assert not await owner.probe_once(client)  # do not shorten or bypass the ordinary cooldown
        with gate.engine.begin() as c:
            c.execute(text("UPDATE native_spot_probe_gate SET not_before=clock_timestamp() - interval '1s'"))
        samples = {20: '103', 21: '100', 22: '103', 23: '97', 24: '103'}
        stages = []
        apply = dispatch.apply

        async def capture(*args, **kwargs):
            await apply(*args, **kwargs)
            stages.append(proof(new_id))

        monkeypatch.setattr(dispatch, 'apply', capture)
        assert await owner.probe_once(client)
    assert len(open_sockets) == 2
    assert stages[0] == {'stage': 'FENCE_ONLY', 'fence': 21}
    assert stages[1] == {'stage': 'CUT_BOUND', 'fence': 21, 'first': 22, 'bound': 24}
    assert stages[2]['stage'] == 'ACTIVATION_PROVED' and stages[2]['activation_sequence'] == 24
    assert [event['sequence'] for event in _events(factory, new_id)[2]] == [24]
    # Diagnostics never blocks on the DB aggregation: the verdict is
    # background-refreshed, so poll for it to land.
    import time as _time
    _deadline = _time.monotonic() + 10
    while owner.diagnostics()['native_spot_acceptance_order_verified'] is not True:
        assert _time.monotonic() < _deadline
        _time.sleep(0.05)


@pytest.mark.asyncio
async def test_extension_reserves_time_to_persist_verified_suffix_before_observation_deadline(gate, factory, monkeypatch):
    import json
    from contextlib import asynccontextmanager

    from capitalguard.application.services import native_stage_b_spot_live as live
    from capitalguard.application.services.audit_service import AuditService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from tests.test_pg_stage_b_native_evaluator import _accept, _events

    rid = await asyncio.to_thread(_accept, factory, paper=True)
    repo = RecommendationRepository()
    dispatch = NativeSpotSequenceDispatch(LifecycleService(repo, None), factory, factory.begin,
                                          paper_analyst=3696045, writer_fence=gate.fences_writer)
    owner = LiveSpotEvidenceOwner(gate, dispatch)
    # Scale the duration of the real observation deadline only. The real gate,
    # transport parser, dispatcher and PostgreSQL transactions are still used.
    if hasattr(live, '_OBSERVATION_SECONDS'):
        monkeypatch.setattr(live, '_OBSERVATION_SECONDS', 1.0)
        monkeypatch.setattr(live, '_EXTENSION_WRITE_RESERVE_SECONDS', 0.5)
    else:
        wait_for = asyncio.wait_for

        async def scaled_wait_for(awaitable, timeout):
            return await wait_for(awaitable, 1.0 if timeout == 12 else timeout)

        monkeypatch.setattr(live.asyncio, 'wait_for', scaled_wait_for)

    epoch = 1797182130123000
    prices = {10: '105', 11: '100', 12: '103', 13: '97', 14: '103'}
    consumed = []
    stages = []
    blocked = asyncio.Event()

    class Socket:
        closed = False

        async def recv(self):
            if len(consumed) == len(prices):
                await blocked.wait()  # no later packet during the collection window
            sequence = 10 + len(consumed)
            consumed.append(sequence)
            return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': sequence, 'T': epoch + sequence, 'p': prices[sequence]})

    @asynccontextmanager
    async def connect(*args, **kwargs):
        socket = Socket()
        try:
            yield socket
        finally:
            socket.closed = True

    def response(request):
        return httpx.Response(200, json=[{'id': n, 'time': epoch + n, 'price': price} for n, price in prices.items()])

    read_proof = AuditService(repo, UserRepository)

    def proof():
        with factory() as session:
            _, flags = read_proof.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session,
                                                                               paper_proof=True)
            return flags['paper_proof']

    apply = dispatch.apply

    async def record_stages(*args, **kwargs):
        await apply(*args, **kwargs)
        stages.append(proof())

    monkeypatch.setattr(dispatch, 'apply', record_stages)
    monkeypatch.setattr(live.websockets, 'connect', connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        matched = await owner.probe_once(client)
    assert consumed == [10, 11, 12, 13, 14]
    assert stages == [
        {'stage': 'FENCE_ONLY', 'fence': 11},
        {'stage': 'CUT_BOUND', 'fence': 11, 'first': 12, 'bound': 14},
        {'stage': 'ACTIVATION_PROVED', 'fence': 11, 'first': 12, 'bound': 14, 'through': 14,
         'activation_sequence': 14, 'venue_ms': (epoch + 14) // 1000,
         'contract_price': '100.00000000', 'observed_price': '103'},
    ]
    assert matched
    assert [event['sequence'] for event in _events(factory, rid)[2]] == [14]


@pytest.mark.asyncio
async def test_evicted_old_fences_do_not_spend_suffix_writer_deadline(gate, factory, monkeypatch):
    import json
    import time
    from contextlib import asynccontextmanager

    from capitalguard.application.services import native_stage_b_spot_live as live
    from capitalguard.application.services.audit_service import AuditService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
    from tests.test_pg_native_spot_sequence import _point
    from tests.test_pg_stage_b_native_evaluator import _accept, _events

    old_ids = [await asyncio.to_thread(_accept, factory, paper=True) for _ in range(3)]
    repo = RecommendationRepository()
    dispatch = NativeSpotSequenceDispatch(LifecycleService(repo, None), factory, factory.begin,
                                          paper_analyst=3696045, writer_fence=gate.fences_writer)
    old_claim = await asyncio.to_thread(gate.claim)
    assert await asyncio.to_thread(gate.begin_observation, old_claim)
    await dispatch.apply(dispatch.snapshot(), (_point(9, '99'), _point(10, '100')), claim=old_claim)
    assert await asyncio.to_thread(gate.finish, old_claim, 60)
    with gate.engine.begin() as c:
        c.execute(text("UPDATE native_spot_probe_gate SET not_before=clock_timestamp() - interval '1s'"))
    rid = await asyncio.to_thread(_accept, factory, paper=True)
    monkeypatch.setattr(live, '_OBSERVATION_SECONDS', 1.0)
    monkeypatch.setattr(live, '_EXTENSION_WRITE_RESERVE_SECONDS', 0.4)

    epoch = 1797182130123000
    prices = {100: '105', 101: '100', 102: '103', 103: '97', 104: '103'}
    entered = []
    write_one = dispatch._apply_sync

    def slow_obsolete_candidate(item_id, revision, points, claim=None, trace=None):
        entered.append(item_id)
        if item_id in old_ids and points[-1].sequence == 104:
            time.sleep(0.4)  # controlled per-candidate commit path delay, outside verified reads
        return write_one(item_id, revision, points, claim, trace)

    class Socket:
        closed = False

        def __init__(self):
            self.seq = iter(prices)

        async def recv(self):
            sequence = next(self.seq, None)
            if sequence is None:
                raise TimeoutError
            return json.dumps({'e': 'trade', 's': 'BTCUSDT', 't': sequence, 'T': epoch + sequence, 'p': prices[sequence]})

    @asynccontextmanager
    async def connect(*args, **kwargs):
        socket = Socket()
        try:
            yield socket
        finally:
            socket.closed = True

    def response(request):
        return httpx.Response(200, json=[{'id': n, 'time': epoch + n, 'price': price} for n, price in prices.items()])

    audit = AuditService(repo, UserRepository)

    def proof(item_id):
        with factory() as session:
            _, flags = audit.get_recommendation_events_with_basis_for_user(item_id, '3696045', session=session,
                                                                          paper_proof=True)
            return flags['paper_proof']

    monkeypatch.setattr(dispatch, '_apply_sync', slow_obsolete_candidate)
    monkeypatch.setattr(live.websockets, 'connect', connect)
    owner = LiveSpotEvidenceOwner(gate, dispatch)
    assert proof(rid) == {'stage': 'NO_FENCE'}
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        matched = await owner.probe_once(client)
    await dispatch.drain()
    assert proof(rid)['stage'] == 'ACTIVATION_PROVED', proof(rid)
    assert proof(rid)['fence'] == 101 and proof(rid)['first'] == 102
    assert [effect['sequence'] for effect in _events(factory, rid)[2]] == [104]
    assert matched and entered == [rid, rid, rid]
    assert all(proof(item_id) == {'stage': 'FENCE_ONLY', 'fence': 10} for item_id in old_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize('late_sql_uncertainty', [False, True])
async def test_timed_out_verified_writer_settles_same_claim_then_records_ordered_partial_once(
        gate, factory, monkeypatch, late_sql_uncertainty):
    """No new provider I/O while a shielded transaction's completion is unknown."""
    from threading import Event
    from types import SimpleNamespace

    from capitalguard.application.services import native_stage_b_spot_live as live
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
    from capitalguard.application.services.native_stage_b_spot_trace import _ACTIVE, Receipt, Write, note
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from tests.test_pg_native_spot_sequence import _point
    from tests.test_pg_stage_b_native_evaluator import _accept

    rid = await asyncio.to_thread(_accept, factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory, factory.begin,
                                          paper_analyst=3696045, writer_fence=gate.fences_writer)
    owner = LiveSpotEvidenceOwner(gate, dispatch)
    process_peer = PostgresSpotProbeGate(gate.engine)
    release = Event()
    pass_one = Event()
    real_apply_sync = dispatch._apply_sync
    count = 0
    socket = SimpleNamespace(closed=True)
    early = tuple(_point(n, p) for n, p in ((10, '95'), (11, '96')))
    later = early + tuple(_point(n, p) for n, p in ((12, '99'), (13, '101'), (14, '120'), (15, '119')))

    def delayed(*args):
        real_apply_sync(*args)
        if not pass_one.is_set():
            pass_one.set()
            assert release.wait(5)
            if late_sql_uncertainty:
                args[-1].note(Write.SQL_UNCONFIRMED)

    async def observe(client, snapshot):
        nonlocal count
        count += 1
        note(Receipt.VERIFIED)
        _ACTIVE.get().mark_verified_socket(socket)
        if count == 1:
            await owner._apply_verified(snapshot, early)
        else:
            # Successive in-band transactions on the same proven series commit
            # the cut, crossing, and target. Reapplying does not duplicate any event.
            for _ in range(4):
                await owner._apply_verified(snapshot, later)
        return True

    monkeypatch.setattr(dispatch, '_apply_sync', delayed)
    monkeypatch.setattr(owner, '_observe', observe)
    monkeypatch.setattr(live, '_OBSERVATION_SECONDS', 0.5)
    try:
        assert not await owner.probe_once(None)
        assert pass_one.is_set()
        assert owner.diagnostics()['native_spot_probe_attempts'] == 1
        assert owner.diagnostics()['native_spot_probe_matches'] == 0
        assert not await owner.probe_once(None)
        assert process_peer.claim() is None and count == 1
    finally:
        release.set()
        await dispatch.drain()
    assert not await owner.probe_once(None)  # settle, don't observe in this tick
    assert count == 1 and process_peer.claim() is None  # cooldown or ambiguous hold still applies
    if late_sql_uncertainty:
        with gate.engine.begin() as c:
            assert c.execute(text('SELECT claim IS NOT NULL AND claim_expires_at > clock_timestamp() FROM native_spot_probe_gate WHERE id=1')).scalar_one()
        return
    with gate.engine.begin() as c:
        assert c.execute(text('SELECT claim IS NULL AND not_before > clock_timestamp() FROM native_spot_probe_gate WHERE id=1')).scalar_one()
        # Only advance the disposable fixture's cooldown; production uses real time.
        c.execute(text("UPDATE native_spot_probe_gate SET not_before = clock_timestamp() - interval '1s'"))
    monkeypatch.setattr(live, '_OBSERVATION_SECONDS', 12)
    assert await owner.probe_once(None)
    with factory() as session:
        rec = session.get(Recommendation, rid)
        events = sorted(rec.events, key=lambda e: e.id)
        assert [e.event_type for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL']
        assert [e.event_data['sequence'] for e in events[1:]] == [13, 14, 14]
        assert events[-1].event_data['original_close_percent'] == '50'
        assert rec.open_size_percent == 50


def test_writer_lease_never_shortens_legacy_hold_or_bypasses_its_cooldown(gate):
    from sqlalchemy.orm import Session

    legacy = gate.claim()
    assert legacy and gate.begin_observation(legacy)
    assert gate.claim_writer() is None and not gate.release_writer(legacy) and not gate.renew_writer(legacy)
    with gate.engine.connect() as conn:
        ttl = conn.execute(text('SELECT extract(epoch FROM claim_expires_at-clock_timestamp()) FROM native_spot_probe_gate')).scalar_one()
        assert 3590 <= ttl <= 3600
    assert gate.finish(legacy, 120) and gate.claim_writer() is None
    with gate.engine.begin() as conn:
        conn.execute(text("UPDATE native_spot_probe_gate SET not_before=clock_timestamp()-interval '1 second'"))
    writer = gate.claim_writer()
    assert writer and gate.renew_writer(writer)
    with Session(gate.engine) as session, session.begin():
        assert gate.fences_writer(session, writer) and not gate.fences_writer(session, legacy)
    with gate.engine.connect() as conn:
        ttl = conn.execute(text('SELECT extract(epoch FROM claim_expires_at-clock_timestamp()) FROM native_spot_probe_gate')).scalar_one()
        assert 15 <= ttl <= 20
    assert gate.release_writer(writer)
    assert gate.claim_writer()  # a confirmed, drained writer leaves no provider cooldown


def test_container_sigterm_drains_writer_without_stealing_a_live_claim(gate, tmp_path):
    """Exercise the shipped command's process tree and the real API release hook."""
    import configparser
    import os
    from pathlib import Path
    import re
    import shlex
    import signal
    import subprocess
    import sys
    import time

    config = configparser.ConfigParser(interpolation=None)
    assert config.read('config/supervisord.conf')
    # Replace only the server executable. The shipped shell/signal routing,
    # app shutdown hook and PostgreSQL lease underneath it all stay real.
    child = tmp_path / 'api-fixture'
    child.write_text(f'#!{sys.executable}\n' + '''
import asyncio
import os
import signal
from pathlib import Path
from sqlalchemy import create_engine
from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate
from capitalguard.interfaces.api.main import app, on_shutdown

async def main():
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    gate = PostgresSpotProbeGate(create_engine(os.environ['CG_TEST_PG_URL']))
    owner = LiveSpotEvidenceOwner(gate)
    owner._writer_claim = gate.claim_writer()
    assert owner._writer_claim
    owner._writer_safe_to_finish = True
    app.state.services = {'native_spot_evidence_owner': owner}
    app.state.background_tasks = []
    app.state.ptb_app = None
    Path(os.environ['CG_TEST_READY_FILE']).touch()
    await stop.wait()
    await on_shutdown()
    assert app.state.runtime_status == 'stopped'

asyncio.run(main())
''')
    child.chmod(0o755)
    ready = tmp_path / 'ready'
    env = {**os.environ, 'CG_TEST_READY_FILE': str(ready),
           'PYTHONPATH': os.pathsep.join([str(Path('src').resolve()), os.environ.get('PYTHONPATH', '')])}
    invocation = shlex.split(config.get('program:api', 'command'))
    invocation[-1], count = re.subn(r'(?<![\w-])uvicorn(?=\s)', shlex.quote(str(child)), invocation[-1], count=1)
    assert count == 1
    with (tmp_path / 'child.log').open('w+') as log_file:
        proc = subprocess.Popen(invocation, start_new_session=True, env=env, stdout=log_file, stderr=log_file)
        try:
            startup_deadline = time.monotonic() + 8
            while not ready.exists() and proc.poll() is None and time.monotonic() < startup_deadline:
                time.sleep(0.02)
            log_file.flush()
            assert ready.exists(), (tmp_path / 'child.log').read_text()
            assert gate.claim_writer() is None  # cannot take over the still-live writer
            # Supervisor's default sends SIGTERM to the managed PID, not its children.
            proc.send_signal(signal.SIGTERM)
            assert proc.wait(timeout=8) == 0, (tmp_path / 'child.log').read_text()
            assert gate.claim_writer()  # actual API drain, no 20s lease wait or cooldown
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
