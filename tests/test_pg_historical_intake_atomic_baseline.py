"""Characterize current intake commit/rollback boundaries on disposable PostgreSQL."""
from datetime import datetime, timezone
from dataclasses import replace

import pytest
from sqlalchemy import func, select, text

from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    ChannelCatalog, HistoricalForwardReceipt, HistoricalImportBatch, HistoricalMessageRevision, User,
)
from tests.test_pg_locking import engine, pytestmark  # noqa: F401
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def factory(engine):
    # Existing guard validated the test cluster before this fixture executes.
    with engine.begin() as session:
        session.execute(text('TRUNCATE users, scoped_identity_counters, temporal_forward_decisions, web_command_audit CASCADE'))
    return sessionmaker(bind=engine, expire_on_commit=False)


def _rows(session, model):
    return session.scalar(select(func.count()).select_from(model))


def _actor(session):
    row = User(telegram_user_id=3100601, user_type=UserType.ANALYST, is_active=True)
    session.add(row)
    session.flush()
    return row


def test_telegram_receiver_retry_reuses_receipt_and_revision_across_commits(factory):
    service = HistoricalForwardingService()
    with factory.begin() as session:
        user = _actor(session)
        channel = ChannelCatalog(telegram_channel_id=-10031001, title='Fixture', public_ref='D-FIXTURE', channel_code='CH-D-TEST')
        session.add(channel)
        session.flush()
        batch = service.start_batch(session, channel_catalog_id=channel.id, requested_by_user_id=user.id,
                                    expected_source_chat_id=channel.telegram_channel_id, mode='BATCH')
        msg = ForwardedMessageInput(receiver_chat_id=user.telegram_user_id, receiver_message_id=19,
                                    forwarding_user_id=user.id, source_chat_id=channel.telegram_channel_id,
                                    source_message_id=20, source_origin_type='CHANNEL',
                                    source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                    raw_text='synthetic', metadata={})
        batch_id = batch.id
        receipt_id = service.stage_message(session, batch_id=batch_id, message=msg).id
    with factory.begin() as session:
        assert service.stage_message(session, batch_id=batch_id, message=msg).id == receipt_id
        assert service.stage_message(session, batch_id=batch_id, message=replace(msg, receiver_message_id=21)).id == receipt_id
        assert _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 1


def test_web_unhandled_abort_rolls_back_batch_receipt_and_revision(factory, monkeypatch):
    with factory.begin() as session:
        actor = _actor(session).id
    service = HistoricalWebIntakeService()
    original = service.message_foundation.record_receipt

    def fail_after_revision(session, *, receipt):
        original(session, receipt=receipt)
        assert _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 1
        raise RuntimeError('synthetic failure after revision')

    monkeypatch.setattr(service.message_foundation, 'record_receipt', fail_after_revision)
    with pytest.raises(RuntimeError, match='synthetic failure'):
        with factory.begin() as session:
            service.create_batch(session, requested_by_user_id=actor, source_kind='MANUAL_ADMIN_IMPORT',
                                 input_mode='PASTE', items=[{'raw_text': 'synthetic'}])
    with factory() as session:
        assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 0


def test_web_identical_retry_currently_creates_distinct_unverified_batches(factory):
    with factory.begin() as session:
        actor = _actor(session).id
    service = HistoricalWebIntakeService()
    kwargs = dict(requested_by_user_id=actor, source_kind='MANUAL_ADMIN_IMPORT', input_mode='PASTE',
                  items=[{'raw_text': 'synthetic'}])
    with factory.begin() as session:
        first = service.create_batch(session, **kwargs)['batch']
    with factory.begin() as session:
        second = service.create_batch(session, **kwargs)['batch']
    with factory() as session:
        assert first['ref'] != second['ref'] and first['id'] != second['id']
        assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == 2
        assert first['items'][0]['source_verification'] == second['items'][0]['source_verification'] == 'UNVERIFIED'


