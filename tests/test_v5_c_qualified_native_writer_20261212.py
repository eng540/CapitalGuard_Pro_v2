from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.qualified_native_result import AcceptedEvidenceScope, QualifiedEffectClaim, stage_qualified_exit
from capitalguard.domain.native_result_evidence import EvidenceClaim
from capitalguard.domain.native_result_intake import Status
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, RecommendationEvent
from capitalguard.application.services.native_result_writer import evaluation_terms_digest
from tests.test_v5_c_recommendation_writer_20261212 import C, E, rec, snapshot  # noqa: F401

SERIES = ('fixture-feed', 'Spot', 'BTCUSDT', 'TRADE', 4)
SCOPE = AcceptedEvidenceScope(C, 'fixture-revision', SERIES, 100)
EVIDENCE = EvidenceClaim(C.identity, SCOPE.revision, SERIES, 100, 100, 105, 105)
CLAIM = QualifiedEffectClaim(EVIDENCE, E)


def accepted_scope(db, rec_id):
    return replace(SCOPE, accepted_terms=evaluation_terms_digest(db.get(Recommendation, rec_id)))


@pytest.mark.parametrize('claim,expected', [
    (None, Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, covered_after=101)), Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, observed_ambiguity=True)), Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, revision='old')), Status.REJECTED),
    (replace(CLAIM, evidence=replace(EVIDENCE, series=SERIES[:-1]+(9,))), Status.REJECTED),
    (replace(CLAIM, intent=replace(E, price=Decimal('121'))), Status.REJECTED),
])
def test_unqualified_claim_never_reaches_persisted_effect(db_session, rec, claim, expected):
    scope = accepted_scope(db_session, rec)
    claim = replace(claim, evaluated_terms=scope.accepted_terms) if claim is not None else None
    result = stage_qualified_exit(db_session, scope=scope, intent=E, claim=claim)
    assert result.status is expected
    assert snapshot(db_session, rec) == (100, 0)


def test_qualified_terminal_commits_one_result_and_unrouted_intent(db_session, rec):
    intent = replace(E, price=Decimal('90'), original_share=Decimal('100'))
    scope = accepted_scope(db_session, rec)
    def apply():
        return stage_qualified_exit(db_session, scope=scope, intent=intent,
                                    claim=replace(CLAIM, intent=intent, evaluated_terms=scope.accepted_terms),
                                    closed_at=datetime(2026,12,12,tzinfo=timezone.utc), record_notice_intent=True)
    assert apply().status is Status.READY
    db_session.commit()
    assert apply().status is Status.DUPLICATE
    assert snapshot(db_session, rec) == (0, 1)
    event = db_session.query(RecommendationEvent).one().event_data
    assert Decimal(event['weighted_closed_original_size_return_pct']) == Decimal('-10')
    assert event['notice_intent']['state'] == 'AWAITING_ROUTING'
    assert db_session.query(PublicationDelivery).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('series', ['Spot', 'Futures'])
async def test_real_unattached_streamer_queue_cannot_qualify_original_eligibility(db_session, rec, series):
    from asyncio import Queue
    from types import SimpleNamespace
    from capitalguard.application.services.qualified_native_result import stage_from_current_market_queue
    from capitalguard.infrastructure.sched.price_streamer import PriceStreamer

    queue = Queue()
    source = SimpleNamespace(price_queue=queue)
    await PriceStreamer._handle_price(source, {'symbol':'BTCUSDT', 'market':series, 'price':120,
                                                'agg_id':105, 'venue_ts':1000})
    observation = queue.get_nowait()
    assert observation['market'] == series and observation['agg_id'] == 105
    result = stage_from_current_market_queue(db_session, scope=accepted_scope(db_session, rec), intent=E, observation=observation)
    assert result.status is Status.PENDING
    assert snapshot(db_session, rec) == (100, 0)


@pytest.mark.parametrize('observation', [
    {'control':'resync_done'}, {'symbol':'BTCUSDT','replay':True,'window':500,'agg_id':105},
    {'symbol':'BTCUSDT','revision':'fixture-revision','original_cut':100,'evidence':CLAIM},
])
def test_existing_unattested_market_envelopes_never_upgrade_to_verified(db_session, rec, observation):
    from capitalguard.application.services.qualified_native_result import stage_from_current_market_queue

    result = stage_from_current_market_queue(db_session, scope=accepted_scope(db_session, rec), intent=E, observation=observation)
    assert result.status is Status.PENDING and snapshot(db_session, rec) == (100, 0)


@pytest.mark.parametrize('attribute,value', [
    ('stop_loss', Decimal('95')), ('targets', [{'price':'125','close_percent':25}]), ('market','Spot'),
])
def test_evidence_matching_an_earlier_terms_snapshot_stays_pending(db_session, rec, attribute, value):
    scope = accepted_scope(db_session, rec)
    setattr(db_session.get(Recommendation, rec), attribute, value)
    db_session.commit()
    result = stage_qualified_exit(db_session, scope=scope, intent=E,
                                  claim=replace(CLAIM, evaluated_terms=scope.accepted_terms))
    assert result.status is Status.PENDING and result.reason == 'EVALUATION_TERMS_CHANGED'
    assert snapshot(db_session, rec) == (100, 0)


def test_missing_terms_proof_holds_even_with_qualified_claim(db_session, rec):
    result = stage_qualified_exit(db_session, scope=SCOPE, intent=E, claim=CLAIM)
    assert result.status is Status.PENDING and result.reason == 'ACCEPTED_EVALUATION_TERMS_MISSING'
    assert snapshot(db_session, rec) == (100, 0)


@pytest.mark.parametrize('evaluated_terms', [None, '0' * 64])
def test_claim_without_matching_evaluation_terms_holds(db_session, rec, evaluated_terms):
    scope = accepted_scope(db_session, rec)
    result = stage_qualified_exit(db_session, scope=scope, intent=E,
                                  claim=replace(CLAIM, evaluated_terms=evaluated_terms))
    assert result.status is Status.PENDING and result.reason == 'EVIDENCE_EVALUATION_TERMS_MISMATCH'
    assert snapshot(db_session, rec) == (100, 0)
