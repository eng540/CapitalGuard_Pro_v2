"""Disposable PostgreSQL proof for the existing native Lifecycle sequence path."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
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
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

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
                (_point(12, '97'), _point(13, '103'))):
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



def test_acceptance_order_marker_persists_per_case_and_aggregates(factory):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

    first = owner()
    assert first.acceptance_order_verified_any() is False
    frozen = first.snapshot()
    early = (_point(9, '97'), _point(10, '100'))
    asyncio.run(first.apply(frozen, early))
    # Fence bound only; no later contiguous page yet, so no marker.
    assert owner().acceptance_order_verified_any() is False
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    # First pass performs the structural bind (a no-effect outcome): no marker.
    restarted = owner()
    asyncio.run(restarted.apply(restarted.snapshot(), later))
    with factory() as session:
        bound = session.get(Recommendation, rid).native_entry_progress
    assert 'cut' in bound and 'acceptance_order' not in bound
    assert owner().acceptance_order_verified_any() is False
    # Second pass stages the activation effect: the v2 marker lands, tied to the event.
    restarted = owner()
    asyncio.run(restarted.apply(restarted.snapshot(), later))
    with factory() as session:
        progress = session.get(Recommendation, rid).native_entry_progress
    marker = progress['acceptance_order']
    assert marker['v'] == 2 and marker['revision'] == revision
    assert marker['fence_sequence'] == 10 and marker['verified_through'] == 13
    assert marker['effect'] == {'event': 'ACTIVATED', 'sequence': 13}
    assert owner().acceptance_order_verified_any() is True
    # An ACTIVE no-effect replay of the same page changes nothing and keeps one marker.
    restarted = owner()
    asyncio.run(restarted.apply(restarted.snapshot(), later))
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress == progress
    # A legacy-shaped marker (no 'v', the brief #731 dispatch write) never counts.
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        legacy = {k: v for k, v in rec.native_entry_progress.items()}
        legacy['acceptance_order'] = {k: v for k, v in marker.items() if k != 'v'}
        rec.native_entry_progress = legacy
    assert owner().acceptance_order_verified_any() is False
    # An unrelated event on the same revision cannot satisfy the aggregation: the
    # recorded effect sequence must match a committed event.
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.native_entry_progress = {**rec.native_entry_progress,
                                     'acceptance_order': {**marker, 'effect': {'event': 'ACTIVATED', 'sequence': 12}}}
    assert owner().acceptance_order_verified_any() is False
    # Non-sequence provenance never counts for this indicator.
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.native_entry_progress = {**rec.native_entry_progress,
                                     'acceptance_order': {**marker, 'by_sequence': False}}
    assert owner().acceptance_order_verified_any() is False
    # A marker whose revision no longer matches the current acceptance does not count.
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.native_entry_progress = {**rec.native_entry_progress, 'acceptance_order': marker}
        rec.native_acceptance_revision = revision + '-moved'
    assert owner().acceptance_order_verified_any() is False


def test_genuine_pending_and_active_rejections_write_nothing(factory):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

    def progress():
        with factory() as session:
            return session.get(Recommendation, rid).native_entry_progress

    def event_count():
        from capitalguard.infrastructure.db.models import RecommendationEvent
        with factory() as session:
            return session.query(RecommendationEvent).filter_by(recommendation_id=rid).count()

    # PENDING, a conflicting page after the fence bind: rejected, no effect, no new events.
    baseline = event_count()
    early = (_point(9, '97'), _point(10, '100'))
    first = owner()
    asyncio.run(first.apply(first.snapshot(), early))
    bound = progress()
    asyncio.run(owner().apply(owner().snapshot(), (_point(10, '99'), _point(11, '97'), _point(12, '103'))))
    assert progress() == bound and event_count() == baseline
    # Activate through the real two-pass flow.
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    for _ in range(2):
        restarted = owner()
        asyncio.run(restarted.apply(restarted.snapshot(), later))
    assert event_count() == baseline + 1
    settled = progress()
    # ACTIVE, a malformed page (gap at the consumed checkpoint): rejected, no new event.
    restarted = owner()
    asyncio.run(restarted.apply(restarted.snapshot(), (*early, _point(11, '103'), _point(13, '105'))))
    assert progress() == settled and event_count() == baseline + 1



def test_rejection_leaves_state_without_acceptance_order_marker(factory):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

    def progress():
        with factory() as session:
            return session.get(Recommendation, rid).native_entry_progress

    first = owner()
    frozen = first.snapshot()
    early = (_point(9, '97'), _point(10, '100'))
    asyncio.run(first.apply(frozen, early))
    bound = progress()
    assert 'acceptance_order' not in bound
    # The case moves out of scope before the later page arrives: the stage must reject
    # and leave every stored field, including the absence of the marker, unchanged.
    with factory.begin() as session:
        session.get(Recommendation, rid).status = RecommendationStatusEnum.CLOSED
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    restarted = owner()
    asyncio.run(restarted.apply(((rid, revision),), later))
    assert progress() == bound
    assert owner().acceptance_order_verified_any() is False



def test_exit_marker_names_the_committed_close_not_the_page_end(factory):
    rid = _accept(factory, paper=True)  # LONG Spot: entry 100, stop 90, TP1 120
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

    early = (_point(9, '97'), _point(10, '100'))
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    asyncio.run(owner().apply(owner().snapshot(), early))
    for _ in range(2):
        restarted = owner()
        asyncio.run(restarted.apply(restarted.snapshot(), later))
    # Stop 90 is crossed at sequence 15; the page runs on to 16.
    exit_page = (*later, _point(14, '99'), _point(15, '89'), _point(16, '95'))
    restarted = owner()
    asyncio.run(restarted.apply(restarted.snapshot(), exit_page))
    with factory() as session:
        progress = session.get(Recommendation, rid).native_entry_progress
    marker = progress['acceptance_order']
    assert marker['effect'] == {'event': 'EXIT_BATCH', 'sequence': 15}
    assert marker['verified_through'] == 16
    assert owner().acceptance_order_verified_any() is True
    # A same-sequence event that is not a close cannot satisfy EXIT_BATCH: the
    # ACTIVATED event sits at 13 with the same revision.
    with factory.begin() as session:
        rec = session.get(Recommendation, rid)
        rec.native_entry_progress = {**rec.native_entry_progress,
                                     'acceptance_order': {**marker, 'effect': {'event': 'EXIT_BATCH', 'sequence': 13}}}
    assert owner().acceptance_order_verified_any() is False


def test_scope_rejection_under_lock_writes_nothing_and_no_event(factory):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False
    with factory() as session:
        revision = session.get(Recommendation, rid).native_acceptance_revision

    @contextmanager
    def read():
        with factory() as session:
            yield session

    def owner():
        return NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), read, factory.begin, paper_analyst=3696045)

    def progress():
        with factory() as session:
            return session.get(Recommendation, rid).native_entry_progress

    def event_count():
        from capitalguard.infrastructure.db.models import RecommendationEvent
        with factory() as session:
            return session.query(RecommendationEvent).filter_by(recommendation_id=rid).count()

    early = (_point(9, '97'), _point(10, '100'))
    later = (*early, _point(11, '103'), _point(12, '97'), _point(13, '103'))
    asyncio.run(owner().apply(owner().snapshot(), early))
    bound = progress()
    baseline = event_count()
    # The case leaves the sequence scope before the well-formed page arrives.
    with factory.begin() as session:
        session.get(Recommendation, rid).native_order_kind = 'LIMIT'
    restarted = owner()
    asyncio.run(restarted.apply(((rid, revision),), later))
    assert progress() == bound
    assert event_count() == baseline
    assert owner().acceptance_order_verified_any() is False



def test_uncommitted_or_relatched_recommendation_cannot_bind_sampled_horizon(factory):
    rid = _accept(factory, paper=True)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin, paper_analyst=3696045)
    # Simulate an existing shadow row. New paper rows are admitted atomically on creation.
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = True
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

    rid = _accept(factory, paper=True)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin, paper_analyst=3696045)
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
    rid = _accept(factory, paper=True)
    dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), notifier=None), factory, factory.begin, paper_analyst=3696045)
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


def test_core_shutdown_drains_cancelled_writer_already_blocked_on_postgres(factory, monkeypatch):
    from sqlalchemy import text

    from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
    from capitalguard.interfaces.api import main as api

    first, second = _accept(factory, paper=True), _accept(factory, paper=True)
    with factory.begin() as session:
        for rid in (first, second):
            session.get(Recommendation, rid).is_shadow = False

    life = LifecycleService(RecommendationRepository(), notifier=None)
    dispatcher = NativeSpotSequenceDispatch(life, factory, factory.begin, paper_analyst=3696045)
    eligible = dispatcher.snapshot()
    assert [rid for rid, _ in eligible] == [first, second]
    points = (_point(10, '97'), _point(11, '103'))
    asyncio.run(dispatcher.apply(eligible[:1], points))  # Persist exclusive fence first.
    points = (*points, _point(12, '97'), _point(13, '103'))
    asyncio.run(dispatcher.apply(eligible[:1], points))  # Persist verified prefix without effects.

    original_bound = dispatcher._bound_transaction
    writer_pids = []

    def bound(session):
        original_bound(session)
        # Give the fixture time to observe the server's lock wait. Production
        # retains the shorter statement and lock limits.
        session.execute(text("SET LOCAL statement_timeout = '4s'"))
        session.execute(text("SET LOCAL lock_timeout = '3s'"))
        writer_pids.append(session.scalar(text('SELECT pg_backend_pid()')))

    monkeypatch.setattr(dispatcher, '_bound_transaction', bound)
    claims, finished = [], []

    class Gate:
        def claim(self):
            claims.append(True)
            return 'owned-token'

        def begin_observation(self, claim):
            return True

        def finish(self, claim, delay):
            finished.append((claim, delay))
            return True

    owner = LiveSpotEvidenceOwner(Gate(), dispatcher)
    monkeypatch.setattr(dispatcher, 'snapshot', lambda: eligible)

    async def observe(client, committed):
        await dispatcher.apply(committed, points)
        return True

    monkeypatch.setattr(owner, '_observe', observe)
    monkeypatch.setattr(api.app.state, 'services', {'native_spot_evidence_owner': owner})
    monkeypatch.setattr(api.app.state, 'ptb_app', None)
    monkeypatch.setattr(api.app.state, 'background_tasks', set())
    monkeypatch.setattr(api.app.state, 'runtime_status', 'ready')
    monkeypatch.setattr(api.app.state, 'ready', True)

    def is_actually_waiting():
        with factory() as reader:
            return writer_pids and reader.scalar(text('SELECT cardinality(pg_blocking_pids(:pid))'),
                                                 {'pid': writer_pids[0]}) > 0

    async def scenario():
        with factory.begin() as holder:
            life.repo.get_for_update(holder, first)
            probe = asyncio.create_task(owner.probe_once(None), name='native-spot-evidence')
            api._register_background_task(probe)
            async def wait_until_blocked():
                while not is_actually_waiting():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait_until_blocked(), timeout=2)
            stopping = asyncio.create_task(api.on_shutdown())
            await asyncio.wait((probe,), timeout=1)
            assert probe.cancelled()  # The probe await ended, not the SQL transaction.
            assert not stopping.done()
            assert api.app.state.runtime_status == 'stopping'
            assert not api.app.state.ready
            assert await owner.probe_once(None) is False
            await dispatcher.apply(eligible[1:], points)
            assert len(writer_pids) == 1
            assert _events(factory, first) == (RecommendationStatusEnum.PENDING, None, [])
        # Releasing the lock permits the already-admitted transaction to finish.
        await asyncio.wait_for(stopping, timeout=3)
        assert api.app.state.runtime_status == 'stopped'
        state = _events(factory, first)
        assert state[0] is RecommendationStatusEnum.ACTIVE
        assert len(state[2]) == 1 and state[2][0]['sequence'] == 13
        await dispatcher.apply(eligible, points)
        assert _events(factory, first) == state
        assert _events(factory, second) == (RecommendationStatusEnum.PENDING, None, [])
        with factory() as session:
            assert session.get(Recommendation, second).native_entry_progress is None
        assert claims == [True] and finished == []
        assert len(writer_pids) == 1

    asyncio.run(scenario())


def test_paper_admission_and_locked_writer_ignore_another_analysts_valid_native_row(factory, monkeypatch):
    import pytest
    from types import SimpleNamespace
    from unittest.mock import Mock

    from capitalguard.application.services import publication_outbox_service
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
    from capitalguard.interfaces.api.routers import webapp
    from capitalguard.application.services.creation_service import CreationService, RecommendationValidationError
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, User, UserTrade
    from capitalguard.infrastructure.db.repository import UserRepository

    paper_id = 993410
    other_id = 993411
    life = LifecycleService(RecommendationRepository(), notifier=None)
    creator = CreationService(life.repo, None, None, None)
    creator.native_stage_b_acceptance_enabled = True
    opts = dict(order_type='BREAKOUT', asset='BTCUSDT', market='Spot', side='LONG', entry='100', stop_loss='90',
                targets=[{'price': '120', 'close_percent': 100}])

    async def admit():
        with factory.begin() as s:
            for actor in (paper_id, other_id):
                u = UserRepository(s).find_or_create(telegram_id=actor, first_name='Synthetic fixture')
                u.user_type = UserType.ANALYST
                u.is_active = True
            s.flush()
            legacy, _ = await persist_reviewed_fixture(creator, str(other_id), s, **opts)
            same_analyst_legacy, _ = await persist_reviewed_fixture(creator, str(paper_id), s, **opts)
            creator.native_spot_sequence_only = True
            creator.native_spot_paper_analyst = paper_id
            with pytest.raises(RecommendationValidationError, match='dedicated paper analyst'):
                await creator.preview_recommendation_async(str(other_id), s, **opts)
            with pytest.raises(RecommendationValidationError, match='dedicated paper analyst'):
                await persist_reviewed_fixture(creator, str(other_id), s, **opts)
            with pytest.raises(RecommendationValidationError, match='cannot publish to channels'):
                await persist_reviewed_fixture(creator, str(paper_id), s, target_channel_ids={-100142}, **opts)
            paper, _ = await persist_reviewed_fixture(creator, str(paper_id), s, **opts)
            for rec in (legacy,same_analyst_legacy,paper):
                s.get(Recommendation,rec.id).is_shadow=False
            for scoped in (False,True):
                creator.native_spot_sequence_only = scoped
                follow = await creator.create_trade_from_recommendation(str(other_id),paper.id,s)
                assert not follow['success'] and 'cannot be followed' in follow['error']
            return (legacy.id,same_analyst_legacy.id),paper.id

    legacy,paper=asyncio.run(admit())
    with factory() as s:
        foreign=tuple((rid,s.get(Recommendation,rid).native_acceptance_revision) for rid in legacy)
        before=[s.get(Recommendation,rid).native_entry_progress for rid in legacy]
    dispatch=NativeSpotSequenceDispatch(life,factory,factory.begin,paper_analyst=paper_id)
    assert [rid for rid,_ in dispatch.snapshot()]==[paper]
    points=(_point(10,'97'),_point(11,'103'),_point(12,'97'),_point(13,'103'))
    eligible = dispatch.snapshot()
    with factory.begin() as s:
        s.query(User).filter_by(telegram_user_id=paper_id).one().user_type = UserType.TRADER
    assert dispatch.snapshot() == ()
    asyncio.run(dispatch.apply(eligible, points))
    assert _events(factory,paper)==(RecommendationStatusEnum.PENDING,None,[])
    with factory.begin() as s:
        assert s.get(Recommendation,paper).native_entry_progress is None
        s.query(User).filter_by(telegram_user_id=paper_id).one().user_type = UserType.ANALYST
    for page in (points[:2],points,points,points):
        # Even explicitly passing another valid identity cannot bypass the locked writer.
        asyncio.run(dispatch.apply((*foreign,*dispatch.snapshot()),page))
    assert all(_events(factory,rid)==(RecommendationStatusEnum.PENDING,None,[]) for rid in legacy)
    status,_,effects=_events(factory,paper)
    assert status is RecommendationStatusEnum.ACTIVE and len(effects)==1 and effects[0]['sequence']==13
    with factory() as s:
        assert [s.get(Recommendation,rid).native_entry_progress for rid in legacy]==before
        assert all(s.query(model).count()==0 for model in (PublicationDelivery,PublishedMessage,UserTrade))

        private = s.get(Recommendation,paper)
        private_ref = private.public_ref
        analyst_id = private.analyst_id
        assert [r.id for r in AnalystDiscoveryService()._recommendations_for(s, analyst_id)] == [legacy[1]]
    monkeypatch.setattr(webapp, 'session_scope', factory.begin)
    monkeypatch.setattr(webapp, 'require_core_service_key', lambda key: None)
    request = SimpleNamespace(headers={}, app=SimpleNamespace(state=SimpleNamespace(services={'lifecycle_service': life})))
    listing = asyncio.run(webapp.get_public_signal_discovery(request))
    assert len(listing['items']) == 2 and private_ref not in {item['public_ref'] for item in listing['items']}
    assert asyncio.run(webapp.get_signal_details(paper, request)) == {'ok':False, 'error':'Signal not found'}
    notifier = Mock()
    outbox = publication_outbox_service.PublicationOutboxService(life.repo, notifier)
    monkeypatch.setattr(publication_outbox_service, 'session_scope', factory.begin)
    with factory.begin() as s:
        assert outbox.enqueue_create_deliveries(s, paper, {-100142}) == []
        assert s.query(PublicationDelivery).count() == 0
        row = PublicationDelivery(recommendation_id=paper, telegram_channel_id=-100142,
                                  idempotency_key='fixture:alternate-producer')
        s.add(row)
        s.flush()
        delivery_id = row.id
    result = asyncio.run(outbox._deliver_one(delivery_id, SimpleNamespace(id=paper)))
    assert result['bucket'] == 'skipped'
    with factory() as s:
        assert s.get(PublicationDelivery,delivery_id).last_error == 'NATIVE_SPOT_PAPER_ONLY'
        assert s.query(PublishedMessage).count() == s.query(UserTrade).count() == 0
    assert notifier.mock_calls == []


def test_ordinary_core_post_commit_handoff_for_marked_case_skips_telegram_and_legacy_index(factory, monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from capitalguard.application.services import creation_service
    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import PublishedMessage, PublicationDelivery, UserTrade
    from capitalguard.infrastructure.db.repository import UserRepository

    actor = 881201
    repo = RecommendationRepository()
    life = LifecycleService(repo, notifier=None)
    creation = CreationService(repo, None, None, None)
    creation.native_stage_b_acceptance_enabled = True
    creation.native_spot_sequence_only = True
    creation.native_spot_paper_analyst = actor
    creation.alert_service = Mock()
    creation.outbox_service = Mock()
    announced, notified = AsyncMock(), AsyncMock()
    monkeypatch.setattr(creation_service, 'session_scope', factory.begin)
    monkeypatch.setattr(creation_service, '_publish_symbol_event', announced)
    monkeypatch.setattr(creation, '_notify_user_trade_update', notified)
    dispatch = NativeSpotSequenceDispatch(life, factory, factory.begin, paper_analyst=actor)

    async def scenario():
        with factory() as s:
            analyst = UserRepository(s).find_or_create(telegram_id=actor, first_name='Synthetic operator')
            analyst.user_type = UserType.ANALYST
            analyst.is_active = True
            s.flush()
            entity, _ = await persist_reviewed_fixture(creation,
                str(actor), s, order_type='BREAKOUT', asset='BTCUSDT', market='Spot', side='LONG',
                entry='100', stop_loss='90', targets=[{'price':'120','close_percent':100}],
            )
            creation.schedule_activation_after_commit(s, entity.id, analyst.id)
            assert dispatch.snapshot() == ()
            s.commit()
            assert await asyncio.gather(*creation._activation_tasks) == [True]
            rid = entity.id
        early = (_point(10,'97'),_point(11,'100'))
        later = (*early,_point(12,'97'),_point(13,'103'))
        for page in (early, later, later, later):
            await dispatch.apply(dispatch.snapshot(), page)
        assert _events(factory,rid)[0] is RecommendationStatusEnum.ACTIVE
        assert len(_events(factory,rid)[2]) == 1
        with factory() as s:
            assert repo.list_all_active_triggers_data(s) == []
            assert all(s.query(m).count()==0 for m in (PublishedMessage,PublicationDelivery,UserTrade))
        announced.assert_not_awaited()
        notified.assert_not_awaited()
        assert creation.outbox_service.mock_calls == creation.alert_service.mock_calls == []

    asyncio.run(scenario())



def test_exhausted_marked_handoff_never_notifies_but_ordinary_failure_does(factory, monkeypatch):
    from unittest.mock import AsyncMock
    from capitalguard.application.services import creation_service
    from capitalguard.application.services.creation_service import CreationService

    paper = _accept(factory, paper=True)
    ordinary = _accept(factory)
    creator = CreationService(RecommendationRepository(), None, None, None)
    creator.ACTIVATION_RETRY_DELAYS = (0, 0)
    creator._activate_once = AsyncMock(return_value=False)
    creator._notify_user_trade_update = AsyncMock()
    monkeypatch.setattr(creation_service, 'independent_read_session', factory)
    assert not asyncio.run(creator.background_publish_and_index(paper, 42))
    creator._notify_user_trade_update.assert_not_awaited()
    assert not asyncio.run(creator.background_publish_and_index(ordinary, 42))
    creator._notify_user_trade_update.assert_awaited_once()
    assert creator._activate_once.await_count == 6


def test_snapshot_fence_is_only_a_negative_hint_and_does_not_grant_writer_scope(factory, monkeypatch):
    from copy import deepcopy
    from uuid import uuid4
    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX

    stale = _accept(factory, paper=True)
    uncertain = _accept(factory, paper=True)
    dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory, factory.begin,
                                          paper_analyst=3696045)
    asyncio.run(dispatch.apply(dispatch.snapshot(), (_point(10, '97'), _point(11, '100'))))
    with factory.begin() as session:
        row = session.get(Recommendation, uncertain)
        corrupted = deepcopy(row.native_entry_progress)
        corrupted['sequence_fence']['revision'] = PAPER_REVISION_PREFIX + uuid4().hex
        row.native_entry_progress = corrupted
    frozen = dispatch.snapshot()
    with factory.begin() as session:
        row = session.get(Recommendation, stale)
        row.native_acceptance_revision = PAPER_REVISION_PREFIX + uuid4().hex
        row.native_entry_progress = None
    entered = []
    apply_one = dispatch._apply_sync

    def capture(item_id, *args):
        entered.append(item_id)
        return apply_one(item_id, *args)

    monkeypatch.setattr(dispatch, '_apply_sync', capture)
    # The formerly valid hint is present in this page, so the locked writer
    # must check the revision again. The unrecognized hint is never a skip.
    asyncio.run(dispatch.apply(frozen, (_point(11, '100'), _point(12, '103'))))
    assert entered == [stale, uncertain]
    with factory() as session:
        assert session.get(Recommendation, stale).native_entry_progress is None
        assert session.get(Recommendation, uncertain).native_entry_progress == corrupted
    assert all(_events(factory, item_id) == (RecommendationStatusEnum.PENDING, None, []) for item_id in entered)


def test_active_spot_resumes_after_original_fence_eviction_without_skipping_missing_prints(factory):
    rid = _accept(factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])

    def drive(*page):
        # Re-create the dispatcher at each step: only durable progress survives.
        dispatcher = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                               factory.begin, paper_analyst=3696045)
        asyncio.run(dispatcher.apply(dispatcher.snapshot(), page))

    fence = _point(10, '96')
    drive(fence)
    prefix = (fence, _point(11, '99'), _point(12, '101'), _point(13, '110'))
    for _ in range(3):
        drive(*prefix)
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.status is RecommendationStatusEnum.ACTIVE
        assert rec.native_entry_progress['spot_exit_cursor']['point']['sequence'] == 13
        assert rec.native_entry_progress['sequence_fence']['point']['sequence'] == 10

    # Old fence and all examined rows have rolled out. An unexamined 14
    # can't be skipped even if a later print crosses the target.
    drive(_point(15, '121'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.open_size_percent == 100
        assert rec.native_entry_progress['spot_exit_cursor']['point']['sequence'] == 13

    # An exact adjacent suffix is enough. Replay the same suffix and then
    # the same STOP twice; only existing written-price ledger effects land.
    for _ in range(2):
        drive(_point(14, '119'), _point(15, '121'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.open_size_percent == 50
        assert rec.native_entry_progress['spot_exit_cursor']['point']['sequence'] == 15
        assert rec.native_entry_progress['acceptance_order']['effect'] == {'event': 'PARTIAL', 'sequence': 15}
    for _ in range(2):
        drive(_point(16, '89'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.status is RecommendationStatusEnum.CLOSED and rec.exit_price == 90 and rec.open_size_percent == 0
        events = sorted(rec.events, key=lambda e: e.id)
        assert [e.event_type for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        assert [e.event_data['sequence'] for e in events[1:]] == [12, 15, 15, 16]
        assert events[3].event_data['original_close_percent'] == '50'
        assert events[4].event_data['remaining_close_percent'] == '50'
        assert rec.native_entry_progress['sequence_fence']['point']['sequence'] == 10


def test_legacy_active_spot_uses_committed_effect_not_verified_horizon(factory):
    rid = _accept(factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])

    def drive(*page):
        dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                             factory.begin, paper_analyst=3696045)
        asyncio.run(dispatch.apply(dispatch.snapshot(), page))

    fence = _point(10, '96')
    drive(fence)
    # 13 was verified at activation, but the writer committed only the
    # effect at 12. Treating verified_through as consumed would miss TP1.
    prefix = (fence, _point(11, '99'), _point(12, '101'), _point(13, '121'))
    for _ in range(2):
        drive(*prefix)
    with factory() as session:
        rec = session.get(Recommendation, rid)
        prev = rec.native_entry_progress
        assert rec.status is RecommendationStatusEnum.ACTIVE and rec.open_size_percent == 100
        assert prev['verified_through'] == 13 and prev['checkpoint']['sequence'] == 12
        assert 'spot_exit_cursor' not in prev

    drive(_point(14, '89'))  # closer than the old fence, but still skips unexamined TP1
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress == prev
    for _ in range(2):
        drive(_point(13, '121'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.open_size_percent == 50 and rec.native_entry_progress['spot_exit_cursor']['point']['sequence'] == 13
    for _ in range(2):
        drive(_point(14, '89'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        events = sorted(rec.events, key=lambda e: e.id)
        assert rec.exit_price == 90 and rec.open_size_percent == 0
        assert [e.event_type for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        assert [e.event_data['sequence'] for e in events[1:]] == [12, 13, 13, 14]
        assert events[3].event_data['original_close_percent'] == '50'
        assert events[4].event_data['remaining_close_percent'] == '50'
        assert rec.native_entry_progress['sequence_fence'] == prev['sequence_fence']


def test_pending_spot_keeps_examined_predecessor_after_rolling_retention(factory):
    rid = _accept(factory, paper=True, targets=[
        {'price': '120', 'close_percent': 50}, {'price': '140', 'close_percent': 50},
    ])

    def drive(*page):
        dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                             factory.begin, paper_analyst=3696045)
        asyncio.run(dispatch.apply(dispatch.snapshot(), page))

    fence = _point(10, '96')
    drive(fence)
    for _ in range(2):
        drive(fence, _point(11, '98'), _point(12, '99'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.status is RecommendationStatusEnum.PENDING
        assert rec.native_entry_progress['spot_entry_cursor']['point']['sequence'] == 12
    drive(_point(14, '121'))  # gap after the examined pending prefix
    with factory() as session:
        assert session.get(Recommendation, rid).status is RecommendationStatusEnum.PENDING
    # The last examined price was below entry. Ordered crossing is visible
    # even though neither it nor the original fence is in the new window.
    for _ in range(3):
        drive(_point(13, '101'), _point(14, '121'), _point(15, '89'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        events = sorted(rec.events, key=lambda e: e.id)
        assert [e.event_type for e in events] == ['CREATED_PENDING', 'ACTIVATED', 'TP1_HIT', 'PARTIAL', 'FINAL_CLOSE']
        assert [e.event_data['sequence'] for e in events[1:]] == [13, 14, 14, 15]
        assert rec.native_entry_progress['sequence_fence']['point']['sequence'] == 10
        assert rec.exit_price == 90 and rec.open_size_percent == 0


def test_pending_without_cursor_uses_exact_persisted_predecessor(factory):
    rid = _accept(factory, paper=True)

    def drive(*page):
        dispatch = NativeSpotSequenceDispatch(LifecycleService(RecommendationRepository(), None), factory,
                                             factory.begin, paper_analyst=3696045)
        asyncio.run(dispatch.apply(dispatch.snapshot(), page))

    drive(_point(10, '96'))
    with factory() as session:
        original = session.get(Recommendation, rid).native_entry_progress
        assert set(original) == {'sequence_fence'}
    drive(_point(12, '101'))  # 11 still needs to be recovered; no replacement fence
    with factory() as session:
        assert session.get(Recommendation, rid).native_entry_progress == original
    # The first retained observation is the exact successor of the durable
    # predecessor even though that predecessor is no longer in memory.
    for _ in range(2):
        drive(_point(11, '99'), _point(12, '101'))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        assert rec.status is RecommendationStatusEnum.ACTIVE
        assert rec.native_entry_progress['sequence_fence'] == original['sequence_fence']
        entries = [e for e in rec.events if e.event_type == 'ACTIVATED']
        assert len(entries) == 1 and entries[0].event_data['sequence'] == 12
