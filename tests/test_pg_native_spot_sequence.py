"""Disposable PostgreSQL proof for the existing native Lifecycle sequence path."""
import asyncio
from contextlib import contextmanager
from decimal import Decimal

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_recovery import StageBPoint, StageBSeries
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept, _events


SERIES = StageBSeries('binance-spot-individual-trade', 'Spot', 'BTCUSDT', 'TRADE', 0)
# Venue timestamps deliberately precede the Core timestamp and share one bucket.
# The owner-approved fence concerns sequence IDs, not cross-clock subtraction.

def _point(seq, price):
    us = 1797182130121000 + seq
    return StageBPoint(SERIES, seq, Decimal(price), us // 1000, us)


def test_exclusive_postcommit_fence_holds_on_gap_and_writes_one_later_crossing(factory):
    rid = _accept(factory)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin)

    def progress():
        with factory() as session:
            return session.get(Recommendation, rid).native_entry_progress

    first = owner()
    frozen_ids = first.snapshot()
    assert frozen_ids == ((rid, revision),)
    early = (_point(9, '97'), _point(10, '100'))
    asyncio.run(first.apply(frozen_ids, early))
    bound = progress()
    assert bound['sequence_fence']['point']['sequence'] == 10
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])

    # (11) is missing or the original horizon differs: no cursor or effects.
    for bad in ((_point(10, '100'), _point(12, '103')),
                (_point(10, '99'), _point(11, '97'), _point(12, '103')),
                (_point(11, '97'), _point(12, '103'))):
        restarted = owner()
        asyncio.run(restarted.apply(restarted.snapshot(), bad))
        assert progress() == bound
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    for _ in range(3):
        restarted = owner()
        asyncio.run(restarted.apply(restarted.snapshot(), later))
    status, _, events = _events(factory, rid)
    assert status == RecommendationStatusEnum.ACTIVE
    assert len(events) == 1 and events[0]['sequence'] == 13 and Decimal(events[0]['contract_price']) == Decimal('100')
    assert progress()['checkpoint']['sequence'] == 13
    assert progress()['cut']['eligible_at_ms'] is None



def test_uncommitted_or_relatched_recommendation_cannot_bind_sampled_horizon(factory):
    rid = _accept(factory)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin)
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.is_shadow = False
        session.flush()
        early = dispatcher.snapshot()
        assert early == ()  # independent DB read sees no committed handoff yet
    asyncio.run(dispatcher.apply(early, (_point(10, '100'),)))
    eligible = dispatcher.snapshot()
    assert eligible and eligible[0][0] == rid
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = True
    asyncio.run(dispatcher.apply(eligible, (_point(10, '100'),)))
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress is None
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])


def test_external_outbox_intent_holds_native_paper_case(factory):
    from capitalguard.infrastructure.db.models import PublicationDelivery

    rid = _accept(factory)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
        session.add(PublicationDelivery(recommendation_id=rid, telegram_channel_id=-100100,
                                        idempotency_key='fixture:existing-publication'))
    frozen = dispatcher.snapshot()
    assert frozen and frozen[0][0] == rid
    asyncio.run(dispatcher.apply(frozen, (_point(10, '97'), _point(11, '103'))))
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress is None
        assert session.query(PublicationDelivery).filter_by(recommendation_id=rid).count() == 1
    assert _events(factory, rid) == (RecommendationStatusEnum.PENDING, None, [])


def test_locked_recommendation_does_not_stall_the_api_loop(factory):
    rid = _accept(factory)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    selection = dispatcher.snapshot()
    assert selection

    async def while_locked():
        pending = asyncio.create_task(dispatcher.apply(selection, (_point(10, '97'),)))
        await asyncio.sleep(0.02)
        assert not pending.done()
        await asyncio.wait_for(pending, timeout=2)

    with factory.begin() as holder:
        dispatcher.lifecycle.repo.get_for_update(holder, rid)
        asyncio.run(while_locked())
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress is None
