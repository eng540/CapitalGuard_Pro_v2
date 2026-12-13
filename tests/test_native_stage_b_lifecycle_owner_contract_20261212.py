"""Executable contract for a future LifecycleService seam. Test-only, no live caller."""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_native_stage_b_breakout_restart_context_20261212 import SERIES, _crosses
from tests.test_native_stage_b_persisted_resume_20261212 import REQUEST
from tests.stage_b_typed_verifier import EmptyInterval, Request, verify
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@dataclass(frozen=True)
class OwnerInput:
    recommendation_id: int
    revision: str
    accepted_kind: str
    source: Request
    accepted_price: Decimal
    effect_sequence: int
    observed_price: Decimal
    at: datetime


class OwnerContract:
    """Models the proposed owner seam using real ORM; never opens a session or handles notices."""

    def __init__(self, repository):
        self.repository = repository

    def stage(self, session, command: OwnerInput):
        row = self.repository.get_for_update(session, command.recommendation_id)
        if row is None or row.is_shadow or command.accepted_kind != 'BREAKOUT':
            return 'HELD'
        prior = session.execute(text(
            'select revision,kind,series_source,market,symbol,price_type,generation,eligible_at_ms,'
            'original_cut,committed_cut,checkpoint,point_price,point_time from b_owner_fixture where id=:id'
        ), {'id': row.id}).one_or_none()
        if (prior is None or (prior.revision, prior.kind, prior.original_cut) !=
                (command.revision, command.accepted_kind, command.source.original)
                or command.source.series != (prior.series_source, prior.market, prior.symbol,
                                             prior.price_type, prior.generation)
                or (row.market, row.asset) != (prior.market, prior.symbol)
                or type(command.source.eligible_at_ms) is not int
                or command.source.eligible_at_ms != prior.eligible_at_ms
                or (command.source.committed_cut is not None
                    and (type(command.source.committed_cut) is not int
                         or command.source.committed_cut != prior.committed_cut))
                or row.entry != command.accepted_price):
            return 'HELD'
        verified = verify(replace(command.source, checkpoint=prior.checkpoint, committed_cut=prior.committed_cut))
        if verified is None or verified.predecessor is None:
            return 'HELD'
        predecessor = verified.predecessor
        if (predecessor.sequence, predecessor.price, predecessor.venue_ts_ms) != (
                prior.checkpoint, prior.point_price, prior.point_time):
            return 'HELD'
        payload = {'revision':command.revision, 'kind':command.accepted_kind,
                   'sequence':command.effect_sequence, 'contract_price':str(command.accepted_price),
                   'observation_price':str(command.observed_price), 'time':command.at.isoformat()}
        events = [event for event in row.events if event.event_type == 'FIXTURE_B_ENTRY']
        if events:
            observed = [p for p in command.source.points if p.sequence == command.effect_sequence]
            return ('DUPLICATE' if len(events) == 1 and events[0].event_data == payload
                    and observed and observed[0].price == command.observed_price else 'HELD')
        if (row.status is not RecommendationStatusEnum.PENDING
                or _crosses(verified, row.side, eligible_at_ms=prior.eligible_at_ms) != (command.effect_sequence,)):
            return 'HELD'
        if verified.points[-1].sequence != command.effect_sequence or verified.points[-1].price != command.observed_price:
            return 'HELD'
        row.status = RecommendationStatusEnum.ACTIVE
        row.activated_at = command.at
        session.add(RecommendationEvent(recommendation_id=row.id, event_type='FIXTURE_B_ENTRY', event_data=payload))
        session.execute(text('update b_owner_fixture set checkpoint=:seq,point_price=:price,point_time=:at where id=:id'),
                        {'id':row.id,'seq':command.effect_sequence,
                         'price':verified.points[-1].price,'at':verified.points[-1].venue_ts_ms})
        return 'STAGED'


FUTURES_SERIES = ('binance-um-futures-aggtrade', 'Futures', 'BTCUSDT', 'TRADE', 1)


def _with_series(source, series):
    return replace(source, series=series, points=tuple(replace(p, series=series) for p in source.points))


