"""Fake source only, real PostgreSQL atomicity with the isolated native writer."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import multiprocessing as mp

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.qualified_native_result import stage_qualified_exit
from capitalguard.domain.native_coverage_checkpoint import Advance, CoverageBasis, CoverageCheckpoint, VerifiedPoint, propose
from capitalguard.domain.native_result_intake import Status
from capitalguard.infrastructure.db.models import PublicationDelivery, Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_v5_c_qualified_native_writer_20261212 import CLAIM, EVIDENCE, SCOPE
from capitalguard.application.services.native_result_writer import evaluation_terms_digest
from tests.test_v5_c_recommendation_writer_20261212 import C, E

BASIS = CoverageBasis(C.identity, SCOPE.revision, SCOPE.series, 100)


def _point(seq, price='120'):
    return VerifiedPoint(BASIS.series, seq, Decimal(price))


@pytest.fixture
def state(factory):
    with factory.begin() as s:
        owner = UserRepository(s).find_or_create(telegram_id=7982112, first_name='Fixture')
        s.add(Recommendation(public_ref=C.identity.reference, analyst_id=owner.id, asset='BTCUSDT', side='LONG',
                             entry=100, stop_loss=90, targets=[], status=RecommendationStatusEnum.ACTIVE))
        s.execute(text('create table if not exists native_checkpoint_fixture '
                       '(id int primary key, revision text, original_cut int, seq int, price numeric, terms text, accepted_revision bigint)'))
        s.execute(text('truncate native_checkpoint_fixture'))
        digest = evaluation_terms_digest(s.query(Recommendation).one())
        s.execute(text('insert into native_checkpoint_fixture values (1,:rev,100,null,null,:terms,1)'),
                  {'rev': BASIS.revision, 'terms': digest})
        s.execute(text('create table if not exists native_revision_fixture (id int primary key, revision bigint not null)'))
        s.execute(text('truncate native_revision_fixture'))
        s.execute(text('insert into native_revision_fixture values (1,1)'))
    return factory


def _step(s, point, *, expected=BASIS, terminal=False, claim_revision=None, enforce_revision=False):
    row = s.execute(text('select revision,original_cut,seq,price,terms,accepted_revision from native_checkpoint_fixture where id=1 for update')).one_or_none()
    if enforce_revision:
        # Bound before *any* progress, even a point that produces no effect.
        s.query(Recommendation).with_for_update().one()
        revision = s.scalar(text('select revision from native_revision_fixture where id=1 for update'))
        if (row is None or type(claim_revision) is not int or type(revision) is not int
                or claim_revision != row.accepted_revision or revision != row.accepted_revision):
            return Status.PENDING
    cp = CoverageCheckpoint(replace(BASIS, revision=row.revision, original_cut=row.original_cut),
                            _point(row.seq, row.price) if row.seq is not None else None) if row else None
    decision, pending = propose(cp, expected_basis=expected, point=point)
    if decision is not Advance.NEXT:
        return decision
    p = pending.last_point
    # Fixture rule: the first point at or above the target generates the named effect.
    if p.price >= E.price:
        intent = replace(E, price=p.price, original_share=Decimal(100) if terminal else E.original_share)
        claim = replace(CLAIM, intent=intent, evaluated_terms=row.terms, evidence=replace(EVIDENCE, covered_through=p.sequence,
                                                              effect_sequence=p.sequence))
        when = datetime(2026, 12, 12, tzinfo=timezone.utc) if terminal else None
        effect = stage_qualified_exit(s, scope=replace(SCOPE, accepted_terms=row.terms), intent=intent, claim=claim, closed_at=when,
                                      record_notice_intent=terminal)
        if effect.status is not Status.READY:
            return effect.status  # no checkpoint may outrun an unresolved effect
    s.execute(text('update native_checkpoint_fixture set seq=:seq,price=:price where id=1'),
              {'seq': p.sequence, 'price': p.price})
    return Advance.NEXT


def _submit(factory, p, **kwargs):
    with factory.begin() as s:
        return _step(s, p, **kwargs)


def _read(factory):
    with factory() as s:
        ck = s.execute(text('select original_cut,seq from native_checkpoint_fixture where id=1')).one_or_none()
        return ck, s.query(Recommendation).one().open_size_percent, s.query(RecommendationEvent).count()


def test_gap_restart_duplicate_conflict_and_revision(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    # Fresh connections force the test to rely on committed state, not process memory.
    state.kw['bind'].dispose()
    for n in (103, 104):
        assert _submit(state, _point(n)) is Advance.GAP
    assert _submit(state, _point(101, '110')) is Advance.DUPLICATE
    assert _submit(state, _point(101, '111')) is Advance.CONFLICT
    assert _submit(state, _point(102), expected=replace(BASIS, revision='stale')) is Advance.CONFLICT
    assert _submit(state, replace(_point(102), series=BASIS.series[:-1] + (5,))) is Advance.CONFLICT
    assert _read(state) == ((100, 101), 100, 0)
    assert _submit(state, _point(102)) is Advance.NEXT
    assert _submit(state, _point(102)) is Advance.DUPLICATE
    assert _submit(state, _point(101, '110')) is Advance.UNVERIFIED_HISTORY
    assert _submit(state, _point(103, '115')) is Advance.NEXT
    assert _submit(state, _point(104, '116')) is Advance.NEXT
    assert _read(state) == ((100, 104), 75, 1)


def test_checkpoint_and_writer_effect_rollback_and_retry_together(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    with state() as s:
        assert _step(s, _point(102)) is Advance.NEXT
        assert _read(state) == ((100, 101), 100, 0)
        s.rollback()
    assert _read(state) == ((100, 101), 100, 0)
    assert _submit(state, _point(102)) is Advance.NEXT
    assert _read(state) == ((100, 102), 75, 1)


def _stop_barrier_worker(url, pipe):
    engine = create_engine(url)
    try:
        with sessionmaker(bind=engine)() as session:
            result = _step(session, _point(102))
            pipe.send((result, session.query(RecommendationEvent).count()))
            pipe.recv()
    finally:
        engine.dispose()


def test_hard_worker_stop_cannot_commit_staged_checkpoint_or_effect(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    process_context = mp.get_context('spawn')
    observer, child_end = process_context.Pipe()
    p = process_context.Process(target=_stop_barrier_worker, args=(state.kw['bind'].url, child_end))
    p.start()
    child_end.close()
    try:
        assert observer.poll(8) and observer.recv() == (Advance.NEXT, 1)
        assert _read(state) == ((100, 101), 100, 0)
    finally:
        if p.is_alive():
            p.kill()
        p.join(8)
        observer.close()
    assert p.exitcode == -9
    assert _read(state) == ((100, 101), 100, 0)
    assert _submit(state, _point(102)) is Advance.NEXT
    assert _read(state) == ((100, 102), 75, 1)


def test_writer_rejection_prevents_checkpoint_advance(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    with state.begin() as session:
        session.query(Recommendation).one().entry = Decimal('99')
    assert _submit(state, _point(102)) is Status.REJECTED
    assert _read(state) == ((100, 101), 100, 0)


def test_missing_origin_and_range_cannot_become_checkpoints(state):
    assert _submit(state, {'first':99, 'last':101}) is Advance.CONFLICT
    assert _read(state) == ((100, None), 100, 0)
    with state.begin() as s:
        s.execute(text('delete from native_checkpoint_fixture'))
    assert _submit(state, _point(101)) is Advance.MISSING_ORIGIN
    assert _read(state) == (None, 100, 0)


def test_terminal_fields_event_intent_and_checkpoint_roll_back_together(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    with state() as s:
        assert _step(s, _point(102), terminal=True) is Advance.NEXT
        assert s.query(Recommendation).one().status is RecommendationStatusEnum.CLOSED
        assert s.query(RecommendationEvent).one().event_data['notice_intent']['state'] == 'AWAITING_ROUTING'
        assert _read(state) == ((100, 101), 100, 0)
        s.rollback()
    assert _read(state) == ((100, 101), 100, 0)
    with state() as s:
        assert s.query(Recommendation).one().status is RecommendationStatusEnum.ACTIVE
    assert _submit(state, _point(102), terminal=True) is Advance.NEXT
    assert _submit(state, _point(102), terminal=True) is Advance.DUPLICATE
    assert _read(state) == ((100, 102), 0, 1)
    with state() as s:
        row = s.query(Recommendation).one()
        assert row.status is RecommendationStatusEnum.CLOSED and row.exit_price == Decimal(120)
        assert s.query(RecommendationEvent).one().event_type == 'NATIVE_RESULT_FINAL_V5C'
        assert s.query(PublicationDelivery).count() == 0



def test_committed_target_edit_holds_old_evidence_and_checkpoint(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    with state.begin() as s:
        rec = s.query(Recommendation).with_for_update().one()
        rec.targets = [{'price': '125', 'close_percent': 25}]
    assert _submit(state, _point(102)) is Status.PENDING
    assert _read(state) == ((100, 101), 100, 0)


def test_terms_compare_observes_edit_committed_under_recommendation_lock(state):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    assert _submit(state, _point(101, '110')) is Advance.NEXT
    entered = Event()

    def consume():
        with state.begin() as s:
            s.execute(text("set local lock_timeout='5s'"))
            # The prepared checkpoint path locks its fixture row first. Report
            # entry into SELECT FOR UPDATE on the Recommendation itself.
            from sqlalchemy import event

            def before_cursor(conn, cursor, sql, parameters, context, many):
                statement = sql.lower()
                if 'from recommendations' in statement and 'for update' in statement:
                    entered.set()

            connection = s.connection()
            event.listen(connection, 'before_cursor_execute', before_cursor)
            try:
                return _step(s, _point(102))
            finally:
                event.remove(connection, 'before_cursor_execute', before_cursor)

    with ThreadPoolExecutor(1) as executor:
        with state.begin() as editing:
            row = editing.query(Recommendation).with_for_update().one()
            row.stop_loss = Decimal('95')
            future = executor.submit(consume)
            assert entered.wait(4)
            assert not future.done()
        assert future.result(6) is Status.PENDING
    assert _read(state) == ((100, 101), 100, 0)



def _edit_stop_and_increment_revision(s, price):
    s.execute(text('select id from native_checkpoint_fixture where id=1 for update')).one()
    s.query(Recommendation).with_for_update().one().stop_loss = Decimal(price)
    return s.scalar(text('update native_revision_fixture set revision=revision + 1 where id=1 returning revision'))


def _revision_snapshot(factory):
    with factory() as s:
        return (s.scalar(text('select revision from native_revision_fixture where id=1')),
                evaluation_terms_digest(s.query(Recommendation).one()))


def test_edit_then_restore_same_terms_has_distinct_durable_revision(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    before_rev, before_terms = _revision_snapshot(state)
    assert before_rev == 1
    with state.begin() as s:
        assert _edit_stop_and_increment_revision(s, '95') == 2
    with state.begin() as s:
        assert _edit_stop_and_increment_revision(s, '90') == 3
    # Discard connections. The tuple on reread is not an application-local counter.
    state.kw['bind'].dispose()
    assert _revision_snapshot(state) == (3, before_terms)
    assert _submit(state, _point(102), enforce_revision=True, claim_revision=before_rev) is Status.PENDING
    assert _submit(state, _point(102, '110'), enforce_revision=True, claim_revision=before_rev) is Status.PENDING
    assert _submit(state, _point(102), enforce_revision=True, claim_revision=3) is Status.PENDING
    assert _read(state) == ((100, 101), 100, 0)


def test_failed_edit_rolls_back_terms_and_revision_and_matching_effect_can_commit(state):
    assert _submit(state, _point(101, '110')) is Advance.NEXT
    before = _revision_snapshot(state)
    with state() as s:
        assert _edit_stop_and_increment_revision(s, '95') == 2
        assert _revision_snapshot(state) == before
        s.rollback()
    assert _revision_snapshot(state) == before
    assert _submit(state, _point(102, '110'), enforce_revision=True) is Status.PENDING
    assert _read(state) == ((100, 101), 100, 0)
    assert _submit(state, _point(102), enforce_revision=True, claim_revision=before[0]) is Advance.NEXT
    assert _read(state) == ((100, 102), 75, 1)


# Deliberately explicit inventory, separate from the candidate digest list.
REVISION_MUTATIONS = [
    ('asset', 'ETHUSDT'), ('market', 'Spot'), ('side', 'SHORT'), ('entry', Decimal('101')),
    ('order_type', 'MARKET'), ('stop_loss', Decimal('95')),
    ('targets', [{'price': '125', 'close_percent': 25}]), ('exit_strategy', 'never-close-fixture'),
    ('leverage_x', 2), ('entry_activation_price', Decimal('101')), ('entry_activation_late', True),
    ('profit_stop_mode', 'TRAILING'), ('profit_stop_price', Decimal('109')),
    ('profit_stop_trailing_value', Decimal('2')), ('profit_stop_trailing_unit', 'percentage'),
    ('profit_stop_active', True), ('break_even_after_profit_pct', Decimal('3')),
    ('break_even_buffer', Decimal('1')),
]


@pytest.fixture
def projected_revisions(state):
    # Never modify the Recommendation model/table in this experiment. Copy its
    # synthetic row shape into a temp table and compare named columns in PG.
    fields = tuple(field for field, _ in REVISION_MUTATIONS)
    old = ','.join(f'old.{column}' for column in fields)
    new = ','.join(f'new.{column}' for column in fields)
    with state() as s:
        s.execute(text('create temp table revision_projection as select * from recommendations'))
        s.execute(text('alter table revision_projection add column evaluation_revision bigint not null default 1'))
        s.execute(text(f"""create function pg_temp.fixture_edit_revision() returns trigger language plpgsql as $$
            begin
                if row({old}) is distinct from row({new}) then
                    new.evaluation_revision := old.evaluation_revision + 1;
                else
                    new.evaluation_revision := old.evaluation_revision;
                end if;
                return new;
            end
        $$"""))
        s.execute(text('create trigger fixture_edit_revision before update on revision_projection '
                       'for each row execute function pg_temp.fixture_edit_revision()'))
        yield s
        s.rollback()


def test_revision_rule_tracks_all_terms_independently_and_ignores_bookkeeping(projected_revisions):
    from json import dumps
    s = projected_revisions
    for field, val in REVISION_MUTATIONS:
        with s.begin_nested() as sp:
            if field in ('order_type', 'exit_strategy'):
                # Changing one existing enum to another also exercises DB comparisons.
                args = s.execute(text(f"select unnest(enum_range(null::{ 'ordertypeenum' if field == 'order_type' else 'exitstrategyenum' }))::text")).scalars()
                current = s.scalar(text(f'select {field}::text from revision_projection'))
                val = next(v for v in args if v != current)
            elif field == 'targets':
                val = dumps(val)
            assert s.scalar(text(f'update revision_projection set {field}=:value returning evaluation_revision'),
                            {'value': val}) == 2, field
            assert s.scalar(text(f'update revision_projection set {field}={field} returning evaluation_revision')) == 2
            sp.rollback()
        assert s.scalar(text('select evaluation_revision from revision_projection')) == 1
    assert s.scalar(text("update revision_projection set notes='fixture only',open_size_percent=75 "
                         'returning evaluation_revision')) == 1
    assert s.scalar(text('update revision_projection set stop_loss=95,entry=101 returning evaluation_revision')) == 2
    assert s.scalar(text('update revision_projection set stop_loss=90,entry=100 returning evaluation_revision')) == 3
