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


def test_fixture_writer_retries_only_after_commit_and_never_books_pending(tmp_path):
    import sqlite3
    path = tmp_path / 'native-intake.sqlite'
    with sqlite3.connect(path) as conn:
        conn.execute('create table effect (rec text, effect_key text, price text, share text, primary key(rec,effect_key))')
        conn.execute('create table intent (rec text, effect_key text, primary key(rec,effect_key))')

    def consume(intent, evidence, interrupt=False):
        with sqlite3.connect(path) as conn:
            conn.execute('begin immediate')
            k = (REC.reference, intent.key)
            saved = conn.execute('select price,share from effect where rec=? and effect_key=?', k).fetchone()
            existing = ExitIntent(REC, intent.key, Decimal(saved[0]), Decimal(saved[1])) if saved else None
            result = decision(intent=intent, evidence=evidence, committed=existing)
            if result.proposal is not None:
                conn.execute('insert into effect values (?,?,?,?)', (*k,str(intent.price),str(intent.original_share)))
                conn.execute('insert into intent values (?,?)', k)
                if interrupt:
                    raise RuntimeError('fixture rollback')
            return result.status

    assert consume(EXIT, Evidence.AMBIGUOUS) is Status.PENDING
    with pytest.raises(RuntimeError, match='fixture rollback'):
        consume(EXIT, Evidence.PROVEN, interrupt=True)
    with sqlite3.connect(path) as conn:
        assert conn.execute('select count(*) from effect').fetchone() == (0,)
        assert conn.execute('select count(*) from intent').fetchone() == (0,)
    assert consume(EXIT, Evidence.PROVEN) is Status.READY
    assert consume(EXIT, Evidence.PROVEN) is Status.DUPLICATE
    assert consume(replace(EXIT, price=Decimal('121')), Evidence.PROVEN) is Status.REJECTED
    with sqlite3.connect(path) as conn:
        assert conn.execute('select price,share from effect').fetchall() == [('120', '25')]
        assert conn.execute('select rec,effect_key from intent').fetchall() == [(REC.reference, EXIT.key)]
