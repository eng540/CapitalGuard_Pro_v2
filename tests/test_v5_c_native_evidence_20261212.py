from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.domain.native_result_evidence import EvidenceClaim, qualify
from capitalguard.domain.native_result_intake import Evidence, ExitIntent, RecommendationIdentity, Status, decide

REC = RecommendationIdentity('REC-SYNTHETIC-V5C')
SERIES = ('test-feed', 'Spot', 'BTCUSDT', 'TRADE', 1)
CLAIM = EvidenceClaim(REC, 'revision-a', SERIES, 100, 100, 103, 103)


def check(c):
    return qualify(identity=REC, revision='revision-a', series=SERIES, original_cut=100, claim=c)


@pytest.mark.parametrize('claim,status', [(None, Evidence.INSUFFICIENT),
    (replace(CLAIM, covered_after=101), Evidence.INSUFFICIENT),
    (replace(CLAIM, covered_through=102), Evidence.INSUFFICIENT),
    (replace(CLAIM, observed_ambiguity=True), Evidence.AMBIGUOUS), (CLAIM,Evidence.PROVEN)])
def test_market_evidence_status_precedes_any_effect_proposal(claim, status):
    evidence = check(claim)
    assert evidence is status
    intent = ExitIntent(REC,'fixture-effect',Decimal('120'),Decimal('25'))
    result = decide(identity=REC,intent=intent,evidence=evidence)
    assert (result.status, result.proposal) == ((Status.READY,intent) if status is Evidence.PROVEN else (Status.PENDING,None))


@pytest.mark.parametrize('change', [dict(revision='stale'), dict(series=SERIES[:-1]+(2,)), dict(original_cut=101),
                                    dict(covered_after=99), dict(effect_sequence=100), dict(identity=RecommendationIdentity('other'))])
def test_conflicting_or_invalid_claim_is_not_pending_coverage(change):
    assert check(replace(CLAIM, **change)) is None
