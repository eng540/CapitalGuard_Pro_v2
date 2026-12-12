from dataclasses import replace
from decimal import Decimal

import pytest

from capitalguard.domain.native_result_intake import Evidence, ExitIntent, RecommendationIdentity, Status, decide

REC = RecommendationIdentity('fixture-rec')
EXIT = ExitIntent(REC, 'fixture-effect', Decimal('120'), Decimal('25'))


def decision(**overrides):
    args = dict(identity=REC, intent=EXIT, evidence=Evidence.PROVEN)
    return decide(**(args | overrides))


def test_proven_exit_proposes_exact_native_identity_and_terms():
    result = decision()
    assert result.status is Status.READY and result.proposal is EXIT


@pytest.mark.parametrize('evidence', [Evidence.INSUFFICIENT, Evidence.AMBIGUOUS])
def test_unproven_data_is_pending_and_never_proposes_a_write(evidence):
    result = decision(evidence=evidence)
    assert result.status is Status.PENDING and result.proposal is None
    assert decision().status is Status.READY  # no pending event consumed the identity


@pytest.mark.parametrize('changes', [dict(price=Decimal('121')), dict(original_share=Decimal('26')),
                                    dict(recommendation=RecommendationIdentity('wrong'))])
def test_committed_conflict_rejects_even_when_new_evidence_is_pending(changes):
    result = decision(committed=replace(EXIT, **changes), evidence=Evidence.INSUFFICIENT)
    assert result.status is Status.REJECTED and result.reason == 'CONFLICTING_EFFECT' and result.proposal is None


@pytest.mark.parametrize('evidence', list(Evidence))
def test_matching_committed_effect_is_inert_on_retry(evidence):
    result = decision(committed=replace(EXIT), evidence=evidence)
    assert result.status is Status.DUPLICATE and result.proposal is None


@pytest.mark.parametrize('updates', [dict(identity='fixture-rec'), dict(evidence='PROVEN'),
    dict(intent=replace(EXIT, recommendation=RecommendationIdentity('another'))),
    dict(intent=replace(EXIT, key=' ')), dict(intent=replace(EXIT, price=Decimal('NaN'))),
    dict(intent=replace(EXIT, price=Decimal('0'))), dict(intent=replace(EXIT, original_share=Decimal('101')))])
def test_invalid_input_is_rejected_as_distinct_from_unproved_evidence(updates):
    result = decision(**({'evidence': Evidence.AMBIGUOUS} | updates))
    assert result.status is Status.REJECTED and result.reason == 'INVALID_INPUT' and result.proposal is None