@pytest.fixture
def owner_case(factory, request):
    series = getattr(request, 'param', SERIES)
    with factory.begin() as s:
        owner = UserRepository(s).find_or_create(telegram_id=3696011, first_name='Fixture')
        row = Recommendation(public_ref='FIXTURE-B-OWNER', analyst_id=owner.id, asset='BTCUSDT', side='LONG',
                             market=series[1], entry=100, stop_loss=90, targets=[],
                             status=RecommendationStatusEnum.PENDING)
        s.add(row); s.flush()
        s.execute(text('create table if not exists b_owner_fixture(id int primary key, revision text, kind text, '
                       'series_source text, market text, symbol text, price_type text, generation bigint, '
                       'eligible_at_ms bigint, original_cut bigint, committed_cut bigint, checkpoint bigint, '
                       'point_price numeric, point_time bigint)'))
        s.execute(text('truncate b_owner_fixture'))
        source = _with_series(REQUEST, series)
        s.execute(text("insert into b_owner_fixture values (:id,'rev1','BREAKOUT',:source,:market,:symbol,"
                       ':price_type,:generation,:eligible_at_ms,100,100,101,97,1000)'),
                  dict(zip(('source', 'market', 'symbol', 'price_type', 'generation'), series, strict=True),
                       id=row.id, eligible_at_ms=source.eligible_at_ms))
        command = OwnerInput(row.id,'rev1','BREAKOUT',source,Decimal(100),102,Decimal(103),
                             datetime(2026,12,12,12,tzinfo=timezone.utc))
    return factory, command


def _state(factory, command):
    with factory() as s:
        row = s.get(Recommendation, command.recommendation_id)
        return (row.status, row.entry_activation_price, row.entry_activation_late,
                s.scalar(text('select checkpoint from b_owner_fixture')), tuple(e.event_data for e in row.events))


@pytest.mark.parametrize('owner_case', [SERIES, FUTURES_SERIES], ids=['spot', 'futures'], indirect=True)
def test_lifecycle_owner_uses_caller_transaction_and_written_contract_price(owner_case, monkeypatch):
    from capitalguard.application.services import lifecycle_service

    factory, command = owner_case
    api = OwnerContract(RecommendationRepository())
    notifier = Mock(side_effect=AssertionError('owner stage has no dispatch'))
    monkeypatch.setattr(lifecycle_service.LifecycleService, 'notify_reply', notifier)
    pending = (RecommendationStatusEnum.PENDING, None, None, 101, ())
    with factory() as s:
        commit = Mock(side_effect=AssertionError('internal commit'))
        with monkeypatch.context() as m:
            m.setattr(s, 'commit', commit)
            assert api.stage(s, command) == 'STAGED'
        assert not commit.called and not notifier.called
        assert _state(factory, command) == pending
        s.rollback()
    assert _state(factory, command) == pending
    with factory.begin() as s:
        assert api.stage(s, command) == 'STAGED'
    with factory.begin() as s:
        assert api.stage(s, command) == 'DUPLICATE'
    status, h2_price, h2_late, checkpoint, events = _state(factory, command)
    assert (status,h2_price,h2_late,checkpoint) == (RecommendationStatusEnum.ACTIVE,None,None,102)
    assert len(events) == 1 and events[0]['contract_price'] == '100' and events[0]['observation_price'] == '103'


@pytest.mark.parametrize('changed', [dict(accepted_kind='STOP_MARKET'), dict(accepted_kind='MARKET'),
                                     dict(accepted_kind='LIMIT'), dict(accepted_kind=None), dict(revision='rev2'),
                                     dict(accepted_price=Decimal(103)), dict(observed_price=Decimal(104))])
def test_unsupported_type_or_unbound_terms_do_not_stage(owner_case, changed):
    factory, command = owner_case
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(s, replace(command, **changed)) == 'HELD'
    assert _state(factory,command) == (RecommendationStatusEnum.PENDING,None,None,101,())