def test_concurrent_telegram_duplicate_returns_one_receipt_and_preserves_both_uows(factory, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service = HistoricalForwardingService()
    with factory.begin() as session:
        user = _actor(session)
        channel = ChannelCatalog(telegram_channel_id=-10031002, title='Fixture', public_ref='D-RACE', channel_code='CH-D-RACE')
        session.add(channel)
        session.flush()
        batch_id = service.start_batch(session, channel_catalog_id=channel.id, requested_by_user_id=user.id,
                                       expected_source_chat_id=channel.telegram_channel_id, mode='BATCH').id
        msg = ForwardedMessageInput(receiver_chat_id=user.telegram_user_id, receiver_message_id=22,
                                    forwarding_user_id=user.id, source_chat_id=channel.telegram_channel_id,
                                    source_message_id=23, source_origin_type='CHANNEL',
                                    source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                    raw_text='synthetic', metadata={})
    barrier = Barrier(2)
    original = service._duplicate_resolution

    def join_before_insert(*args, **kwargs):
        result = original(*args, **kwargs)
        barrier.wait(5)
        return result

    monkeypatch.setattr(service, '_duplicate_resolution', join_before_insert)

    def stage(i):
        with factory.begin() as session:
            session.add(User(telegram_user_id=3100701 + i, user_type=UserType.ANALYST))
            return service.stage_message(session, batch_id=batch_id, message=msg).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(stage, range(2)))
    assert results[0] == results[1]
    with factory() as session:
        assert _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 1
        assert _rows(session, User) == 3


def test_telegram_mismatched_and_other_or_opaque_owner_keys_never_return_receipt(factory):
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError

    service = HistoricalForwardingService()
    with factory.begin() as session:
        user = _actor(session)
        second = User(telegram_user_id=3100602, user_type=UserType.ANALYST, is_active=True)
        channel = ChannelCatalog(telegram_channel_id=-10031003, title='Fixture', public_ref='D-PRIV', channel_code='CH-D-PRIV')
        session.add_all([second, channel])
        session.flush()
        first_batch, second_batch = [service.start_batch(
            session, channel_catalog_id=channel.id, requested_by_user_id=owner.id,
            expected_source_chat_id=channel.telegram_channel_id, mode='BATCH',
        ).id for owner in (user, second)]
        msg = ForwardedMessageInput(receiver_chat_id=user.telegram_user_id, receiver_message_id=23,
                                    forwarding_user_id=user.id, source_chat_id=None,
                                    source_message_id=None, source_origin_type='UNKNOWN',
                                    source_message_timestamp=None, raw_text='synthetic', metadata={})
        receipt_id = service.stage_message(session, batch_id=first_batch, message=msg).id
        second_id = second.id
    for batch_id, attempt in [(first_batch, replace(msg, raw_text='changed')),
                              (first_batch, replace(msg, forwarding_user_id=second_id)),
                              (second_batch, replace(msg, forwarding_user_id=second_id))]:
        with factory.begin() as session:
            with pytest.raises(HistoricalSignalValidationError, match='identity could not be verified'):
                service.stage_message(session, batch_id=batch_id, message=attempt)
            assert _rows(session, HistoricalForwardReceipt) == 1
    with factory.begin() as session:
        session.get(HistoricalForwardReceipt, receipt_id).forwarding_user_id = None
    with factory.begin() as session:
        with pytest.raises(HistoricalSignalValidationError, match='identity could not be verified'):
            service.stage_message(session, batch_id=first_batch, message=msg)
        assert _rows(session, HistoricalForwardReceipt) == 1


def test_telegram_success_still_rolls_back_with_caller_transaction(factory):
    service = HistoricalForwardingService()
    with pytest.raises(RuntimeError, match='synthetic operation abort'):
        with factory.begin() as session:
            actor = _actor(session)
            channel = ChannelCatalog(telegram_channel_id=-10031004, title='Fixture', public_ref='D-ABORT', channel_code='CH-D-ABORT')
            session.add(channel)
            session.flush()
            batch = service.start_batch(session, channel_catalog_id=channel.id, requested_by_user_id=actor.id,
                                        expected_source_chat_id=channel.telegram_channel_id, mode='BATCH')
            msg = ForwardedMessageInput(receiver_chat_id=actor.telegram_user_id, receiver_message_id=25,
                                        forwarding_user_id=actor.id, source_chat_id=channel.telegram_channel_id,
                                        source_message_id=26, source_origin_type='CHANNEL',
                                        source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                        raw_text='synthetic', metadata={})
            service.stage_message(session, batch_id=batch.id, message=msg)
            assert _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 1
            raise RuntimeError('synthetic operation abort')
    with factory() as session:
        assert _rows(session, HistoricalForwardReceipt) == _rows(session, HistoricalMessageRevision) == 0


