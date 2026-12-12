from dataclasses import replace
from decimal import Decimal as D

import pytest

from capitalguard.application.services.native_result_writer import AcceptedNativeContract, stage_partial
from capitalguard.domain.native_result_intake import Evidence, ExitIntent, RecommendationIdentity, Status
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository

ID = RecommendationIdentity('REC-SYNTHETIC-V5C')
C = AcceptedNativeContract(ID, D('100'), 'LONG')
E = ExitIntent(ID, 'effect-1', D('120'), D('25'))


@pytest.fixture
def rec(db_session):
    user = UserRepository(db_session).find_or_create(telegram_id=39717, first_name='Fixture')
    row = Recommendation(public_ref=ID.reference, analyst_id=user.id, asset='BTCUSDT', side='LONG',
                         entry=D(100), stop_loss=D(90), targets=[], status=RecommendationStatusEnum.ACTIVE)
    db_session.add(row)
    db_session.commit()
    return row.id


def snapshot(db, rec):
    db.expire_all()
    return (db.get(Recommendation, rec).open_size_percent, db.query(RecommendationEvent).count())


def test_real_models_rollback_and_retry_in_one_caller_transaction(db_session, rec):
    def apply(intent=E, evidence=Evidence.PROVEN):
        return stage_partial(db_session, contract=C, intent=intent, evidence=evidence).status
    assert apply(evidence=Evidence.INSUFFICIENT) is Status.PENDING
    assert snapshot(db_session, rec) == (D('100'), 0)
    assert apply() is Status.READY
    db_session.flush()
    assert snapshot(db_session, rec) == (D('75'), 1)
    db_session.rollback()
    assert snapshot(db_session, rec) == (D('100'), 0)
    assert apply() is Status.READY
    db_session.commit()
    assert apply() is Status.DUPLICATE
    assert apply(replace(E, price=D('121'))) is Status.REJECTED
    assert snapshot(db_session, rec) == (D('75'), 1)
    assert db_session.query(RecommendationEvent).one().event_data['price'] == '120'


@pytest.mark.parametrize('contract,intent,reason', [
    (replace(C, entry=D('104')), E, 'IDENTITY_OR_BASIS_CHANGED'),
    (C, replace(E, original_share=D('25.005')), 'UNSUPPORTED_SHARE_PRECISION'),
    (C, replace(E, original_share=D('100')), 'NOT_PARTIAL'),
])
def test_candidate_writer_does_not_reprice_or_guess_terminal_effect(db_session, rec, contract, intent, reason):
    result = stage_partial(db_session, contract=contract, intent=intent, evidence=Evidence.PROVEN)
    assert result.status is Status.REJECTED and result.reason == reason
    assert snapshot(db_session, rec) == (D('100'), 0)


def test_candidate_terminal_matches_remaining_and_keeps_partial_key(db_session, rec):
    from datetime import datetime, timezone
    from capitalguard.application.services.native_result_writer import stage_final

    close_time = datetime(2026, 12, 12, tzinfo=timezone.utc)
    final = replace(E, key='finish', price=D('90'), original_share=D('75'))
    assert stage_partial(db_session, contract=C, intent=E, evidence=Evidence.PROVEN).status is Status.READY
    db_session.commit()
    def close(intent=final, when=close_time):
        return stage_final(db_session, contract=C, intent=intent, evidence=Evidence.PROVEN, closed_at=when)
    assert close(replace(final, original_share=D('74'))).reason == 'NOT_REMAINING_SHARE'
    assert close(replace(final, key=E.key)).reason == 'CONFLICTING_EFFECT'
    assert close().status is Status.READY
    db_session.rollback()
    assert snapshot(db_session, rec) == (D('75'), 1)
    assert close().status is Status.READY
    db_session.commit()
    assert close().status is Status.DUPLICATE
    assert close(when=close_time.replace(day=13)).reason == 'CONFLICTING_EFFECT'
    assert snapshot(db_session, rec) == (D('0'), 2)
    row = db_session.get(Recommendation, rec)
    assert row.exit_price == D('90') and row.status is RecommendationStatusEnum.CLOSED


