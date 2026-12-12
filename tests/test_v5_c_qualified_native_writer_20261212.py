from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.qualified_native_result import AcceptedEvidenceScope, QualifiedEffectClaim, stage_qualified_exit
from capitalguard.domain.native_result_evidence import EvidenceClaim
from capitalguard.domain.native_result_intake import Status
from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
from tests.test_v5_c_recommendation_writer_20261212 import C, E, rec, snapshot  # noqa: F401

SERIES = ('fixture-feed', 'Spot', 'BTCUSDT', 'TRADE', 4)
SCOPE = AcceptedEvidenceScope(C, 'fixture-revision', SERIES, 100)
EVIDENCE = EvidenceClaim(C.identity, SCOPE.revision, SERIES, 100, 100, 105, 105)
CLAIM = QualifiedEffectClaim(EVIDENCE, E)


@pytest.mark.parametrize('claim,expected', [
    (None, Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, covered_after=101)), Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, observed_ambiguity=True)), Status.PENDING),
    (replace(CLAIM, evidence=replace(EVIDENCE, revision='old')), Status.REJECTED),
    (replace(CLAIM, evidence=replace(EVIDENCE, series=SERIES[:-1]+(9,))), Status.REJECTED),
    (replace(CLAIM, intent=replace(E, price=Decimal('121'))), Status.REJECTED),
])
def test_unqualified_claim_never_reaches_persisted_effect(db_session, rec, claim, expected):
    result = stage_qualified_exit(db_session, scope=SCOPE, intent=E, claim=claim)
    assert result.status is expected
    assert snapshot(db_session, rec) == (100, 0)


def test_qualified_terminal_commits_one_result_and_unrouted_intent(db_session, rec):
    intent = replace(E, price=Decimal('90'), original_share=Decimal('100'))
    def apply():
        return stage_qualified_exit(db_session, scope=SCOPE, intent=intent, claim=replace(CLAIM, intent=intent),
                                    closed_at=datetime(2026,12,12,tzinfo=timezone.utc), record_notice_intent=True)
    assert apply().status is Status.READY
    db_session.commit()
    assert apply().status is Status.DUPLICATE
    assert snapshot(db_session, rec) == (0, 1)
    event = db_session.query(RecommendationEvent).one().event_data
    assert Decimal(event['weighted_closed_original_size_return_pct']) == Decimal('-10')
    assert event['notice_intent']['state'] == 'AWAITING_ROUTING'
    assert db_session.query(PublicationDelivery).count() == 0
