"""Q9 inputs are inspectable only inside the existing owner's private receipt route."""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from capitalguard.application.services.historical_inspect_service import Q9_SIGNAL_UNAVAILABLE, inspect_q9_signal_inputs
from capitalguard.application.services.web_command_service import WebCommandError
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import (
    HistoricalCanonicalMessage, HistoricalForwardReceipt, HistoricalImportBatch,
    HistoricalMessageRevision, HistoricalRecommendationDraft, HistoricalSignal, HistoricalSignalEvent,
    HistoricalSignalEvidence, HistoricalSignalMaterialization, User,
)
from capitalguard.interfaces.telegram.admin_commands import inspect_receipt_cmd

OWNER_ID = 649001
OTHER_ID = 649002
DECISION = datetime(2026, 12, 14, 16, 26, tzinfo=timezone.utc)
LAST = datetime(2026, 12, 14, 18, 41, tzinfo=timezone.utc)


@pytest.fixture
def owned_data(db_session, monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', OWNER_ID)
    owner, other = User(telegram_user_id=OWNER_ID), User(telegram_user_id=OTHER_ID)
    db_session.add_all([owner, other]); db_session.flush()

    def make(tag, batch_owner, forwarder, lineage=True):
        batch = HistoricalImportBatch(batch_ref=f'batch-{tag}', source_kind='TELEGRAM_FORWARD',
                                      requested_by_user_id=batch_owner, manifest_hash=f'manifest-{tag}')
        db_session.add(batch); db_session.flush()
        source = HistoricalSignalEvidence(batch_id=batch.id, source_kind='TELEGRAM_FORWARD',
                    message_timestamp=DECISION, content_hash=f'hash-{tag}', dedup_key=f'source-{tag}',
                    raw_text='private source content not needed by Q9')
        canonical = HistoricalCanonicalMessage(source_kind='TELEGRAM_FORWARD', source_chat_id=1,
                         external_message_id=tag, first_observed_at=DECISION)
        db_session.add_all([source, canonical]); db_session.flush()
        signal = HistoricalSignal(public_ref=f'HIST-DIAG-{tag}', evidence_id=source.id,
                                  analyst_id=owner.id, asset='BTC', side='LONG', entry=Decimal('1234.567'),
                                  decision_timestamp=DECISION)
        receipt = HistoricalForwardReceipt(batch_id=batch.id, evidence_id=source.id, forwarding_user_id=forwarder,
                          receiver_chat_id=1, receiver_message_id=tag, source_origin_type='CHANNEL', content_hash=f'hash-{tag}')
        db_session.add_all([signal, receipt]); db_session.flush()
        if lineage:
            revision = HistoricalMessageRevision(message_id=canonical.id, revision_number=1, observed_at=DECISION,
                          source_origin_type='CHANNEL', content_hash=f'hash-{tag}', receipt_id=receipt.id,
                          evidence_id=source.id)
            db_session.add(revision); db_session.flush()
            draft = HistoricalRecommendationDraft(revision_id=revision.id, draft_kind='NEW_RECOMMENDATION',
                          confidence_score=1, evidence_chain_json={})
            db_session.add(draft); db_session.flush()
            root = HistoricalSignalMaterialization(draft_id=draft.id, signal_id=signal.id, revision_id=revision.id,
                        evidence_id=source.id, materialization_kind='NEW_RECOMMENDATION', source_timestamp=DECISION,
                        provenance_json={})
            db_session.add(root); db_session.flush()
        return signal

    return (
        make(1, owner.id, owner.id), make(2, owner.id, other.id), make(3, other.id, owner.id),
        make(4, None, owner.id), make(5, owner.id, None), make(6, owner.id, owner.id, lineage=False),
    )


def test_reads_current_owned_inputs_and_latest_only_without_provider_or_mutation(owned_data, db_session, monkeypatch):
    from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
    signal = owned_data[0]
    db_session.add(HistoricalSignalEvent(signal_id=signal.id, event_type='TP1', event_timestamp=LAST,
                     event_data={'debug': 'private event content'}, dedup_key='q9-diag-tp1'))
    db_session.flush()
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED', True)
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET', 'FUTURES')
    fetch = AsyncMock(side_effect=AssertionError('no network'))
    monkeypatch.setattr(SimulationCompletionService, '_fetch_gap', fetch)
    statements = []
    connection = db_session.connection()
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(connection, 'before_cursor_execute', capture)
    try:
        result = inspect_q9_signal_inputs(db_session, signal.id, actor_telegram_id=OWNER_ID)
    finally:
        event.remove(connection, 'before_cursor_execute', capture)
    assert statements and all(s.lstrip().upper().startswith('SELECT') for s in statements)
    assert len(statements) == 2  # owner lookup, then ONE projected SELECT for both authorizers and data
    assert 'raw_text' not in statements[-1] and 'metadata_json' not in statements[-1]
    assert '1234.567' in result and DECISION.isoformat() in result and LAST.isoformat() in result
    assert 'BTCUSDT' in result and 'LONG' in result and 'FUTURES' in result and 'SPOT' in result
    assert 'الفاصل: 1m' in result and 'شمعة الرفض الأصلية' in result
    assert 'private' not in result and 'TP1' not in result and 'HIST-DIAG' not in result
    fetch.assert_not_called()


def test_terminal_rejection_is_distinct_from_no_events_and_respects_existing_owner_scope(owned_data, db_session):
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    owned, foreign, *_ = owned_data
    label = 'رفض نهائي للدخول غير المعقول'
    assert label not in inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OWNER_ID)
    db_session.add_all([HistoricalCompletionAttempt(signal_id=row.id, attempted_at=LAST, outcome='ENTRY_REJECTED')
                        for row in (owned, foreign)])
    db_session.flush()
    result = inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OWNER_ID)
    assert label in result and 'لا حدث مثبت' in result and 'ENTRY_REJECTED' not in result
    assert inspect_q9_signal_inputs(db_session, foreign.id, actor_telegram_id=OWNER_ID) == Q9_SIGNAL_UNAVAILABLE


