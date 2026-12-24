"""Candidate contract through CreationService, AlertService, and LifecycleService."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import AsyncMock, patch
import asyncio

import pytest
from sqlalchemy import text

from capitalguard.application.services import alert_service, creation_service
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.creation_service import CreationService, RecommendationValidationError
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.application.services.native_stage_b_input import admit_stage_b_trade_interval, parse_stage_b_trade
from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
)
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    PublishedMessage, PublicationDelivery, Recommendation, RecommendationStatusEnum, UserTrade, UserTradeEvent,
    UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


def _run_stage(life, session, rid, **kwargs):
    return asyncio.run(life.stage_native_stage_b(session, rid, **kwargs))


def _accept(factory, side='LONG', enabled=True, targets=None, *, paper=False):
    class FixtureDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 13, 17, 15, 30, 123000, tzinfo=timezone.utc).astimezone(tz)
    repo = RecommendationRepository()
    service = CreationService(repo, None, None, None)
    service.native_stage_b_acceptance_enabled = enabled
    service.native_spot_sequence_only = paper
    service.native_spot_paper_analyst = 3696045 if paper else None
    with factory.begin() as session:
        user = UserRepository(session).find_or_create(telegram_id=3696045, first_name='Fixture')
        user.user_type = UserType.ANALYST
        user.is_active = True
        session.flush()
        with patch.object(creation_service, 'datetime', FixtureDatetime):
            entity, report = asyncio.run(persist_reviewed_fixture(service,
                str(user.telegram_user_id), session, order_type='BREAKOUT', asset='BTCUSDT', market='Spot' if side == 'LONG' else 'Futures', side=side,
                entry='100', stop_loss='90' if side == 'LONG' else '110',
                targets=targets or [{'price': '120' if side == 'LONG' else '80', 'close_percent': 100}],
            ))
        assert report['success'] == []
        return entity.id


def _fixture(factory, rec_id, side, observed):
    with factory() as session:
        rec = session.get(Recommendation, rec_id)
        assert rec.native_order_kind in ('BREAKOUT', 'LIMIT')
        t = 1797182130123
        rev = rec.native_acceptance_revision
        source = 'binance-spot-individual-trade' if rec.market == 'Spot' else 'binance-um-individual-trade'
        series = StageBSeries(source, rec.market, rec.asset, 'TRADE', 1)
    start = '97' if side == 'LONG' else '103'
    rows = tuple(dict(kind='INDIVIDUAL_TRADE', source=series.source, market=series.market, symbol=series.symbol,
                      id=str(seq), venue_time=str(t+offset), time_unit='ms', price=price)
                 for seq, price, offset in ((10, start, -1), (11, start, 0), (12, observed, 1)))
    prior = parse_stage_b_trade(series=series, row=rows[0])
    points = admit_stage_b_trade_interval(series=series, eligible_at_ms=t, after=10, through=12, rows=rows[1:])
    assert prior is not None and points is not None
    return StageBStoredAcceptance(rev, t, series, StageBEligibilityBoundary(prior, points[0])), \
        StageBRecoveryWindow(rev, t, series, 12), points


def _events(factory, id):
    with factory() as session:
        row = session.get(Recommendation, id)
        return row.status, row.entry_activation_price, [e.event_data for e in row.events if e.event_type == 'ACTIVATED']


@pytest.mark.parametrize('side,observed,exact', [('LONG','100',True), ('LONG','103',False),
                                               ('SHORT','100',True), ('SHORT','97',False)])
def test_real_creation_and_core_evaluator_apply_native_entry_at_written_price(factory, monkeypatch, side, observed, exact):
    rid = _accept(factory, side)
    stored, window, points = _fixture(factory, rid, side, observed)
    life = LifecycleService(RecommendationRepository(), notifier=None)
    alerts = AlertService(life, None, life.repo, StrategyEngine(life))
    with factory() as session:
        assert life.repo.list_all_active_triggers_data(session) == []
        trigger = alerts.build_trigger_data_from_orm(life.repo.get(session, rid))
    assert trigger['native_acceptance_revision'] == stored.revision

    @contextmanager
    def db():
        with factory.begin() as session:
            yield session
    monkeypatch.setattr(alert_service, 'session_scope', db)
    assert asyncio.run(alerts.build_triggers_index()) is True
    assert alerts.active_triggers == {}
    async def evaluate():
        return await alerts._evaluate_core_triggers(trigger, Decimal(999), Decimal(1))
    assert asyncio.run(evaluate()) == []  # OHLC cannot choose a new policy action.
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    alerts.native_stage_b_evidence_owner = type('Owner', (), {'recover': AsyncMock()})()
    owner = alerts.native_stage_b_evidence_owner.recover
    for evidence in ((rid+1, stored, window, points), (rid, stored, window, points[1:]),
                     (rid, stored, replace(window, through=13), points)):
        owner.return_value = evidence
        assert asyncio.run(evaluate()) == []
        assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    owner.return_value = (rid, stored, window, points)
    asyncio.run(evaluate())
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    user_id = trigger['user_db_id']
    service = CreationService(life.repo, None, None, None)
    service.alert_service = alerts
    service._notify_user_trade_update = AsyncMock()
    announce = AsyncMock(side_effect=RuntimeError('fixture handoff failure'))
    monkeypatch.setattr(creation_service, 'session_scope', db)
    monkeypatch.setattr(creation_service, '_publish_symbol_event', announce)
    alerts.add_trigger_data = AsyncMock()
    assert asyncio.run(service._activate_once(rid, user_id)) is False
    assert asyncio.run(alerts.build_triggers_index()) is True
    assert alerts.active_triggers == {}
    asyncio.run(evaluate())
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    announce.side_effect = None
    assert asyncio.run(service._activate_once(rid, user_id)) is True
    asyncio.run(evaluate())
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    asyncio.run(evaluate()); asyncio.run(evaluate())
    status, h2, events = _events(factory, rid)
    assert status == RecommendationStatusEnum.ACTIVE and h2 is None and len(events) == 1
    assert Decimal(events[0]['contract_price']) == Decimal(100)
    assert Decimal(events[0]['observation_price']) == Decimal(observed)
    assert events[0]['exact_touch'] is exact and events[0]['verified_through'] == 12


def test_candidate_is_not_enabled_without_approved_owner(factory):
    with pytest.raises(RecommendationValidationError, match='evidence is unavailable'):
        _accept(factory, enabled=False)


def test_single_native_writer_commits_status_and_evidence_once_after_rollback(factory):
    rid = _accept(factory)
    stored, window, points = _fixture(factory, rid, 'LONG', '103')
    life = LifecycleService(RecommendationRepository(), notifier=None)
    # The separate native evaluator tests execute the actual follow-up. Here only the writer is under test.
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    def stage(session):
        return _run_stage(life, session, rid, revision=stored.revision, evidence_item_id=rid,
                                                     stored=stored, window=window, points=points)
    with factory.begin() as session:
        assert not stage(session)  # Commit the original cut, with no effect.
    with factory() as session:
        assert stage(session)
        session.rollback()
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    gate = Barrier(2)
    def apply():
        with factory.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
            gate.wait(5)
            return stage(session)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(apply) for _ in range(2)]
        assert sorted(task.result(8) for task in tasks) == [False, True]
    status, h2, events = _events(factory, rid)
    assert status == RecommendationStatusEnum.ACTIVE and h2 is None and len(events) == 1


def test_native_entry_checkpoints_only_consumed_point_not_unprocessed_horizon(factory):
    rid = _accept(factory)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    stored, window, points = _fixture(factory, rid, 'LONG', '103')
    later = replace(points[-1], sequence=13, venue_ts_ms=points[-1].venue_ts_ms + 1, price=Decimal(119))
    args = dict(revision=stored.revision, evidence_item_id=rid, stored=stored,
                window=replace(window, through=13), points=points + (later,))
    repo = RecommendationRepository()
    with factory.begin() as session:
        assert not _run_stage(LifecycleService(repo, None), session, rid, **args)
    with factory() as session:
        assert _run_stage(LifecycleService(repo, None), session, rid, **args)
        session.rollback()
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress['checkpoint'] is None
    with factory.begin() as session:
        assert _run_stage(LifecycleService(repo, None), session, rid, **args)
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        saved = row.native_entry_progress
        assert saved['cut']['recommendation_id'] == rid and saved['verified_through'] == 13
        assert saved['checkpoint'] == {'sequence': 12, 'venue_ts_ms': points[-1].venue_ts_ms, 'price': '103'}
        assert saved['cut']['first_eligible']['sequence'] == 11 and saved['cut']['revision'] == stored.revision
        assert not _run_stage(LifecycleService(repo, None), session, rid, **args)
        assert row.native_entry_progress == saved
    assert len(_events(factory, rid)[2]) == 1


def test_mid_bucket_acceptance_never_skips_or_actuates_ambiguous_point(factory):
    rid = _accept(factory)
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.is_shadow = False
        row.native_eligible_at = row.native_eligible_at.replace(microsecond=123456)
    stored, window, (first, end) = _fixture(factory, rid, 'LONG', '103')
    life = LifecycleService(RecommendationRepository(), notifier=None)

    def stage(session, accepted, horizon, batch):
        return _run_stage(life, session, rid, revision=stored.revision,
                                                     evidence_item_id=rid, stored=accepted,
                                                     window=horizon, points=batch)

    # Flooring would let this exact touch at the acceptance bucket activate.
    touch = replace(first, price=Decimal(100))
    with factory.begin() as session:
        assert not stage(session, replace(stored, original=replace(stored.original, first_eligible=touch)),
                         window, (touch, end))
    # Ceiling alone would let the same uncertain touch be silently skipped.
    after_ms = stored.eligible_at_ms + 1
    horizon = replace(window, eligible_at_ms=after_ms)
    with factory.begin() as session:
        assert not stage(session, replace(stored, eligible_at_ms=after_ms,
                                         original=StageBEligibilityBoundary(touch, end)), horizon, (end,))
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    # Adjacent venue observations on either side with no intervening bucket are orderable.
    ordered = replace(first, venue_ts_ms=after_ms)
    with factory.begin() as session:
        accepted = replace(stored, eligible_at_ms=after_ms,
                           original=replace(stored.original, first_eligible=ordered))
        assert not stage(session, accepted, horizon, (ordered, end))
    with factory.begin() as session:
        assert stage(session, accepted, horizon, (ordered, end))


def test_persisted_bound_reloads_after_restart_and_rejects_replacement(factory):
    rid = _accept(factory)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    cut, horizon, (first, second) = _fixture(factory, rid, 'LONG', '103')

    def apply(session, stored=cut, window=horizon, batch=(first, second)):
        return _run_stage(LifecycleService(RecommendationRepository(), notifier=None), session, rid, revision=cut.revision, evidence_item_id=rid, stored=stored, window=window, points=batch)

    with factory() as session:
        assert not apply(session)
        session.flush()
        assert not apply(session)  # A flushed bind is not yet a committed bind.
        session.rollback()
    with factory() as stale:
        preloaded = stale.get(Recommendation, rid)
        assert preloaded.native_entry_progress is None
        with factory.begin() as winner:
            assert not apply(winner)
            winner.flush()
            assert not apply(winner)
        assert preloaded.native_entry_progress is None
        # A conflicting first eligible observation must not replace the winning
        # immutable cut, even if this Session cached the unbound row beforehand.
        altered = replace(first, price=Decimal(100))
        assert not apply(stale, replace(cut, original=replace(cut.original, first_eligible=altered)),
                         horizon, (altered, second))
        assert preloaded.native_entry_progress['cut']['first_eligible']['price'] == '97'
        stale.commit()
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
    with factory() as session:
        saved = session.get(Recommendation, rid).native_entry_progress
    assert saved['bound_through'] == 12 and saved['checkpoint'] is None
    replacement = replace(first, price=Decimal(100))
    prior = replace(cut.original.prior, price=Decimal(96))
    other_series = replace(cut.series, generation=2)
    for stored, window, points in (
        (replace(cut, original=replace(cut.original, first_eligible=replacement)), horizon, (replacement, second)),
        (replace(cut, original=replace(cut.original, prior=prior)), horizon, (first, second)),
        (cut, replace(horizon, through=11), (first,)),
        (cut, horizon, (first, replace(second, price=Decimal(100)))),
        (replace(cut, series=other_series, original=StageBEligibilityBoundary(
            replace(cut.original.prior, series=other_series), replace(first, series=other_series))),
         replace(horizon, series=other_series), (replace(first, series=other_series), replace(second, series=other_series))),
    ):
        with factory.begin() as session:
            assert not apply(session, stored, window, points)
        assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])
        with factory() as session:
            assert session.get(Recommendation, rid).native_entry_progress == saved
    third = replace(second, sequence=13, price=Decimal(119))
    with factory.begin() as session:
        assert apply(session, window=replace(horizon, through=13), batch=(first, second, third))
    with factory.begin() as session:
        assert not apply(session, window=replace(horizon, through=13), batch=(first, second, third))
        progress = session.get(Recommendation, rid).native_entry_progress
        assert progress['cut'] == saved['cut'] and progress['bound_prefix_sha256'] == saved['bound_prefix_sha256']
        assert progress['checkpoint']['sequence'] == 12 and progress['verified_through'] == 13
    assert len(_events(factory, rid)[2]) == 1


@pytest.mark.parametrize('side,stop_price,first,second,expected', [
    ('LONG', '90', '89', '100', 'INVALIDATED'),
    ('SHORT', '110', '111', '100', 'INVALIDATED'),
    ('LONG', '90', '100', '89', 'ACTIVATED'),
    ('SHORT', '110', '100', '111', 'ACTIVATED'),
    ('LONG', '90', '89', '102', None),
])
def test_native_limit_requires_strictly_proven_stop_before_exact_entry(factory, side, stop_price, first, second, expected):
    rid = _accept(factory, side)
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        # An explicitly marked fixture, not a legacy LIMIT and not a new intake route.
        row.native_order_kind = 'LIMIT'
        row.is_shadow = False
        assert row.stop_loss == Decimal(stop_price)
    stored, window, (a, b) = _fixture(factory, rid, side, second)
    a = replace(a, price=Decimal(first))
    stored = replace(stored, original=replace(stored.original, first_eligible=a))
    life = LifecycleService(RecommendationRepository(), notifier=None)

    def stage(session, pts=(a, b)):
        return _run_stage(life, session, rid, revision=stored.revision,
                                                evidence_item_id=rid, stored=stored, window=window, points=pts)

    with factory.begin() as session:
        assert not stage(session, (b,))
        assert session.get(Recommendation, rid).native_entry_progress is None
        assert not stage(session)
    with factory() as session:
        assert stage(session) is (expected is not None)
        session.rollback()
    with factory.begin() as session:
        assert stage(session) is (expected is not None)
    with factory.begin() as session:
        if expected != 'ACTIVATED':
            assert not stage(session)
        row = session.get(Recommendation, rid)
        events = [e for e in row.events if e.event_type in ('ACTIVATED', 'INVALIDATED', 'FINAL_CLOSE')]
        assert [event.event_type for event in events] == ([expected] if expected is not None else [])
        assert row.exit_price is None
        if expected == 'INVALIDATED':
            assert row.status is RecommendationStatusEnum.CLOSED and row.activated_at is None
            assert events[0].event_data['later_entry_sequence'] == 12
        elif expected == 'ACTIVATED':
            assert row.status is RecommendationStatusEnum.ACTIVE and row.native_entry_progress['checkpoint']['sequence'] == 11
        else:
            assert row.status is RecommendationStatusEnum.PENDING and row.native_entry_progress['checkpoint'] is None


@pytest.mark.parametrize('side,target,second,through_stop,written_stop', [
    ('LONG', '120', '130', '88', '90'), ('SHORT', '80', '70', '112', '110'),
])
def test_native_exit_restart_is_atomic_with_follower_and_outbox(factory, side, target, second, through_stop, written_stop):
    rid = _accept(factory, side, targets=[{'price': target, 'close_percent': 35},
                                         {'price': second, 'close_percent': 65}])
    repo = RecommendationRepository()
    stored, entry_window, points = _fixture(factory, rid, side, '100')
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.is_shadow = False
        session.add(PublishedMessage(recommendation_id=rid, telegram_channel_id=-1006543210, telegram_message_id=43))
        follower = UserTrade(user_id=row.analyst_id, source_recommendation_id=rid, source_type='TRACKED_RECOMMENDATION',
                             asset=row.asset, market=row.market, side=side, entry=row.entry, stop_loss=row.stop_loss,
                             targets=row.targets, status=UserTradeStatusEnum.ACTIVATED,
                             activated_at=datetime(2026, 12, 13, 17, 16, tzinfo=timezone.utc))
        session.add(follower)
        session.flush()
        fid = follower.id

    def stage(session, window=entry_window, pts=points, outbox=None):
        life = LifecycleService(repo, notifier=None, outbox_service=outbox or PublicationOutboxService(repo, None))
        return _run_stage(life, session, rid, revision=stored.revision,
                          evidence_item_id=rid, stored=stored, window=window, points=pts)

    with factory.begin() as session:
        assert not stage(session)
    with factory.begin() as session:
        assert stage(session)
    tp = replace(points[-1], sequence=13, price=Decimal(target))
    sl = replace(points[-1], sequence=14, price=Decimal(through_stop))
    later = replace(points[-1], sequence=15, price=Decimal(second))
    post = replace(entry_window, through=15)
    complete = points + (tp, sl, later)
    with factory.begin() as session:
        assert not stage(session, post, points + (sl, later))
        assert not stage(session, post, (points[0], replace(points[1], price=Decimal('100.01')), tp, sl, later))
    with factory() as session:
        assert stage(session, post, complete)
        session.flush()
        session.rollback()
    class BrokenSecondEnqueue(PublicationOutboxService):
        def enqueue_operation(self, session, recommendation_id, channel_ids, operation, event_key, payload=None):
            result = super().enqueue_operation(session, recommendation_id, channel_ids, operation, event_key, payload)
            if operation == 'CLOSE':
                raise RuntimeError('fixture failure after staging final close')
            return result

    with pytest.raises(RuntimeError, match='fixture failure after staging final close'):
        with factory.begin() as session:
            stage(session, post, complete, outbox=BrokenSecondEnqueue(repo, None))
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress['checkpoint']['sequence'] == 12
        assert session.get(UserTrade, fid).open_size_percent == Decimal(100)
        assert session.query(PublicationDelivery).filter_by(recommendation_id=rid).count() == 0
    with factory.begin() as session:
        assert stage(session, post, complete)
    with factory.begin() as session:
        assert not stage(session, post, complete)
        row = session.get(Recommendation, rid)
        assert row.status is RecommendationStatusEnum.CLOSED and row.exit_price == Decimal(written_stop)
        assert row.native_entry_progress['checkpoint']['sequence'] == 14
        assert row.native_entry_progress['verified_through'] == 15
        evidence = {e.event_type: e.event_data for e in row.events if e.event_type != 'CREATED_PENDING'}
        assert set(evidence) == {'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE'}
        assert evidence['PARTIAL']['lifecycle_close_percent'] == 35
        # Stage-1 F-19: a partial ledger is EXITS_INCOMPLETE, never weighted;
        # its labeled last exit is the target return (35% of it was the old
        # weighted contribution, 7, which must no longer be stored as such).
        assert evidence['PARTIAL']['result_basis'] == 'EXITS_INCOMPLETE'
        assert 'weighted_price_return_pct' not in evidence['PARTIAL']
        assert Decimal(evidence['PARTIAL']['last_exit_price_return_pct']) == Decimal('20')
        assert Decimal(evidence['FINAL_CLOSE']['weighted_price_return_pct']) == Decimal('0.5')
        assert Decimal(evidence['FINAL_CLOSE']['last_exit_price_return_pct']) == Decimal('-10')
        assert Decimal(evidence['FINAL_CLOSE']['remaining_close_percent']) == 65
        assert evidence['TP1_HIT']['sequence'] == 13 and evidence['FINAL_CLOSE']['sequence'] == 14
        follow = session.get(UserTrade, fid)
        assert follow.close_price == Decimal(written_stop)
        assert follow.pnl_basis == 'WEIGHTED_EXITS' and follow.pnl_percentage == Decimal('0.5000')
        assert [e.event_type for e in session.query(UserTradeEvent).filter_by(user_trade_id=fid).order_by(UserTradeEvent.id)] == [
            'SOURCE_PARTIAL', 'SOURCE_CLOSED',
        ]
        assert sorted(d.operation for d in session.query(PublicationDelivery).filter_by(recommendation_id=rid)) == ['CLOSE', 'REPLY']


@pytest.mark.parametrize('side,targets,expected_weighted,expected_last', [
    ('LONG', ('120', '130'), '26.5000', '30.0000'),
    ('SHORT', ('80', '65'), '29.7500', '35.0000'),
])
@pytest.mark.parametrize('restart_after_partial', [False, True])
def test_native_terminal_target_allocates_remaining_share_once(factory, side, targets, expected_weighted, expected_last, restart_after_partial):
    rid = _accept(factory, side, targets=[{'price': targets[0], 'close_percent': 35},
                                         {'price': targets[1], 'close_percent': 65}])
    stored, window, points = _fixture(factory, rid, side, '100')
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.is_shadow = False
        follower = UserTrade(user_id=row.analyst_id, source_recommendation_id=rid, source_type='TRACKED_RECOMMENDATION',
                             asset=row.asset, market=row.market, side=side, entry=row.entry, stop_loss=row.stop_loss,
                             targets=row.targets, status=UserTradeStatusEnum.ACTIVATED,
                             activated_at=datetime(2026, 12, 13, 17, 16, tzinfo=timezone.utc))
        session.add(follower)
        session.flush()
        fid = follower.id

    def stage(session, through=window, batch=points):
        life = LifecycleService(RecommendationRepository(), notifier=None)
        return _run_stage(life, session, rid, revision=stored.revision, evidence_item_id=rid,
                          stored=stored, window=through, points=batch)

    with factory.begin() as session:
        assert not stage(session)
    with factory.begin() as session:
        assert stage(session)
    first = replace(points[-1], sequence=13, price=Decimal(targets[0]))
    final = replace(points[-1], sequence=14, price=Decimal(targets[1]))
    later = replace(points[-1], sequence=15, price=Decimal('88' if side == 'LONG' else '112'))
    complete = points + (first, final, later)
    through = replace(window, through=15)
    if restart_after_partial:
        with factory.begin() as session:
            assert stage(session, replace(window, through=13), points + (first,))
        with factory() as session:
            row = session.get(Recommendation, rid)
            assert row.open_size_percent == Decimal(65)
            assert row.native_entry_progress['checkpoint']['sequence'] == 13
    with factory() as session:
        assert stage(session, through, complete)
        session.flush()
        session.rollback()
    with factory.begin() as session:
        assert stage(session, through, complete)
    with factory.begin() as session:
        assert not stage(session, through, complete)
        row = session.get(Recommendation, rid)
        assert row.status is RecommendationStatusEnum.CLOSED and row.exit_price == Decimal(targets[1])
        assert row.native_entry_progress['checkpoint']['sequence'] == 14
        events = [e for e in row.events if e.event_type in ('TP1_HIT', 'TP2_HIT', 'PARTIAL', 'FINAL_CLOSE')]
        assert [e.event_type for e in sorted(events, key=lambda e: e.id)] == ['TP1_HIT', 'PARTIAL', 'TP2_HIT', 'FINAL_CLOSE']
        allocations = [e.event_data['lifecycle_close_percent'] for e in events if e.event_type == 'PARTIAL']
        allocations += [e.event_data['remaining_close_percent'] for e in events if e.event_type == 'FINAL_CLOSE']
        assert list(map(lambda v: Decimal(str(v)), allocations)) == [Decimal(35), Decimal(65)]
        final_event = next(e for e in events if e.event_type == 'FINAL_CLOSE')
        assert final_event.event_data['result_basis'] == 'WEIGHTED_EXITS'
        assert Decimal(final_event.event_data['weighted_price_return_pct']) == Decimal(expected_weighted)
        assert Decimal(final_event.event_data['last_exit_price_return_pct']) == Decimal(expected_last)
        follow = session.get(UserTrade, fid)
        assert follow.pnl_basis == 'WEIGHTED_EXITS'
        assert follow.pnl_percentage == Decimal(expected_weighted)
        assert follow.last_exit_pnl_percentage == Decimal(expected_last)
        assert [e.event_type for e in session.query(UserTradeEvent).filter_by(user_trade_id=fid).order_by(UserTradeEvent.id)] == [
            'SOURCE_PARTIAL', 'SOURCE_CLOSED',
        ]



@pytest.mark.parametrize('part,legacy,mismatch', [('35.123', False, False), ('35.125', False, False),
    ('35.120', True, False), ('35.123', False, 'recommendation'), ('35.123', False, 'follower'),
    ('35.123', False, 'missing'), ('35.123', False, 'late-full')])
def test_native_fractional_allocation_reloads_without_repricing(factory, part, legacy, mismatch):
    remaining = Decimal(100) - Decimal(part)
    # Creation now refuses a finer-than-stored share at preview, so a
    # fractional allocation can only be a legacy stored row: accept at
    # storable shares, then store the legacy finer targets directly.
    # The native reload/execution contract under test is unchanged.
    rid = _accept(factory, 'LONG', targets=[{'price': '120', 'close_percent': 35.12},
                                           {'price': '130', 'close_percent': 64.88}])
    with factory.begin() as session:
        session.get(Recommendation, rid).targets = [
            {'price': '120', 'close_percent': float(part)},
            {'price': '130', 'close_percent': float(remaining)}]
    stored, window, points = _fixture(factory, rid, 'LONG', '100')
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.is_shadow = False
        follower = UserTrade(user_id=row.analyst_id, source_recommendation_id=rid, source_type='TRACKED_RECOMMENDATION',
                             asset=row.asset, market=row.market, side='LONG', entry=row.entry, stop_loss=row.stop_loss,
                             targets=row.targets, status=UserTradeStatusEnum.ACTIVATED,
                             activated_at=datetime(2026, 12, 13, 17, 16, tzinfo=timezone.utc))
        session.add(follower)
        session.flush()
        fid = follower.id

    def stage(s, w=window, p=points):
        return _run_stage(LifecycleService(RecommendationRepository(), notifier=None), s, rid,
                          revision=stored.revision, evidence_item_id=rid, stored=stored, window=w, points=p)

    with factory.begin() as s:
        assert not stage(s)
    with factory.begin() as s:
        assert stage(s)
    tp = replace(points[-1], sequence=13, price=Decimal('120'))
    sl = replace(points[-1], sequence=14, price=Decimal('88'))
    with factory.begin() as s:
        assert stage(s, replace(window, through=13), points + (tp,))
    with factory.begin() as s:
        row, trade = s.get(Recommendation, rid), s.get(UserTrade, fid)
        assert row.open_size_percent == trade.open_size_percent == Decimal('64.88')
        if mismatch == 'recommendation':
            row.open_size_percent = Decimal('64.87')
        elif mismatch == 'follower':
            trade.open_size_percent = Decimal('64.87')
        if mismatch in ('missing', 'late-full'):
            s.delete(next(e for e in trade.events if e.event_type == 'SOURCE_PARTIAL'))
            if mismatch == 'late-full':
                trade.open_size_percent = Decimal(100)
        if legacy:
            rec_event = next(e for e in row.events if e.event_type == 'PARTIAL')
            follow_event = next(e for e in trade.events if e.event_type == 'SOURCE_PARTIAL')
            for event in (rec_event, follow_event):
                event.event_data = {k: v for k, v in event.event_data.items() if k != 'original_close_percent'}
    held = bool(mismatch and mismatch != 'late-full')
    with factory.begin() as s:
        assert stage(s, replace(window, through=14), points + (tp, sl)) is (not held)
    with factory() as s:
        row, trade = s.get(Recommendation, rid), s.get(UserTrade, fid)
        assert row.native_entry_progress['checkpoint']['sequence'] == (13 if held else 14)
        if held:
            assert row.status is RecommendationStatusEnum.ACTIVE and trade.status is UserTradeStatusEnum.ACTIVATED
            assert not any(e.event_type == 'FINAL_CLOSE' for e in row.events)
            assert not any(e.event_type == 'SOURCE_CLOSED' for e in trade.events)
        else:
            event = next(e for e in row.events if e.event_type == 'FINAL_CLOSE')
            expected = (Decimal(part) * Decimal('0.2') - remaining * Decimal('0.1')).quantize(Decimal('0.0001'))
            assert Decimal(event.event_data['remaining_close_percent']) == remaining
            assert Decimal(event.event_data['weighted_price_return_pct']) == expected
            assert trade.pnl_basis == 'WEIGHTED_EXITS'
            assert trade.pnl_percentage == (Decimal('-10.0000') if mismatch == 'late-full' else expected)


def test_native_identity_survives_projection_even_without_terminal_result(factory):
    from capitalguard.interfaces.telegram.ui_texts import calculate_real_pnl

    rid = _accept(factory)
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        row.status = RecommendationStatusEnum.CLOSED
        row.exit_price = Decimal(90)
    with factory() as session:
        repo = RecommendationRepository()
        row = repo.get(session, rid)
        entity = repo._to_entity(row)
        assert entity.native_order_kind == row.native_order_kind == 'BREAKOUT'
        assert entity.native_acceptance_revision == row.native_acceptance_revision
        assert calculate_real_pnl(entity)['total_pnl'] is None


@pytest.mark.parametrize('terminal_price,follower_entry,accepted', [
    ('100.00999999', '0.01', True),
    ('100.01000000', '0.01', False),  # only last exit exceeds Numeric(10,4)
    ('100.01000000', '0.00999980', False),  # weighted and last exit both exceed it
])
def test_existing_follower_decimal_columns_guard_native_terminal_batch(factory, terminal_price, follower_entry, accepted):
    from sqlalchemy import inspect

    rid = _accept(factory, targets=[{'price': '100.005', 'close_percent': 35},
                                    {'price': terminal_price, 'close_percent': 65}])
    stored, window, points = _fixture(factory, rid, 'LONG', '100')
    with factory.begin() as session:
        cols = {c['name']: c['type'] for c in inspect(session.get_bind()).get_columns('user_trades')}
        assert all((cols[k].precision, cols[k].scale) == (10, 4) for k in ('pnl_percentage', 'last_exit_pnl_percentage'))
        row = session.get(Recommendation, rid)
        row.is_shadow = False
        session.add(PublishedMessage(recommendation_id=rid, telegram_channel_id=-1006543210, telegram_message_id=43))
        follower = UserTrade(user_id=row.analyst_id, source_recommendation_id=rid, source_type='TRACKED_RECOMMENDATION',
                             asset=row.asset, market=row.market, side=row.side, entry=Decimal(follower_entry), stop_loss=row.stop_loss,
                             targets=row.targets, status=UserTradeStatusEnum.ACTIVATED,
                             activated_at=datetime(2026, 12, 13, 17, 16, tzinfo=timezone.utc))
        session.add(follower)
        session.flush()
        fid = follower.id

    def stage(session, horizon=window, batch=points):
        repo = RecommendationRepository()
        return _run_stage(LifecycleService(repo, notifier=None, outbox_service=PublicationOutboxService(repo, None)),
                          session, rid, revision=stored.revision, evidence_item_id=rid, stored=stored, window=horizon, points=batch)

    with factory.begin() as session:
        assert not stage(session)
    with factory.begin() as session:
        assert stage(session)
    first = replace(points[-1], sequence=13, price=Decimal('100.005'))
    last = replace(first, sequence=14, price=Decimal(terminal_price))
    with factory.begin() as session:
        assert stage(session, replace(window, through=14), points+(first,last)) is accepted
        assert session.execute(text('SELECT 1')).scalar() == 1  # no poisoned outer transaction
    with factory() as session:
        row = session.get(Recommendation, rid)
        follower = session.get(UserTrade, fid)
        operations = sorted(d.operation for d in session.query(PublicationDelivery).filter_by(recommendation_id=rid))
        assert operations == (['CLOSE', 'REPLY'] if accepted else [])
        if accepted:
            assert row.native_entry_progress['checkpoint']['sequence'] == 14
            assert follower.last_exit_pnl_percentage == Decimal('999999.9999')
            assert follower.pnl_percentage == Decimal('999982.4999')
        else:
            assert row.status is RecommendationStatusEnum.ACTIVE and row.open_size_percent == Decimal(100)
            assert row.native_entry_progress['checkpoint']['sequence'] == 12
            assert not any(e.event_type in ('TP1_HIT', 'PARTIAL', 'FINAL_CLOSE') for e in row.events)
            assert follower.status is UserTradeStatusEnum.ACTIVATED and follower.open_size_percent == Decimal(100)
            assert follower.pnl_percentage is None and not follower.events
