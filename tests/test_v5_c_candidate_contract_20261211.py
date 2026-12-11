from dataclasses import replace
from decimal import Decimal as D

import pytest

from tests.v5_c_candidate_contract import Exit, InvalidEvidence, Position, Result, calculate


@pytest.mark.parametrize('side,tp,sl',[('LONG','120','90'),('SHORT','80','110')])
def test_new_contract_distinguishes_weighted_and_last_on_unordered_retry(side,tp,sl):
    pos = Position('NATIVE','fixture-a',side,D('100'))
    first = Exit('NATIVE','fixture-a','first',1,D(tp),D('25'))
    last = Exit('NATIVE','fixture-a','last',2,D(sl),D('75'),True)
    assert calculate(pos,(last,first,first,last)) == Result(D('100'),D('-2.5'),D('-10'),('first','last'))
    assert calculate(pos,(first,)) == Result(D('25'),D('5'),D('20'),('first',))


@pytest.mark.parametrize('change', [dict(namespace='FOLLOWER'),dict(reference='fixture-b'),dict(effect_key=''),
                                    dict(selected_price=D('NaN')),dict(selected_price=D('0')),dict(order=True),
                                    dict(original_share=D('74')),dict(original_share=D('76')),dict(terminal=False)])
def test_new_contract_does_not_guess_invalid_identity_evidence_or_remaining_size(change):
    pos = Position('NATIVE','fixture-a','LONG',D('100'))
    first = Exit('NATIVE','fixture-a','first',1,D('120'),D('25'))
    last = Exit('NATIVE','fixture-a','last',2,D('90'),D('75'),True)
    with pytest.raises(InvalidEvidence):
        calculate(pos,(first,replace(last,**change)))


def test_conflicting_duplicate_is_not_another_effect():
    pos = Position('NATIVE','fixture-a','LONG',D('100'))
    first = Exit('NATIVE','fixture-a','first',1,D('120'),D('25'))
    with pytest.raises(InvalidEvidence,match='conflicting effect'):
        calculate(pos,(first,replace(first,selected_price=D('121'))))


def test_identical_display_reference_does_not_merge_different_record_types():
    pos = Position('NATIVE','same-display','LONG',D('100'))
    record = Exit('HISTORICAL','same-display','first',1,D('120'),D('25'))
    with pytest.raises(InvalidEvidence,match='mixed identity'):
        calculate(pos,(record,))


@pytest.mark.parametrize('entry,side', [(D('0'),'LONG'), (D('NaN'),'LONG'), (D('100'),'UNKNOWN')])
def test_candidate_financial_basis_must_be_positive_finite_and_supported(entry, side):
    with pytest.raises(InvalidEvidence, match='invalid basis'):
        calculate(Position('NATIVE','fixture-a',side,entry), ())


@pytest.mark.parametrize('extra,reason', [
    (Exit('NATIVE','fixture-a','other',1,D('115'),D('10')), 'ambiguous order'),
    (Exit('NATIVE','fixture-a','other',3,D('95'),D('1')), 'invalid or late exit'),
])
def test_stage_c_candidate_does_not_guess_simultaneous_or_post_terminal_effects(extra, reason):
    position = Position('NATIVE','fixture-a','LONG',D('100'))
    first = Exit('NATIVE','fixture-a','first',1,D('120'),D('25'))
    terminal = Exit('NATIVE','fixture-a','last',2,D('90'),D('75'),True)
    with pytest.raises(InvalidEvidence, match=reason):
        calculate(position, (terminal, extra, first))


@pytest.mark.parametrize('part,outcome', [('0', None), ('10', D('1')), ('25', D('2.5')), ('37.5', D('3.75'))])
def test_candidate_decimal_partial_is_a_share_of_original_not_remaining(part,outcome):
    position = Position('NATIVE','fixture-a','LONG',D('100'))
    effect = Exit('NATIVE','fixture-a','only',1,D('110'),D(part))
    if outcome is None:
        with pytest.raises(InvalidEvidence):
            calculate(position, (effect,))
    else:
        assert calculate(position, (effect,)) == Result(D(part), outcome, D('10'), ('only',))
