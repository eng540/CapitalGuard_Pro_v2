from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.recommendation_audit_evidence import (
    AMENDED, ELIGIBLE, effective_terms, reconstruct_initial_terms,
    stage_latch_release, stage_terms_amendment,
)
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept


def _setup(factory, marked):
    rid = _accept(factory, paper=True)
    with factory.begin() as s:
        rec = s.get(Recommendation, rid)
        rec.native_order_kind = None
        rec.status = RecommendationStatusEnum.PENDING
        rec.is_shadow = True
        rec.public_ref = f'REC-TEST-AUDIT-{rid}'
        created = next(e for e in rec.events if e.event_type == "CREATED_PENDING")
        created.event_data = {"entry": str(rec.entry), **({"recommendation_audit_schema": 1} if marked else {})}
    return rid


def _locked(s, rid):
    return s.query(Recommendation).filter_by(id=rid).with_for_update().one()


def test_latch_release_is_atomic_and_retries_do_not_rebase_it(factory):
    rid = _setup(factory, True)
    before = datetime.now(timezone.utc)
    with factory() as s:
        stage_latch_release(s, _locked(s, rid))
        s.flush()
        s.rollback()
    with factory.begin() as s:
        rec = _locked(s, rid)
        assert rec.is_shadow
        assert all(e.event_type != ELIGIBLE for e in rec.events)
        stage_latch_release(s, rec)
    with factory.begin() as s:
        rec = _locked(s, rid)
        stage_latch_release(s, rec)
        accepted, refusal = reconstruct_initial_terms(rec, rec.events)
        assert refusal is None
        assert before <= accepted[0] <= datetime.now(timezone.utc)
        assert accepted[1] == effective_terms(rec)
        assert len([e for e in rec.events if e.event_type == ELIGIBLE]) == 1


def test_legacy_handoff_never_backfills_initial_terms(factory):
    rid = _setup(factory, False)
    with factory.begin() as s:
        stage_latch_release(s, _locked(s, rid))
    with factory() as s:
        rec = s.get(Recommendation, rid)
        assert not rec.is_shadow
        assert reconstruct_initial_terms(rec, rec.events) == (None, 'ORIGINAL_BOUNDARY_AND_LEVELS_UNPROVEN')
        assert [e.event_type for e in rec.events] == ['CREATED_PENDING']


def test_versioned_amendment_retains_original_terms_and_does_not_erase_gap(factory):
    rid = _setup(factory, True)
    with factory.begin() as s:
        stage_latch_release(s, _locked(s, rid))
    with factory.begin() as s:
        rec = _locked(s, rid)
        before = effective_terms(rec)
        rec.stop_loss -= Decimal('1.0')
        stage_terms_amendment(s, rec, before, 'SL_UPDATED')
    with factory() as s:
        rec = s.get(Recommendation, rid)
        versions = sorted((e for e in rec.events if e.event_type in (ELIGIBLE, AMENDED)), key=lambda e: e.id)
        origin, changed = versions
        assert changed.event_data['previous_event_id'] == origin.id
        assert changed.event_data['revision'] == 2
        assert changed.event_data['previous_terms_match'] is True
        assert changed.event_data['terms'] == effective_terms(rec)
        assert origin.event_data['terms'] != changed.event_data['terms']
        assert reconstruct_initial_terms(rec, rec.events) == (None, 'UNRECONCILED_AMENDMENT_OR_LIFECYCLE_HISTORY')


