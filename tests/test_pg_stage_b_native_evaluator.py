"""Candidate contract through CreationService, AlertService, and LifecycleService."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from threading import Barrier
from unittest.mock import AsyncMock
import asyncio

import pytest
from sqlalchemy import text

from capitalguard.application.services import alert_service, creation_service
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.creation_service import CreationService, RecommendationValidationError
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_recovery import (
    StageBEligibilityBoundary, StageBPoint, StageBRecoveryWindow, StageBSeries, StageBStoredAcceptance,
)
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


def _accept(factory, side='LONG', enabled=True):
    repo = RecommendationRepository()
    service = CreationService(repo, None, None, None)
    service.native_stage_b_acceptance_enabled = enabled
    with factory.begin() as session:
        user = UserRepository(session).find_or_create(telegram_id=3696045, first_name='Fixture')
        user.user_type = UserType.ANALYST
        session.flush()
        entity, report = asyncio.run(service.create_and_publish_recommendation_async(
            str(user.telegram_user_id), session, order_type='BREAKOUT', asset='BTCUSDT', market='Spot' if side == 'LONG' else 'Futures', side=side,
            entry='100', stop_loss='90' if side == 'LONG' else '110',
            targets=[{'price': '120' if side == 'LONG' else '80', 'close_percent': 100}],
        ))
        assert report['success'] == []
        return entity.id


def _fixture(factory, rec_id, side, observed):
    with factory() as session:
        rec = session.get(Recommendation, rec_id)
        assert rec.native_order_kind == 'BREAKOUT'
        t = int(rec.native_eligible_at.timestamp() * 1000)
        rev = rec.native_acceptance_revision
        series = StageBSeries('fixture', rec.market, rec.asset, 'TRADE', 1)
    start = '97' if side == 'LONG' else '103'
    prior, first, end = (StageBPoint(series, seq, Decimal(price), t+offset) for seq, price, offset in (
        (10, start, -1), (11, start, 0), (12, observed, 1),
    ))
    return StageBStoredAcceptance(rev, t, series, StageBEligibilityBoundary(prior, first)), \
        StageBRecoveryWindow(rev, t, series, 12), (first, end)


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
        return life.stage_native_breakout_activation(session, rid, revision=stored.revision, evidence_item_id=rid,
                                                     stored=stored, window=window, points=points)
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
    later = replace(points[-1], sequence=13, venue_ts_ms=points[-1].venue_ts_ms + 1, price=Decimal(120))
    args = dict(revision=stored.revision, evidence_item_id=rid, stored=stored,
                window=replace(window, through=13), points=points + (later,))
    repo = RecommendationRepository()
    with factory() as session:
        assert LifecycleService(repo, None).stage_native_breakout_activation(session, rid, **args)
        session.rollback()
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress is None
    with factory.begin() as session:
        assert LifecycleService(repo, None).stage_native_breakout_activation(session, rid, **args)
    with factory.begin() as session:
        row = session.get(Recommendation, rid)
        saved = row.native_entry_progress
        assert saved['recommendation_id'] == rid and saved['verified_through'] == 13
        assert saved['checkpoint'] == {'sequence': 12, 'venue_ts_ms': points[-1].venue_ts_ms, 'price': '103'}
        assert saved['first_eligible']['sequence'] == 11 and saved['revision'] == stored.revision
        assert not LifecycleService(repo, None).stage_native_breakout_activation(session, rid, **args)
        assert row.native_entry_progress == saved
    assert len(_events(factory, rid)[2]) == 1