def test_opaque_receiver_slot_takes_precedence_over_a_valid_source_retry(factory):
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError

    service = HistoricalForwardingService()
    with factory.begin() as session:
        actor = _actor(session)
        channel = ChannelCatalog(telegram_channel_id=-10031005, title='Fixture', public_ref='D-SLOT', channel_code='CH-D-SLOT')
        session.add(channel)
        session.flush()
        batch_id = service.start_batch(session, channel_catalog_id=channel.id, requested_by_user_id=actor.id,
                                       expected_source_chat_id=channel.telegram_channel_id, mode='BATCH').id
        msg = ForwardedMessageInput(receiver_chat_id=actor.telegram_user_id, receiver_message_id=29,
                                    forwarding_user_id=actor.id, source_chat_id=channel.telegram_channel_id,
                                    source_message_id=30, source_origin_type='CHANNEL',
                                    source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                    raw_text='synthetic', metadata={})
        known = service.stage_message(session, batch_id=batch_id, message=msg)
        opaque = service.stage_message(session, batch_id=batch_id, message=replace(msg, receiver_message_id=31, source_message_id=32))
        opaque.forwarding_user_id = None
        known_id = known.id
    with factory.begin() as session:
        with pytest.raises(HistoricalSignalValidationError, match='identity could not be verified'):
            service.stage_message(session, batch_id=batch_id, message=replace(msg, receiver_message_id=31))
        assert service.stage_message(session, batch_id=batch_id, message=replace(msg, receiver_message_id=33)).id == known_id
        assert _rows(session, HistoricalForwardReceipt) == 2


def test_web_operation_races_once_and_denies_same_key_new_payload(factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeError
    from capitalguard.infrastructure.db.models import WebCommandAudit

    with factory.begin() as session:
        actor = _actor(session).id
    payload = {'source_kind': 'MANUAL_ADMIN_IMPORT', 'input_mode': 'PASTE', 'items': [{'raw_text': 'synthetic'}]}
    key = 'web-history-operation-001'
    barrier = Barrier(2)

    def import_once(idx):
        with factory.begin() as session:
            session.add(User(telegram_user_id=3100801 + idx, user_type=UserType.ANALYST))
            barrier.wait(5)
            return HistoricalWebIntakeService().create_batch_once(session, actor_id=actor, operation_key=key, payload=payload)['batch']['id']

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(import_once, range(2)))
    assert result[0] == result[1]
    with factory.begin() as session:
        assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == 1
        assert _rows(session, WebCommandAudit) == 1 and _rows(session, User) == 3
        assert session.scalar(select(WebCommandAudit)).response_json == {}
        service = HistoricalWebIntakeService()
        with pytest.raises(HistoricalWebIntakeError, match='identity could not be verified'):
            service.create_batch_once(session, actor_id=actor, operation_key=key, payload={**payload, 'is_partial': True})
        second_id = service.create_batch_once(session, actor_id=actor, operation_key=key + '-new', payload=payload)['batch']['id']
        assert second_id != result[0]


def test_web_command_and_batch_rollback_together_even_when_caller_catches(factory, monkeypatch):
    from capitalguard.infrastructure.db.models import WebCommandAudit

    service = HistoricalWebIntakeService()
    original = service.create_batch

    def fail_after_import(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('synthetic post-import abort')

    monkeypatch.setattr(service, 'create_batch', fail_after_import)
    with factory.begin() as session:
        actor = _actor(session).id
        with pytest.raises(RuntimeError, match='synthetic post-import abort'):
            service.create_batch_once(session, actor_id=actor, operation_key='web-history-rollback-001', payload={
                'source_kind': 'MANUAL_ADMIN_IMPORT', 'input_mode': 'PASTE', 'items': [{'raw_text': 'synthetic'}],
            })
    with factory() as session:
        assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == _rows(session, WebCommandAudit) == 0
        assert _rows(session, User) == 1


def test_direct_commit_redelivery_keeps_one_batch_receipt_revision_and_temporal_trace(factory):
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.infrastructure.db.models import HistoricalShadowChannel, TemporalForwardDecision

    service = FrictionlessIngestionService()
    with factory.begin() as session:
        actor = _actor(session)
        msg = ForwardedMessageInput(receiver_chat_id=actor.telegram_user_id, receiver_message_id=35,
                                    forwarding_user_id=actor.id, source_chat_id=-10031007, source_message_id=36,
                                    source_origin_type='CHANNEL', source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                    raw_text='synthetic', metadata={'source_title': 'Fixture'})
        batch, receipt, created = service.stage_owned_direct_intake(session, message=msg)
        assert created
        expected = (batch.id, receipt.id)
        batch.status = 'DRY_RUN'
    with factory.begin() as session:
        batch, receipt, created = service.stage_owned_direct_intake(session, message=msg)
        assert (batch.id, receipt.id) == expected and not created
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, TemporalForwardDecision):
            assert _rows(session, model) == 1
        assert session.scalar(select(HistoricalShadowChannel)).sample_count == 1