@pytest.mark.parametrize('first_commits', [False, True])
def test_competing_owner_apply_rechecks_after_lock(owner_case, first_commits):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import event

    factory, command = owner_case
    api = OwnerContract(RecommendationRepository())
    waiting = Event()

    def second_writer():
        with factory.begin() as s:
            s.execute(text("set local lock_timeout='5s'"))
            conn = s.connection()

            def before_cursor(conn, cursor, statement, parameters, context, executemany):
                if 'for update' in statement.lower():
                    waiting.set()

            event.listen(conn, 'before_cursor_execute', before_cursor)
            try:
                return api.stage(s, command)
            finally:
                event.remove(conn, 'before_cursor_execute', before_cursor)

    with ThreadPoolExecutor(max_workers=1) as workers:
        with factory() as first:
            assert api.stage(first, command) == 'STAGED'
            first.flush()
            retry = workers.submit(second_writer)
            assert waiting.wait(3) and not retry.done()
            if first_commits:
                first.commit()
            else:
                first.rollback()
        assert retry.result(6) == ('DUPLICATE' if first_commits else 'STAGED')
    status, h2_price, h2_late, checkpoint, events = _state(factory, command)
    assert (status, h2_price, h2_late, checkpoint) == (RecommendationStatusEnum.ACTIVE, None, None, 102)
    assert len(events) == 1
    assert (events[0]['contract_price'], events[0]['observation_price']) == ('100', '103')


@pytest.mark.parametrize('patch', [dict(price=Decimal(96)), dict(venue_ts_ms=1001)])
def test_crossing_with_different_persisted_predecessor_does_not_activate(owner_case, patch):
    factory, command = owner_case
    old, new = command.source.points
    altered = replace(command, source=replace(command.source, points=(replace(old, **patch), new)))
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(s, altered) == 'HELD'
    assert _state(factory, command) == (RecommendationStatusEnum.PENDING, None, None, 101, ())


@pytest.mark.parametrize('series', [SERIES[:-1] + (2,), FUTURES_SERIES], ids=['generation', 'market'])
def test_complete_but_different_series_does_not_activate(owner_case, series):
    factory, command = owner_case
    source = _with_series(command.source, series)
    assert verify(source) is not None
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(s, replace(command, source=source)) == 'HELD'
    assert _state(factory, command) == (RecommendationStatusEnum.PENDING, None, None, 101, ())


@pytest.mark.parametrize('altered', [999, 1001, None], ids=['earlier', 'later', 'missing'])
def test_retry_cannot_replace_original_eligibility_time(owner_case, altered):
    factory, command = owner_case
    source = replace(command.source, eligible_at_ms=altered)
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(s, replace(command, source=source)) == 'HELD'
    assert _state(factory, command) == (RecommendationStatusEnum.PENDING, None, None, 101, ())


def test_retry_cannot_replace_committed_cut_with_a_new_certificate(owner_case):
    factory, command = owner_case
    with factory.begin() as s:
        s.execute(text('update b_owner_fixture set checkpoint=102,point_time=1001'))
    before, after = command.source.points
    before = replace(before, sequence=102, venue_ts_ms=1001)
    after = replace(after, sequence=103, venue_ts_ms=1002)
    certificate = EmptyInterval(SERIES, 100, 100, 101, True)
    source = replace(command.source, requested=101, through=103, certificate=certificate,
                     checkpoint=102, points=(before, after))
    proof = verify(source)
    assert proof is not None and proof.predecessor == before and _crosses(proof, 'LONG') == (103,)
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(
            s, replace(command, source=source, effect_sequence=103)
        ) == 'HELD'
    assert _state(factory, command) == (RecommendationStatusEnum.PENDING, None, None, 102, ())


def test_fixture_source_no_longer_matches_recommendation_market(owner_case):
    factory, command = owner_case
    with factory.begin() as s:
        s.get(Recommendation, command.recommendation_id).market = 'Futures'
    with factory.begin() as s:
        assert OwnerContract(RecommendationRepository()).stage(s, command) == 'HELD'
    assert _state(factory, command) == (RecommendationStatusEnum.PENDING, None, None, 101, ())