def test_both_ownership_mismatches_absent_provenance_and_missing_are_identical(owned_data, db_session):
    owned, *denied = owned_data
    for signal_id in [s.id for s in denied] + [99_999_999]:
        # All the fixture signals claim this analyst; that identity is insufficient.
        assert inspect_q9_signal_inputs(db_session, signal_id, actor_telegram_id=OWNER_ID) == Q9_SIGNAL_UNAVAILABLE
    with pytest.raises(WebCommandError):
        inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OTHER_ID)


def test_ambiguous_roots_fail_closed_even_with_one_exact_owner_match(owned_data, db_session):
    owned, foreign_receipt, *_ = owned_data
    foreign = db_session.query(HistoricalSignalMaterialization).filter_by(signal_id=foreign_receipt.id).one()
    foreign.signal_id = owned.id
    db_session.flush()
    assert inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OWNER_ID) == Q9_SIGNAL_UNAVAILABLE



def test_related_materialization_does_not_transfer_ownership_in_either_direction(owned_data, db_session):
    owned, foreign_forward, foreign_batch, *_ = owned_data
    parent = db_session.query(HistoricalSignalMaterialization).filter_by(signal_id=owned.id).one()
    foreign_root = db_session.query(HistoricalSignalMaterialization).filter_by(signal_id=foreign_forward.id).one()
    derived = db_session.query(HistoricalSignalMaterialization).filter_by(signal_id=foreign_batch.id).one()
    # A later correction/update can attach a different source revision to the same signal.
    # It cannot revoke the original submitter's access or establish access to another root.
    derived.signal_id = owned.id
    derived.related_materialization_id = parent.id
    db_session.flush()
    assert '1234.567' in inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OWNER_ID)
    derived.signal_id = foreign_forward.id
    derived.related_materialization_id = foreign_root.id
    db_session.flush()
    assert inspect_q9_signal_inputs(db_session, foreign_forward.id, actor_telegram_id=OWNER_ID) == Q9_SIGNAL_UNAVAILABLE