def _close_fixture(factory, monkeypatch):
    from datetime import timedelta
    from unittest.mock import MagicMock
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.stale_recommendation_closure_service import StaleRecommendationClosureService
    from capitalguard.application.services.historical_market_replay_service import MarketCandle
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from capitalguard.infrastructure.market.binance_client import SPOT_KLINES

    monkeypatch.setattr(uow, '_session_factory', factory)
    rid = _setup(factory, True)
    start = datetime(2026, 12, 15, 3, tzinfo=timezone.utc)
    with factory.begin() as s:
        rec = _locked(s, rid)
        rec.native_acceptance_revision = None
        stage_latch_release(s, rec)
        s.flush()
        from capitalguard.infrastructure.db.models import RecommendationEvent
        origin = s.query(RecommendationEvent).filter_by(recommendation_id=rid, event_type=ELIGIBLE).one()
        origin.event_data = dict(origin.event_data, effective_at=start.isoformat())
    c0 = MarketCandle('BTCUSDT', 'Spot', start, Decimal(100), Decimal(101), Decimal(99), Decimal(100), Decimal(1), 'BINANCE_SPOT')
    c1 = MarketCandle('BTCUSDT', 'Spot', start + timedelta(minutes=1), Decimal(110), Decimal(122), Decimal(105), Decimal(122), Decimal(1), 'BINANCE_SPOT')
    lifecycle = LifecycleService(RecommendationRepository(), MagicMock())
    alert = AlertService.__new__(AlertService)
    alert.schedule_rebuild_index = MagicMock()
    lifecycle.alert_service = alert
    provider = MagicMock()
    provider.fetch.return_value = ([c0, c1], SPOT_KLINES)
    return rid, start + timedelta(minutes=2), StaleRecommendationClosureService(lifecycle, provider)


async def _status(factory, rid):
    with factory() as s:
        rec = s.get(Recommendation, rid)
        return rec.status, [e.event_type for e in sorted(rec.events, key=lambda e: e.id)]