def test_direct_storage_failure_cannot_leave_partial_trace(factory, monkeypatch):
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.infrastructure.db.models import HistoricalShadowChannel, TemporalForwardDecision

    service = FrictionlessIngestionService()
    original = service.record_temporal_decision

    def fail_after_trace(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('synthetic trace abort')

    monkeypatch.setattr(service, 'record_temporal_decision', fail_after_trace)
    with factory.begin() as session:
        actor = _actor(session)
        msg = ForwardedMessageInput(receiver_chat_id=actor.telegram_user_id, receiver_message_id=37,
                                    forwarding_user_id=actor.id, source_chat_id=-10031008, source_message_id=38,
                                    source_origin_type='CHANNEL', source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
                                    raw_text='synthetic', metadata={'source_title': 'Fixture'})
        with pytest.raises(RuntimeError, match='synthetic trace abort'):
            service.stage_owned_direct_intake(session, message=msg)
    with factory() as session:
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, TemporalForwardDecision, HistoricalShadowChannel):
            assert _rows(session, model) == 0
        assert _rows(session, User) == 1


def test_telegram_postcommit_presentation_cannot_publish_aborted_work(factory, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from sqlalchemy.orm import scoped_session
    from capitalguard.infrastructure.db import uow

    scoped = scoped_session(factory)
    monkeypatch.setattr(uow, 'SessionScoped', scoped)
    observed = []

    @uow.uow_transaction
    async def operation(update, context, *, db_session, db_user, **kwargs):
        actor = _actor(db_session)

        async def present():
            with factory() as read:
                assert read.get(User, actor.id) is not None
            observed.append(actor.id)
            raise RuntimeError('synthetic delivery failure')

        assert uow.queue_telegram_after_commit(db_session, present)
        if kwargs['abort']:
            raise RuntimeError('synthetic storage abort')
        return actor.id

    update = SimpleNamespace(effective_user=None)
    marker = uow.SUPPRESS_FAILURE_REPLY.set(True)
    try:
        with pytest.raises(RuntimeError, match='synthetic storage abort'):
            asyncio.run(operation(update, None, abort=True))
        assert observed == []
        actor_id = asyncio.run(operation(update, None, abort=False))
        assert observed == [actor_id]
        with factory() as session:
            assert session.get(User, actor_id) is not None
    finally:
        uow.SUPPRESS_FAILURE_REPLY.reset(marker)


def test_keyed_web_intake_survives_process_exit_after_commit_before_response(factory):
    """The committed operation, not the first worker or its response, owns the batch."""
    import json
    import subprocess
    import sys
    from textwrap import dedent

    from capitalguard.infrastructure.db.models import WebCommandAudit

    with factory.begin() as session:
        actor = _actor(session).id
    worker = dedent('''
        import json
        import os
        import sys

        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeService

        engine = create_engine(os.environ['CG_TEST_PG_URL'])
        sessions = sessionmaker(bind=engine)
        with sessions.begin() as session:
            result = HistoricalWebIntakeService().create_batch_once(
                session, actor_id=int(sys.argv[1]), operation_key='web-restart-proof-001',
                payload={'source_kind': 'MANUAL_ADMIN_IMPORT', 'input_mode': 'PASTE',
                         'items': [{'raw_text': 'synthetic restart fixture'}]},
            )['batch']
        if sys.argv[2] == 'drop-response':
            os._exit(23)  # PostgreSQL committed; the process never returned the result.
        print(json.dumps({'id': result['id'], 'ref': result['ref']}))
    ''')

    def run(mode):
        return subprocess.run([sys.executable, '-c', worker, str(actor), mode],
                              capture_output=True, text=True, timeout=20, check=False)

    first = run('drop-response')
    assert first.returncode == 23, first.stderr
    assert not first.stdout
    with factory() as session:
        row = session.scalar(select(WebCommandAudit))
        assert row.status == 'COMPLETED' and row.actor_user_id == actor
        batch = session.get(HistoricalImportBatch, row.target_id)
        expected = {'id': batch.id, 'ref': batch.batch_ref}
    retry = run('retry')
    assert retry.returncode == 0, retry.stderr
    assert json.loads(retry.stdout) == expected
    with factory() as session:
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, WebCommandAudit):
            assert _rows(session, model) == 1