def test_owned_alternate_receipt_on_same_evidence_never_substitutes_for_original(owned_data, db_session):
    owned, foreign_forward, *_ = owned_data
    owner_core_id = db_session.query(User.id).filter_by(telegram_user_id=OWNER_ID).scalar()
    for signal, alternate_forwarder in ((owned, None), (foreign_forward, owner_core_id)):
        source = db_session.get(HistoricalSignalEvidence, signal.evidence_id)
        alternate = HistoricalForwardReceipt(batch_id=source.batch_id, evidence_id=source.id,
                     forwarding_user_id=alternate_forwarder, receiver_chat_id=1,
                     receiver_message_id=1000 + signal.id, source_origin_type='CHANNEL', content_hash='duplicate')
        db_session.add(alternate)
    db_session.flush()
    assert '1234.567' in inspect_q9_signal_inputs(db_session, owned.id, actor_telegram_id=OWNER_ID)
    assert inspect_q9_signal_inputs(db_session, foreign_forward.id, actor_telegram_id=OWNER_ID) == Q9_SIGNAL_UNAVAILABLE


def test_reader_refuses_missing_core_owner(owned_data, db_session, monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_ADMIN_CHAT_ID', 649003)
    with pytest.raises(WebCommandError, match='does not exist'):
        inspect_q9_signal_inputs(db_session, owned_data[0].id, actor_telegram_id=649003)


@pytest.mark.parametrize('market,enabled,expected,has_fallback', [(None, False, 'MARKET_UNPROVEN', False), ('SPOT', True, 'SPOT', False)])
def test_does_not_guess_current_market_or_historical_fallback(owned_data, db_session, monkeypatch, market, enabled, expected, has_fallback):
    signal = owned_data[0]
    signal.market = market
    db_session.flush()
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED', enabled)
    monkeypatch.setattr(settings, 'HISTORICAL_ASSUMED_MARKET', 'FUTURES')
    result = inspect_q9_signal_inputs(db_session, signal.id, actor_telegram_id=OWNER_ID)
    assert f'سلسلة ق-9 الأساسية الآن: {expected}' in result and 'لا حدث مثبت' in result
    assert ('FUTURES: نعم' in result) is has_fallback


@pytest.mark.asyncio
async def test_only_exact_private_owner_may_dispatch_q9_command(owned_data, monkeypatch):
    from capitalguard.infrastructure.db import uow
    from capitalguard.application.services import historical_inspect_service as inspect
    calls = []
    @contextmanager
    def read_session():
        yield object()
    def spy(session, signal_id, *, actor_telegram_id):
        calls.append((signal_id, actor_telegram_id))
        return 'one scoped result'
    monkeypatch.setattr(uow, 'independent_read_session', read_session)
    monkeypatch.setattr(inspect, 'inspect_q9_signal_inputs', spy)
    reply = AsyncMock()
    def update(actor, chat, chat_type):
        return SimpleNamespace(effective_user=SimpleNamespace(id=actor), effective_chat=SimpleNamespace(id=chat, type=chat_type),
                               effective_message=SimpleNamespace(reply_text=reply))
    for bad in (update(OWNER_ID, OWNER_ID, 'group'), update(OTHER_ID, OTHER_ID, 'private'), update(OWNER_ID, OTHER_ID, 'private')):
        await inspect_receipt_cmd(bad, SimpleNamespace(args=['q9:487']))
    assert not calls
    reply.assert_not_called()
    mine = update(OWNER_ID, OWNER_ID, 'private')
    for malformed in (['q9:0'], ['q9:487', '488'], ['q9:٤٨٧'], ['q9:1234567890']):
        await inspect_receipt_cmd(mine, SimpleNamespace(args=malformed))
    assert not calls
    await inspect_receipt_cmd(mine, SimpleNamespace(args=['q9:487']))
    assert calls == [(487, OWNER_ID)]
    reply.assert_awaited_with('one scoped result', protect_content=True)
