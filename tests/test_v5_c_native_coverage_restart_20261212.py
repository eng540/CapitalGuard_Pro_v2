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


def _step(s, point, *, expected=BASIS, terminal=False, claim_revision=None, enforce_revision=False, share=None):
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
        original_share = share if share is not None else (Decimal(100) if terminal else E.original_share)
        intent = replace(E, key=f'fixture-terminal-{p.sequence}' if terminal else E.key,
                         price=p.price, original_share=original_share)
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


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,expected_revision', [
    ('manual-stop',2), ('engine-trailing-stop',2), ('engine-breakeven-stop',2), ('targets',2), ('pending-entry',2),
    ('fixed-protection',2), ('trailing-protection',2), ('cancel-protection',2), ('breakeven',2),
    ('notes',1), ('partial-derived-size',1), ('h2-activation',2), ('plain-activation',1),
    ('invalid-stop',1), ('rollback-stop',1),
])
async def test_real_editor_writes_fixture_revision_before_outbox_commit(state, monkeypatch, operation, expected_revision):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from capitalguard.application.services import lifecycle_service
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    with state.begin() as setup:
        row = setup.query(Recommendation).one()
        ref = row.id
        row.targets = [{"price":"130", "close_percent":100}]
        if operation in {'pending-entry','h2-activation','plain-activation'}:
            row.status = RecommendationStatusEnum.PENDING
        if operation == 'cancel-protection':
            row.profit_stop_active = True
            row.profit_stop_mode = 'FIXED'
            row.profit_stop_price = Decimal('103')

    seen = []
    with state.kw['bind'].connect() as connection:
        # Shadow by name on this isolated connection only. ORM SQL remains
        # unchanged, and the real fixture table does not acquire a new column.
        connection.execute(text('create temp table recommendations as select * from public.recommendations'))
        connection.execute(text('alter table recommendations add evaluation_revision bigint not null default 1'))
        fields = tuple(field for field, _ in REVISION_MUTATIONS)
        old = ','.join(f'old.{column}' for column in fields)
        new = ','.join(f'new.{column}' for column in fields)
        connection.execute(text(f"""create function pg_temp.revise_editor_fixture() returns trigger language plpgsql as $$
            begin
              new.evaluation_revision := old.evaluation_revision +
                   case when row({old}) is distinct from row({new}) then 1 else 0 end;
              return new;
            end
        $$"""))
        connection.execute(text('create trigger fixture_revision before update on pg_temp.recommendations '
                                'for each row execute function pg_temp.revise_editor_fixture()'))
        connection.commit()
        try:
            with sessionmaker(bind=connection, expire_on_commit=False)() as editable:
                # This is a real notify_reply outbox path and its own commit,
                # but the outbox callback only reads state in this fixture.
                def inspect_before_first_commit(db, *args, **kwargs):
                    pinned = db.execute(text('select evaluation_revision, notes, open_size_percent, status '
                                             'from pg_temp.recommendations')).one()
                    assert pinned.evaluation_revision == (2 if operation == 'rollback-stop' else expected_revision)
                    seen.append(pinned)
                    if operation == 'rollback-stop':
                        raise RuntimeError('fixture outbox refused before commit')

                async def inspect_after_first_commit(db, *args, **kwargs):
                    assert len(seen) == 1
                    assert db.scalar(text('select evaluation_revision from pg_temp.recommendations')) == expected_revision

                life = lifecycle_service.LifecycleService(RecommendationRepository(), Mock(),
                            outbox_service=SimpleNamespace(enqueue_operation=inspect_before_first_commit))
                monkeypatch.setattr(life, '_commit_and_dispatch', inspect_after_first_commit)
                monkeypatch.setattr(life, '_sync_tracked_trades_from_recommendation', AsyncMock())
                monkeypatch.setattr(life, '_fetch_breakeven_price', AsyncMock(return_value=Decimal(110)))

                @contextmanager
                def fixture_scope():
                    yield editable

                monkeypatch.setattr(lifecycle_service, 'session_scope', fixture_scope)
                if operation == 'invalid-stop':
                    with pytest.raises(ValueError, match='Invalid SL'):
                        await life.update_sl_for_user_async(ref, None, Decimal(115), editable)
                    assert not seen
                    assert editable.scalar(text('select evaluation_revision from pg_temp.recommendations')) == 1
                    return
                if operation == 'rollback-stop':
                    with pytest.raises(RuntimeError, match='fixture outbox refused'):
                        await life.update_sl_for_user_async(ref, None, Decimal(95), editable)
                    editable.rollback()
                    assert len(seen) == 1
                    rolled = editable.execute(text('select evaluation_revision,stop_loss from pg_temp.recommendations')).one()
                    assert rolled == (1, Decimal(90))
                    return
                if operation in {'manual-stop', 'engine-trailing-stop', 'engine-breakeven-stop'}:
                    mode = {'engine-trailing-stop': 'TRAILING', 'engine-breakeven-stop': 'BREAK_EVEN'}.get(operation)
                    await life.update_sl_for_user_async(ref, None, Decimal(95 if mode is None else 105), editable,
                                                       engine_mode=mode)
                elif operation == 'targets':
                    await life.update_targets_for_user_async(ref, None, [{'price':'120', 'close_percent':25}], editable)
                elif operation in {'pending-entry','notes'}:
                    await life.update_entry_and_notes_async(ref, None, Decimal(101) if operation == 'pending-entry' else None,
                                                       'fixture notes' if operation == 'notes' else None, editable)
                elif operation in {'fixed-protection','trailing-protection','cancel-protection'}:
                    await life.set_exit_strategy_async(ref, None,
                         {'fixed-protection':'FIXED','trailing-protection':'TRAILING','cancel-protection':'NONE'}[operation],
                         price=Decimal(103) if operation == 'fixed-protection' else None,
                         trailing_value=Decimal(2) if operation == 'trailing-protection' else None,
                         trailing_unit='percentage' if operation == 'trailing-protection' else None,
                         active=operation != 'cancel-protection', session=editable)
                elif operation == 'breakeven':
                    await life.move_sl_to_breakeven_async(ref, editable)
                elif operation == 'partial-derived-size':
                    await life.partial_close_async(ref, None, Decimal(25), Decimal(110), editable)
                else:
                    price = Decimal(103) if operation == 'h2-activation' else None
                    await life.process_activation_event(ref, activation_price=price)
                assert len(seen) == 1
                persisted = editable.execute(text('select evaluation_revision, notes, open_size_percent, status '
                                                  'from pg_temp.recommendations')).one()
                assert persisted == seen[0]
                if operation == 'notes':
                    assert persisted.notes == 'fixture notes'
                if operation == 'partial-derived-size':
                    assert persisted.open_size_percent == 75
                if operation.endswith('activation'):
                    assert persisted.status == RecommendationStatusEnum.ACTIVE.name
        finally:
            connection.rollback()
            connection.execute(text('drop table pg_temp.recommendations'))
            connection.execute(text('drop function pg_temp.revise_editor_fixture()'))
            connection.commit()