def test_terminal_replay_is_atomic_and_restart_never_reopens(factory, monkeypatch):
    import asyncio
    fixture = _close_fixture(factory, monkeypatch)

    async def run():
        rid, end, svc = fixture
        result = await svc.close_one(rid, end=end)
        assert result['status'] == 'CLOSED', result
        status, events = await _status(factory, rid)
        assert status == RecommendationStatusEnum.CLOSED
        assert events == ['CREATED_PENDING', ELIGIBLE, 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE', 'VERIFIED_REPLAY_CLOSURE']
        again = type(svc)(svc.lifecycle, svc.provider)
        assert (await again.close_one(rid, end=end))['status'] == 'ALREADY_TERMINAL'
        assert (await _status(factory, rid))[1] == events

    asyncio.run(run())


def test_version_change_during_acquisition_refuses_without_effect(factory, monkeypatch):
    import asyncio
    fixture = _close_fixture(factory, monkeypatch)

    async def run():
        rid, end, svc = fixture
        prices = svc.provider.fetch.return_value

        def fetch(**_kw):
            with factory.begin() as s:
                rec = _locked(s, rid)
                before = effective_terms(rec)
                rec.stop_loss -= Decimal(1)
                stage_terms_amendment(s, rec, before, 'SL_UPDATED')
            return prices

        svc.provider.fetch.side_effect = fetch
        result = await svc.close_one(rid, end=end)
        assert result == {'status': 'REFUSED', 'reason': 'UNRECONCILED_AMENDMENT_OR_LIFECYCLE_HISTORY'}
        assert await _status(factory, rid) == (RecommendationStatusEnum.PENDING, ['CREATED_PENDING', ELIGIBLE, AMENDED])

    asyncio.run(run())


def test_unknown_ack_reconciles_committed_close_without_a_retry(factory, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from capitalguard.infrastructure.db import uow

    rid, end, svc = _close_fixture(factory, monkeypatch)
    original = uow.independent_write_session

    @contextmanager
    def ack_lost():
        with original() as s:
            yield s
        raise ConnectionError('simulated lost acknowledgement after commit')

    monkeypatch.setattr(uow, 'independent_write_session', ack_lost)
    result = asyncio.run(svc.close_one(rid, end=end))
    assert result['status'] == 'CLOSED_COMMIT_RECONCILED', result
    assert asyncio.run(svc.close_one(rid, end=end))['status'] == 'ALREADY_TERMINAL'
    assert asyncio.run(_status(factory, rid))[1].count('VERIFIED_REPLAY_CLOSURE') == 1
    assert svc.provider.fetch.call_count == 1


def test_transaction_failure_rolls_back_entire_plan(factory, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from capitalguard.infrastructure.db import uow

    rid, end, svc = _close_fixture(factory, monkeypatch)
    original = uow.independent_write_session

    @contextmanager
    def rollback_before_commit():
        with original() as s:
            yield s
            s.flush()
            raise ConnectionError('simulated interruption before DB accepts commit')

    monkeypatch.setattr(uow, 'independent_write_session', rollback_before_commit)
    result = asyncio.run(svc.close_one(rid, end=end))
    assert result['status'] == 'COMMIT_UNCONFIRMED', result
    assert asyncio.run(_status(factory, rid)) == (RecommendationStatusEnum.PENDING, ['CREATED_PENDING', ELIGIBLE])
    assert svc.provider.fetch.call_count == 1
    svc.lifecycle.alert_service.schedule_rebuild_index.assert_not_called()


def test_follower_effects_and_durable_notices_commit_before_any_send(factory, monkeypatch):
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import (PublicationDelivery, RecommendationChannelRef,
                                                       UserTrade, UserTradeStatusEnum)
    from capitalguard.infrastructure.db.repository import UserRepository

    rid, end, svc = _close_fixture(factory, monkeypatch)
    svc.lifecycle.notifier.send_private_text = AsyncMock(return_value=(123, 11))
    svc.lifecycle.outbox_service = PublicationOutboxService(svc.lifecycle.repo, svc.lifecycle.notifier)
    with factory.begin() as s:
        follower = UserRepository(s).find_or_create(telegram_id=123, first_name='Fixture follower')
        rec = s.get(Recommendation, rid)
        row = UserTrade(user_id=follower.id, source_recommendation_id=rid, asset=rec.asset,
                        side=rec.side, entry=rec.entry, stop_loss=rec.stop_loss, targets=rec.targets,
                        status=UserTradeStatusEnum.ACTIVATED, source_type='TRACKED_RECOMMENDATION',
                        activated_at=end - timedelta(minutes=3), created_at=end - timedelta(minutes=4),
                        open_size_percent=Decimal(100))
        s.add(row)
        s.flush()
        follower_id = row.id
    result = asyncio.run(svc.close_one(rid, end=end))
    assert result['status'] == 'CLOSED', result
    svc.lifecycle.notifier.send_private_text.assert_not_awaited()
    with factory() as s:
        assert s.get(UserTrade, follower_id).status == UserTradeStatusEnum.CLOSED
        queue = s.query(PublicationDelivery).filter_by(recommendation_id=rid).order_by(PublicationDelivery.id).all()
        assert [r.operation for r in queue] == ['FOLLOWER_NOTICE', 'FOLLOWER_NOTICE']
        assert all(r.status == 'PENDING' and r.telegram_channel_id == 123 and 'no execution verified' in r.payload_json['text'] for r in queue)
        assert s.query(RecommendationChannelRef).filter_by(recommendation_id=rid).count() == 0


def test_live_closure_wins_race_and_is_not_reopened(factory, monkeypatch):
    import asyncio

    rid, end, svc = _close_fixture(factory, monkeypatch)
    prices = svc.provider.fetch.return_value

    def fetch(**_kw):
        with factory.begin() as s:
            rec = _locked(s, rid)
            svc.lifecycle._stage_pending_recommendation_invalidation(s, rec, {'mode': 'AUTO'})
        return prices

    svc.provider.fetch.side_effect = fetch
    assert asyncio.run(svc.close_one(rid, end=end)) == {'status': 'ALREADY_TERMINAL'}
    assert asyncio.run(_status(factory, rid)) == (RecommendationStatusEnum.CLOSED,
                                                   ['CREATED_PENDING', ELIGIBLE, 'INVALIDATED'])


def test_missing_follower_destination_rolls_back_entire_closure(factory, monkeypatch):
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db.models import (PublicationDelivery, RecommendationChannelRef,
                                                       UserTrade, UserTradeStatusEnum)
    from capitalguard.infrastructure.db.repository import UserRepository

    rid, end, svc = _close_fixture(factory, monkeypatch)
    svc.lifecycle.notifier.send_private_text = AsyncMock(return_value=(123, 11))
    svc.lifecycle.outbox_service = PublicationOutboxService(svc.lifecycle.repo, svc.lifecycle.notifier)
    with factory.begin() as s:
        follower = UserRepository(s).find_or_create(telegram_id=0, first_name='Fixture follower')
        rec = s.get(Recommendation, rid)
        row = UserTrade(user_id=follower.id, source_recommendation_id=rid, asset=rec.asset,
                        side=rec.side, entry=rec.entry, stop_loss=rec.stop_loss, targets=rec.targets,
                        status=UserTradeStatusEnum.ACTIVATED, source_type='TRACKED_RECOMMENDATION',
                        activated_at=end - timedelta(minutes=3), created_at=end - timedelta(minutes=4),
                        open_size_percent=Decimal(100))
        s.add(row)
        s.flush()
        follower_id = row.id
    result = asyncio.run(svc.close_one(rid, end=end))
    assert result == {'status': 'FAILED', 'reason': 'TRANSACTION_STAGING_FAILED'}, result
    svc.lifecycle.notifier.send_private_text.assert_not_awaited()
    with factory() as s:
        assert s.get(UserTrade, follower_id).status == UserTradeStatusEnum.ACTIVATED
        assert s.get(UserTrade, follower_id).open_size_percent == Decimal(100)
        assert s.get(Recommendation, rid).status == RecommendationStatusEnum.PENDING
        assert [e.event_type for e in s.get(Recommendation, rid).events] == ['CREATED_PENDING', ELIGIBLE]
        queue = s.query(PublicationDelivery).filter_by(recommendation_id=rid).order_by(PublicationDelivery.id).all()
        assert queue == []
        assert s.query(RecommendationChannelRef).filter_by(recommendation_id=rid).count() == 0


def test_lost_commit_ack_and_unavailable_audit_read_never_retry_or_send(factory, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from unittest.mock import AsyncMock
    from sqlalchemy.exc import OperationalError
    from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage

    rid, end, svc = _close_fixture(factory, monkeypatch)
    svc.lifecycle.notifier.post_notification_reply = AsyncMock()
    svc.lifecycle.outbox_service = PublicationOutboxService(svc.lifecycle.repo, svc.lifecycle.notifier)
    with factory.begin() as s:
        s.add(PublishedMessage(recommendation_id=rid, telegram_channel_id=-100001, telegram_message_id=17))
    original_write = uow.independent_write_session
    original_read = uow.independent_read_session
    calls = {'write': 0, 'read': 0}

    @contextmanager
    def lose_first_ack():
        calls['write'] += 1
        with original_write() as s:
            yield s
        if calls['write'] == 1:
            raise ConnectionError('simulated lost acknowledgement after durable commit')

    @contextmanager
    def lose_audit_read():
        calls['read'] += 1
        if calls['read'] == 2:
            raise OperationalError(None, None, ConnectionError('simulated audit lookup unavailable'))
        with original_read() as s:
            yield s

    monkeypatch.setattr(uow, 'independent_write_session', lose_first_ack)
    monkeypatch.setattr(uow, 'independent_read_session', lose_audit_read)
    result = asyncio.run(svc.close_one(rid, end=end))
    assert result['status'] == 'COMMIT_UNCONFIRMED', result
    assert calls == {'write': 1, 'read': 2}
    assert svc.provider.fetch.call_count == 1
    assert asyncio.run(svc.close_one(rid, end=end))['status'] == 'ALREADY_TERMINAL'
    assert calls == {'write': 1, 'read': 3}
    svc.lifecycle.notifier.post_notification_reply.assert_not_awaited()
    with factory() as s:
        rec = s.get(Recommendation, rid)
        assert rec.status == RecommendationStatusEnum.CLOSED
        assert [e.event_type for e in rec.events].count('VERIFIED_REPLAY_CLOSURE') == 1
        notices = s.query(PublicationDelivery).filter_by(recommendation_id=rid).all()
        assert sorted((n.operation, n.status, n.attempts) for n in notices) == [
            ('CLOSE', 'PENDING', 0), ('UPDATE', 'PENDING', 0),
        ]
        assert len({n.idempotency_key for n in notices}) == 2