@pytest.mark.parametrize('source_kind', ['MANUAL_ADMIN_IMPORT', 'TELEGRAM_EXPORT'])
def test_owned_web_intake_keeps_canonical_identity_unverified(factory, source_kind):
    from capitalguard.infrastructure.db.models import HistoricalCanonicalMessage

    with factory.begin() as session:
        owner = _actor(session).id
        result = HistoricalWebIntakeService().create_batch_once(
            session, actor_id=owner, operation_key='web-source-classification-fixture',
            payload={'source_kind': source_kind, 'input_mode': 'TELEGRAM_EXPORT',
                     'items': [{'raw_text': 'synthetic archive entry', 'source_chat_id': -10031600,
                                'source_message_id': 950, 'source_origin_type': 'TELEGRAM_EXPORT'}]},
        )['batch']
        batch = session.get(HistoricalImportBatch, result['id'])
        receipt = session.scalar(select(HistoricalForwardReceipt))
        revision = session.scalar(select(HistoricalMessageRevision))
        message = session.get(HistoricalCanonicalMessage, revision.message_id)
        assert batch.requested_by_user_id == receipt.forwarding_user_id == owner
        assert revision.receipt_id == receipt.id and receipt.batch_id == batch.id
        assert (receipt.source_chat_id, receipt.source_message_id) == (-10031600, 950)
        assert result['items'][0]['source_verification'] == 'UNVERIFIED'
        assert message.source_kind == 'WEB_UNVERIFIED'


def test_authenticated_web_route_requires_key_before_writing_and_replays_same_key(factory, monkeypatch):
    from fastapi.testclient import TestClient
    from capitalguard.config import settings
    from capitalguard.infrastructure.db.models import WebCommandAudit
    from capitalguard.interfaces.api.main import app
    from capitalguard.interfaces.api.routers import webapp

    with factory.begin() as session:
        actor = _actor(session).telegram_user_id
    monkeypatch.setattr(webapp, 'session_scope', factory.begin)
    monkeypatch.setattr(settings, 'API_KEY', 'stage-d-http-fixture-key')
    client = TestClient(app)
    route = '/api/webapp/historical/intake'
    headers = {'Authorization': 'Bearer stage-d-http-fixture-key'}
    body = {'actor_telegram_id': actor, 'source_kind': 'MANUAL_ADMIN_IMPORT', 'input_mode': 'PASTE',
            'items': [{'raw_text': 'synthetic adapter contract'}]}
    keyed = {**body, 'idempotency_key': '1a000000-0000-4000-8000-000000000001'}
    assert client.post(route, json=keyed).status_code == 401

    def create(payload):
        result = client.post(route, headers=headers, json=payload)
        assert result.status_code == 200, result.text
        return result.json()['batch']['id']

    for bad in (body, {**body, 'idempotency_key': None}, {**body, 'idempotency_key': 'invalid'}):
        denied = client.post(route, headers=headers, json=bad)
        assert denied.status_code == 422
        assert 'Update or reload the client' in denied.json()['detail']
        assert 'This request did not create a batch' in denied.json()['detail']
    with factory() as session:
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, WebCommandAudit):
            assert _rows(session, model) == 0

    first = create(keyed)
    assert create(keyed) == first
    changed = client.post(route, headers=headers, json={**keyed, 'is_partial': True})
    assert changed.status_code == 422
    assert create({**keyed, 'idempotency_key': '1a000000-0000-4000-8000-000000000002'}) != first
    with factory() as session:
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, WebCommandAudit):
            assert _rows(session, model) == 2
        audits = session.execute(select(WebCommandAudit).order_by(WebCommandAudit.id)).scalars().all()
        assert (audits[0].target_id, audits[0].status) == (first, 'COMPLETED')