@pytest.mark.parametrize('side,first,last', [('LONG','120','90'),('SHORT','80','110')])
def test_result_and_exit_commit_together_with_original_size_weights(db_session, rec, side, first, last):
    from datetime import datetime, timezone
    from capitalguard.application.services.native_result_writer import stage_final

    row = db_session.get(Recommendation, rec)
    row.side = side
    db_session.commit()
    contract = replace(C, side=side)
    assert stage_partial(db_session, contract=contract, intent=replace(E, price=D(first)),
                         evidence=Evidence.PROVEN).status is Status.READY
    db_session.commit()
    partial = db_session.query(RecommendationEvent).one().event_data.copy()
    assert D(partial['weighted_contribution_pct']) == D('5')
    terminal = replace(E, key='finish', price=D(last), original_share=D('75'))
    def close():
        return stage_final(db_session, contract=contract, intent=terminal, evidence=Evidence.PROVEN,
                           closed_at=datetime(2026,12,12,tzinfo=timezone.utc))
    assert close().status is Status.READY
    db_session.rollback()
    assert snapshot(db_session, rec) == (D('75'), 1)
    assert close().status is Status.READY
    db_session.commit()
    events = db_session.query(RecommendationEvent).order_by(RecommendationEvent.id).all()
    assert events[0].event_data == partial
    assert D(events[1].event_data['last_exit_price_return_pct']) == D('-10')
    assert D(events[1].event_data['weighted_closed_original_size_return_pct']) == D('-2.5')
    assert close().status is Status.DUPLICATE
    assert snapshot(db_session, rec) == (D('0'), 2)


def test_incomplete_legacy_exit_history_is_neither_overwritten_nor_repriced(db_session, rec):
    row = db_session.get(Recommendation, rec)
    row.open_size_percent = D('75')
    old = RecommendationEvent(recommendation_id=rec,event_type='PARTIAL',event_data={'old_result':'3.14'})
    db_session.add(old)
    db_session.commit()
    rejected = stage_partial(db_session, contract=C, intent=E, evidence=Evidence.PROVEN)
    assert rejected.reason == 'INCOMPLETE_RETURN_HISTORY'
    assert snapshot(db_session, rec) == (D('75'), 1)
    assert db_session.query(RecommendationEvent).one().event_data == {'old_result':'3.14'}


def test_notice_intent_is_an_atomic_journal_record_not_a_send(db_session, rec):
    from datetime import datetime, timezone
    from capitalguard.application.services.native_result_writer import stage_final
    from capitalguard.infrastructure.db.models import PublicationDelivery

    final = replace(E, key='close', price=D('90'), original_share=D('100'))
    def close(requested, evidence=Evidence.PROVEN):
        return stage_final(db_session, contract=C, intent=final, evidence=evidence,
                           closed_at=datetime(2026,12,12,tzinfo=timezone.utc), record_notice_intent=requested)
    assert close(True, Evidence.INSUFFICIENT).status is Status.PENDING
    assert snapshot(db_session, rec) == (D('100'), 0)
    assert close(True).status is Status.READY
    db_session.rollback()
    assert snapshot(db_session, rec) == (D('100'), 0)
    assert close(True).status is Status.READY
    db_session.commit()
    assert close(True).status is Status.DUPLICATE
    assert close(False).reason == 'CONFLICTING_EFFECT'
    row = db_session.query(RecommendationEvent).one().event_data
    assert row['notice_intent']['state'] == 'AWAITING_ROUTING'
    assert len(row['notice_intent']['key']) == 64
    assert D(row['weighted_closed_original_size_return_pct']) == D('-10')
    assert db_session.query(PublicationDelivery).count() == 0
