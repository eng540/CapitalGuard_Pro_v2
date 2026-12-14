"""Test-only database seam between verified synthetic context and a decision.

Neither the table, nor the trusted fixture origin, is a runtime interface.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import text

from tests.stage_b_typed_verifier import Point, Request, verify
from tests.test_native_stage_b_breakout_restart_context_20261212 import SERIES, _crosses
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


POINTS = (Point(SERIES, 101, Decimal(97), 1000), Point(SERIES, 102, Decimal(103), 1001))
REQUEST = Request(SERIES, 100, True, 100, 102, POINTS, checkpoint=101, eligible_at_ms=1000)


@pytest.fixture
def state(factory):
    with factory.begin() as s:
        s.execute(text('create table if not exists b_resume_fixture (identity text primary key, revision text, '
                       'original int, checkpoint int, point_price numeric, point_time bigint)'))
        s.execute(text('create table if not exists b_resume_effect (identity text, revision text, sequence int, '
                       'written_price numeric, primary key(identity,revision,sequence))'))
        s.execute(text('truncate b_resume_fixture,b_resume_effect'))
        s.execute(text("insert into b_resume_fixture values ('R','rev1',100,101,97,1000)"))
    return factory


def _apply(s, supplied, revision='rev1'):
    row = s.execute(text("select * from b_resume_fixture where identity='R' for update")).one()
    if revision != row.revision or supplied.original != row.original or supplied.series != SERIES:
        return 'HELD'
    verified = verify(replace(supplied, checkpoint=row.checkpoint))
    if verified is None or verified.predecessor is None:
        return 'HELD'
    former = verified.predecessor
    if (former.sequence, former.price, former.venue_ts_ms) != (row.checkpoint, row.point_price, row.point_time):
        return 'HELD'  # agree with the point already committed by the previous worker
    if not verified.points:
        return 'ALREADY_APPLIED'
    crossed = _crosses(verified, 'LONG')
    for sequence in crossed:
        s.execute(text("insert into b_resume_effect values ('R',:rev,:seq,100)"), {'rev':revision,'seq':sequence})
    new = verified.points[-1]
    s.execute(text("update b_resume_fixture set checkpoint=:seq,point_price=:price,point_time=:ts where identity='R'"),
              {'seq':new.sequence, 'price':new.price, 'ts':new.venue_ts_ms})
    return 'APPLIED'


def _read(factory):
    with factory() as s:
        return (tuple(s.execute(text('select original,checkpoint from b_resume_fixture')).one()),
                tuple(s.execute(text('select revision,sequence,written_price from b_resume_effect')).all()))


def test_staged_crossing_decision_rolls_back_with_its_resume_checkpoint(state):
    with state() as s:
        assert _apply(s, REQUEST) == 'APPLIED'
        assert _read(state) == ((100,101), ())
        s.rollback()
    assert _read(state) == ((100,101), ())
    with state.begin() as s:
        assert _apply(s, REQUEST) == 'APPLIED'
    with state.begin() as s:
        assert _apply(s, REQUEST) == 'ALREADY_APPLIED'
    assert _read(state) == ((100,102), (('rev1',102,Decimal(100)),))


def test_two_reconcilers_for_same_context_leave_one_durable_decision(state):
    start = Barrier(2)

    def submit():
        with state.begin() as s:
            s.execute(text("set local lock_timeout='6s'"))
            backend = s.scalar(text('select pg_backend_pid()'))
            start.wait(6)
            return backend, _apply(s, REQUEST)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        first,second = [f.result(10) for f in futures]
    assert first[0] != second[0] and {first[1],second[1]} == {'APPLIED','ALREADY_APPLIED'}
    assert _read(state) == ((100,102), (('rev1',102,Decimal(100)),))


@pytest.mark.parametrize('revision,changed', [
    ('rev2', REQUEST),
    ('rev1', replace(REQUEST, points=(replace(POINTS[0], price=Decimal(96)), POINTS[1]))),
    ('rev1', replace(REQUEST, points=(replace(POINTS[0], venue_ts_ms=1001), POINTS[1]))),
    ('rev1', replace(REQUEST, points=POINTS[1:])),
])
def test_wrong_bound_context_or_missing_prefix_cannot_write(state, revision, changed):
    with state.begin() as s:
        assert _apply(s, changed, revision) == 'HELD'
    assert _read(state) == ((100,101), ())