def test_direct_telegram_batch_is_recoverable_from_owned_web_reads_without_a_reply(factory, monkeypatch):
    from fastapi.testclient import TestClient
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.config import settings
    from capitalguard.infrastructure.db.models import TemporalForwardDecision, WebCommandAudit
    from capitalguard.interfaces.api.main import app
    from capitalguard.interfaces.api.routers import webapp

    with factory.begin() as session:
        actor = _actor(session)
        other = User(telegram_user_id=3100999, user_type=UserType.ANALYST, is_active=True)
        session.add(other)
        owner, stranger = actor.telegram_user_id, other.telegram_user_id
        batch, _, created = FrictionlessIngestionService().stage_owned_direct_intake(session, message=ForwardedMessageInput(
            receiver_chat_id=owner, receiver_message_id=41, forwarding_user_id=actor.id,
            source_chat_id=-10031009, source_message_id=42, source_origin_type='CHANNEL',
            source_message_timestamp=datetime(2025, 1, 1, tzinfo=timezone.utc),
            raw_text='synthetic Direct intake', metadata={'source_title': 'Fixture'},
        ))
        assert created
        batch_id, trace_ref = batch.id, batch.batch_ref
    # The stored intake exists without a Telegram reply or live handler context.
    monkeypatch.setattr(webapp, 'session_scope', factory.begin)
    monkeypatch.setattr(settings, 'API_KEY', 'stage-d-http-fixture-key')
    client = TestClient(app)
    route = '/api/webapp/historical/intake'
    headers = {'Authorization': 'Bearer stage-d-http-fixture-key'}

    def get(path, who):
        return client.get(path, headers=headers, params={'actor_telegram_id': who})

    listed = get(route, owner)
    assert listed.status_code == 200
    assert [(row['id'], row['ref']) for row in listed.json()['batches']] == [(batch_id, trace_ref)]
    detail = get(f'{route}/{batch_id}', owner)
    assert detail.status_code == 200
    assert detail.json()['batch']['items'][0]['raw_text'] == 'synthetic Direct intake'
    report = get(f'{route}/{batch_id}/report', owner)
    assert report.status_code == 200 and report.json()['report']['batch_ref'] == trace_ref
    assert get(route, stranger).json()['batches'] == []
    assert get(f'{route}/{batch_id}', stranger).status_code == 404
    assert get(f'{route}/{batch_id}/report', stranger).status_code == 404
    with factory() as session:
        for model in (HistoricalImportBatch, HistoricalForwardReceipt, HistoricalMessageRevision, TemporalForwardDecision):
            assert _rows(session, model) == 1
        assert _rows(session, WebCommandAudit) == 0


