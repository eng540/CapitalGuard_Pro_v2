"""Design-only cutover: both fake writers understand the shared policy fence."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@pytest.fixture
def gate(factory):
    with factory.begin() as s:
        s.execute(text('create table if not exists cohort_fixture '
                       '(id int primary key, mode text not null, generation int not null)'))
        s.execute(text('create table if not exists cohort_effect_fixture '
                       '(id int primary key, kind text not null, generation int not null)'))
        s.execute(text('truncate cohort_fixture, cohort_effect_fixture'))
        s.execute(text("insert into cohort_fixture values (1,'LEGACY',1), (2,'LEGACY',1)"))
    return factory


def _lock(s, cohort_id):
    return s.execute(text('select mode,generation from cohort_fixture where id=:id for update'), {'id':cohort_id}).one()


def _write(s, *, cohort_id, writer, generation):
    active = _lock(s, cohort_id)
    if active != (writer, generation) or writer not in {'LEGACY', 'V5C'}:
        return False
    s.execute(text('insert into cohort_effect_fixture values (:id,:kind,:gen)'),
              {'id':cohort_id, 'kind':writer, 'gen':generation})
    return True


def _fence_transition(s, cohort_id, *, before, after):
    view = _lock(s, cohort_id)
    if view.mode != before or (before, after) not in {('LEGACY', 'DRAIN'), ('DRAIN', 'V5C'), ('V5C', 'DRAIN')}:
        return False
    s.execute(text('update cohort_fixture set mode=:m,generation=generation+1 where id=:id'), {'m':after,'id':cohort_id})
    return True


def test_waiting_legacy_writer_cannot_write_after_fenced_drain(gate):
    entered = Event()

    def waiting_legacy():
        with gate.begin() as s:
            s.execute(text("set local lock_timeout='5s'"))
            entered.set()
            return _write(s, cohort_id=1, writer='LEGACY', generation=1)

    with ThreadPoolExecutor(1) as ex:
        with gate.begin() as transition:
            assert _fence_transition(transition, 1, before='LEGACY', after='DRAIN')
            wait = ex.submit(waiting_legacy)
            assert entered.wait(4) and not wait.done()
        assert wait.result(6) is False
    with gate.begin() as s:
        assert not _write(s, cohort_id=1, writer='V5C', generation=3)  # admission not yet enabled
        assert _write(s, cohort_id=2, writer='LEGACY', generation=1)  # unaffected cohort
        assert _fence_transition(s, 1, before='DRAIN', after='V5C')
        assert not _write(s, cohort_id=1, writer='V5C', generation=2)
        assert _write(s, cohort_id=1, writer='V5C', generation=3)
        assert s.execute(text('select id,kind,generation from cohort_effect_fixture order by id')).all() == [
            (1,'V5C',3), (2,'LEGACY',1)]


def test_rollback_halts_v5c_without_legacy_takeover(gate):
    with gate.begin() as s:
        assert _fence_transition(s, 1, before='LEGACY', after='DRAIN')
        assert _fence_transition(s, 1, before='DRAIN', after='V5C')
        assert _write(s, cohort_id=1, writer='V5C', generation=3)
        assert not _fence_transition(s, 1, before='V5C', after='LEGACY')
        assert _fence_transition(s, 1, before='V5C', after='DRAIN')
        assert not _fence_transition(s, 1, before='DRAIN', after='LEGACY')
        assert not _write(s, cohort_id=1, writer='V5C', generation=3)
        assert not _write(s, cohort_id=1, writer='LEGACY', generation=4)
        assert s.execute(text('select id,kind,generation from cohort_effect_fixture')).all() == [(1,'V5C',3)]



def test_fence_rejects_a_worker_missing_the_execution_barrier(gate):
    # This identity check is the test fixture's admission mechanism, not a
    # claim an unmodified legacy binary obeys it. In release an external route
    # or DB permission must prevent unfenced writes before cohort admission.
    with gate.begin() as s:
        assert _fence_transition(s, 1, before='LEGACY', after='DRAIN')
        assert _fence_transition(s, 1, before='DRAIN', after='V5C')
        assert not _write(s, cohort_id=1, writer='UNKNOWN_BINARY', generation=3)
        assert s.scalar(text('select count(*) from cohort_effect_fixture')) == 0