def test_terminal_remainder_after_partial_is_weighted_and_retried_atomically(state):
    revision = dict(enforce_revision=True, claim_revision=1)
    assert _submit(state, _point(101), **revision) is Advance.NEXT  # +20% on 25% of original size
    assert _read(state) == ((100, 101), 75, 1)
    # The source point would qualify under the fixture rule; only its share is wrong.
    assert _submit(state, _point(102, '130'), terminal=True, share=Decimal(74), **revision) is Status.REJECTED
    assert _read(state) == ((100, 101), 75, 1)
    with state() as s:
        assert _step(s, _point(102, '130'), terminal=True, share=Decimal(75), **revision) is Advance.NEXT
        assert _read(state) == ((100, 101), 75, 1)
        s.rollback()
    assert _read(state) == ((100, 101), 75, 1)
    assert _submit(state, _point(102, '130'), terminal=True, share=Decimal(75), **revision) is Advance.NEXT
    assert _submit(state, _point(102, '130'), terminal=True, share=Decimal(75), **revision) is Advance.DUPLICATE
    assert _read(state) == ((100, 102), 0, 2)
    with state() as s:
        partial, final = s.query(RecommendationEvent).order_by(RecommendationEvent.id).all()
        assert Decimal(partial.event_data['weighted_contribution_pct']) == Decimal(5)
        assert Decimal(final.event_data['weighted_contribution_pct']) == Decimal('22.5')
        assert Decimal(final.event_data['weighted_closed_original_size_return_pct']) == Decimal('27.5')
        assert final.event_data['notice_intent']['state'] == 'AWAITING_ROUTING'
        assert s.query(PublicationDelivery).count() == 0