@pytest.mark.parametrize('command,expected_mode', [(None, 'AUTO'), ('historical_forward_start', 'BATCH'), ('historical_forward_one', 'SINGLE')])
def test_real_telegram_dispatch_stores_one_owned_receipt_in_the_selected_ingress(factory, monkeypatch, command, expected_mode):
    import asyncio
    from unittest.mock import AsyncMock
    from sqlalchemy.orm import scoped_session
    from telegram import Message, Update, User as BotUser
    from telegram.ext import Application, MessageHandler, filters
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import TemporalForwardDecision
    from capitalguard.interfaces.telegram import channel_linking_handler, forward_parsing_handler
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hist

    suffix = {'AUTO': 12, 'BATCH': 13, 'SINGLE': 14}[expected_mode]
    origin = -10031000 - suffix
    channel_code = f'CH-D-ROUTES-{suffix}'
    with factory.begin() as session:
        user = _actor(session)
        owner, actor_id = user.telegram_user_id, user.id
        session.add(ChannelCatalog(telegram_channel_id=origin, title='Fixture', public_ref=f'D-ROUTES-{suffix}', channel_code=channel_code))
    monkeypatch.setattr(uow, 'SessionScoped', scoped_session(factory))
    monkeypatch.setattr(Message, 'reply_text', AsyncMock())
    monkeypatch.setattr(hist, '_materialize_historical_content', AsyncMock())
    presentation = AsyncMock()
    monkeypatch.setattr(hist, '_queue_direct_intake_result', presentation)
    monkeypatch.setattr(hist, 'single_truth_live', lambda: True)
    monkeypatch.setenv('AI_SERVICE_URL', 'https://fixture.invalid')
    monkeypatch.setattr(hist, 'make_reader_call', lambda _actor: None)
    reader = AsyncMock(return_value=(
        hist.RoutingDecision('FIXTURE', True, 'PARSED', 'single_truth', {'asset': 'BTCUSDT', 'entry': 100}), None,
    ))
    monkeypatch.setattr(hist, 'route_text_single_truth', reader)
    app = Application.builder().token('123:synthetic-fixture').build()
    app.bot._bot_user = BotUser(id=1, first_name='Fixture', is_bot=True, username='fixture_bot')
    app._initialized = True
    escaped, errors = [], []

    async def unexpected(update, context):
        escaped.append(update.update_id)

    async def error(update, context):
        errors.append(context.error)

    channel_linking_handler.register_channel_linking_handler(app)
    hist.register_historical_forwarding_handlers(app)
    forward_parsing_handler.register_forward_parsing_handlers(app)
    app.add_handler(MessageHandler(filters.FORWARDED, unexpected), group=2)
    app.add_error_handler(error)

    def update(seq, text_value, *, forward):
        msg = {'message_id': seq, 'date': 1767225600, 'chat': {'id': owner, 'type': 'private'},
               'from': {'id': owner, 'is_bot': False, 'first_name': 'Fixture'}, 'text': text_value}
        if forward:
            msg['forward_origin'] = {'type': 'channel', 'date': 1735689600,
                                     'chat': {'id': origin, 'type': 'channel', 'title': 'Fixture'}, 'message_id': 73}
        else:
            msg['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(text_value.split()[0])}]
        return Update.de_json({'update_id': seq, 'message': msg}, app.bot)

    async def run():
        if command:
            await app.process_update(update(50, f'/{command} {channel_code}', forward=False))
        await app.process_update(update(51, 'synthetic forwarded fixture', forward=True))
        assert errors == [] and escaped == []
        assert reader.await_count == (1 if expected_mode == 'AUTO' else 0)
        await app.process_update(update(51, 'synthetic forwarded fixture', forward=True))

    asyncio.run(run())
    assert escaped == []
    assert errors == []
    if expected_mode == 'SINGLE':
        assert reader.await_count == 0
    from capitalguard.infrastructure.db.models import HistoricalCanonicalMessage

    with factory() as session:
        canonical = session.execute(
            select(HistoricalCanonicalMessage)
            .join(HistoricalMessageRevision, HistoricalMessageRevision.message_id == HistoricalCanonicalMessage.id)
            .join(HistoricalForwardReceipt, HistoricalForwardReceipt.id == HistoricalMessageRevision.receipt_id)
            .where(HistoricalForwardReceipt.receiver_message_id == 51)
        ).scalar_one()
        assert (canonical.source_kind, canonical.source_chat_id, canonical.external_message_id) == ("TELEGRAM", origin, 73)
        batch = session.scalar(select(HistoricalImportBatch))
        receipt = session.scalar(select(HistoricalForwardReceipt))
        assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == 1
        assert batch.requested_by_user_id == receipt.forwarding_user_id == actor_id
        assert batch.metadata_json['mode'] == expected_mode and receipt.batch_id == batch.id
        assert (receipt.receiver_message_id, receipt.source_message_id) == (51, 73)
        assert _rows(session, HistoricalMessageRevision) == 1
        assert _rows(session, TemporalForwardDecision) == (1 if expected_mode == 'AUTO' else 0)
    assert presentation.await_count == (1 if expected_mode == 'AUTO' else 0)
    if expected_mode == 'SINGLE':
        from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError

        # A colliding receiver id with different content is not a quiet replay.
        asyncio.run(app.process_update(update(51, 'different synthetic content', forward=True)))
        assert len(errors) == 1 and isinstance(errors.pop(), HistoricalSignalValidationError)
        assert reader.await_count == 0
        # New receiver update, same source and text: it must reach the current
        # Direct contract rather than being suppressed as transport redelivery.
        asyncio.run(app.process_update(update(52, 'synthetic forwarded fixture', forward=True)))
        assert errors == [] and escaped == [] and reader.await_count == 1
        with factory() as session:
            assert _rows(session, HistoricalImportBatch) == _rows(session, HistoricalForwardReceipt) == 2
            assert session.scalar(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.receiver_message_id == 52)) is not None
