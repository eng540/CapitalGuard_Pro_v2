"""Live PLAN input-to-commit proof on disposable PostgreSQL, without mocking the writer or its evidence owner."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, scoped_session, sessionmaker

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry
from capitalguard.application.services.position_returns import recorded_recommendation_result
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import Base, PublicationDelivery, PublishedMessage, Recommendation
from capitalguard.infrastructure.market.ws_client import parse_binance_final_kline
from tests.test_recommendation_entry_plan_lifecycle_20261215 import PLAN, _accepted_plan, _point

# A complete, sequential synthetic tape in the candle following the cutover.
SYMBOL = 'BNBUSDT'
KEY = SYMBOL + ':Spot'
CHANNEL = -1025
BOUNDARY = datetime(2026, 12, 16, 14, 35, tzinfo=timezone.utc)
OFFSET = int(datetime(2026, 12, 16, 14, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.fixture
def plan_pg_case(tmp_path):
    pgserver = pytest.importorskip('pgserver')
    server = pgserver.get_server(tmp_path / 'guard_pg', cleanup_mode='stop')
    engine = create_engine(server.get_uri().replace('postgresql://', 'postgresql+psycopg://', 1))
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()
        server.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('ingress', ['tick', 'plan_candle_ready'])
@pytest.mark.parametrize('old', [True, False])
async def test_shared_spot_plan_ingress_commits_only_post_cutover_in_real_postgres(plan_pg_case, monkeypatch, ingress, old):
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2026-12-16T14:35:00Z')
    db = plan_pg_case
    engine = db.get_bind()
    assert engine.dialect.name == 'postgresql'
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    scoped = scoped_session(factory, scopefunc=uow._session_scope_key)
    monkeypatch.setattr(uow, 'SessionScoped', scoped)
    monkeypatch.setattr(uow, '_session_factory', factory)
    plan = EntryPlan.from_terms(PLAN.as_terms()['legs'], 3_600_000)
    _, rec_id, _ = _accepted_plan(db, SYMBOL, plan)
    rec = db.get(Recommendation, rec_id)
    revision = 'telegram-plan:shared-cutover-postgres-fixture'
    rec.native_acceptance_revision, rec.native_eligible_at, rec.market = revision, None, 'Spot'
    rec.events[0].event_data = {'reviewed_entry_plan': True, 'revision': revision}
    rec.created_at = BOUNDARY - timedelta(seconds=1) if old else BOUNDARY
    db.add(PublishedMessage(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=11))
    db.add(PublicationDelivery(recommendation_id=rec_id, telegram_channel_id=CHANNEL, telegram_message_id=11,
                               operation='CREATE', status='SENT', idempotency_key='plan-fixture-create'))
    db.commit()

    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    repo = RecommendationRepository()
    life = LifecycleService(repo=repo, notifier=None, outbox_service=PublicationOutboxService(repo, None))
    alert = AlertService(life, None, repo, StrategyEngine(lifecycle_service=life))
    life.alert_service = alert
    alert._triggers_lock, alert._workers_lock = asyncio.Lock(), asyncio.Lock()
    alert.price_queue = asyncio.Queue()
    alert.plan_evidence_owner = LivePlanEvidenceRegistry()
    alert.streamer = alert._build_price_streamer()  # Neither socket is connected; only the fixture tape is observed.
    assert await alert.build_triggers_index()
    triggers = alert.active_triggers[KEY]
    assert alert.plan_evidence_owner.reconcile(triggers, spot_feed_available=True) == {('BNBUSDT', '1h')}
    owner = alert.plan_evidence_owner.for_item(rec_id)
    assert owner is not None

    def observe(sequence, timestamp, price):
        owner.observe_point('Spot', dict(_point(sequence, OFFSET + timestamp, price),
                                       plan_first_trade_id=sequence * 2, plan_last_trade_id=sequence * 2 + 1))

    observe(1, 3_999_999, 101)
    marker, interval = life.bind_live_plan_fence(db, rec_id, revision, owner)
    db.commit()
    assert owner.adopt_live_fence(rec_id, revision, marker, interval)
    for sequence, when, price in [(2, 4_100_000, 100), (3, 7_100_000, 95), (4, 7_190_000, 79), (5, 7_200_002, 78)]:
        observe(sequence, when, price)
    frame = {'stream': 'bnbusdt@kline_1h', 'data': {'e': 'kline', 's': SYMBOL, 'E': OFFSET + 7_200_004,
        'k': {'s': SYMBOL, 'i': '1h', 't': OFFSET + 3_600_000, 'T': OFFSET + 7_199_999, 'x': True, 'c': '79'}}}
    bar = parse_binance_final_kline(frame, 'Spot')
    assert bar is not None
    owner.observe_candle('Spot', bar)
    evidence_id, stored, window, points, bars, checkpoint = await owner.recover_slice(rec_id, revision)
    assert bars and checkpoint is None
    # Seed the existing writer's structural binding first, equally for every case.
    # The worker is responsible for the subsequent lifecycle commit, not fixture setup.
    assert not await life.stage_native_stage_b(db, rec_id, revision=revision, evidence_item_id=evidence_id,
        stored=stored, window=window, points=points, final_candle=bars, plan_checkpoint=checkpoint)
    db.commit()
    db.refresh(rec)
    before = deepcopy(rec.native_entry_progress)
    assert before['cut'] and rec.status.value == 'PENDING'
    assert [ev.event_type for ev in rec.events] == ['CREATED_PENDING']
    db.commit()
    assert alert.scalar_spot_reconciliation_held_count() == 0

    writes = []

    def record_writes(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.lstrip().split(maxsplit=1)[0].upper() in {'INSERT', 'UPDATE', 'DELETE'}:
            writes.append(statement)

    event.listen(engine, 'before_cursor_execute', record_writes)
    router = asyncio.create_task(alert._route_ticks())
    payload = ({'control': 'plan_candle_ready', 'market': 'Spot', 'symbol': SYMBOL} if ingress != 'tick' else
               {'symbol': SYMBOL, 'market': 'Spot', 'low': '78', 'high': '78', 'close': '78'})
    try:
        async def route():
            await alert.price_queue.put(payload)
            await asyncio.wait_for(alert.price_queue.join(), 5)
            worker = alert._symbol_queues.get(KEY)
            if worker is not None:
                await asyncio.wait_for(worker.join(), 5)

        await route()
        count_after_first = len(writes)
        await route()
        assert len(writes) == count_after_first  # no duplicate on repeated input
        # A fresh PostgreSQL session proves results survived the worker commit.
        with Session(engine) as readback:
            saved = readback.get(Recommendation, rec_id)
            types = [ev.event_type for ev in sorted(saved.events, key=lambda ev: ev.id)]
            deliveries = readback.query(PublicationDelivery).filter_by(recommendation_id=rec_id).all()
            assert sorted((r.operation, r.status, r.telegram_channel_id) for r in deliveries) == (
                [('CREATE', 'SENT', CHANNEL)] if old else [('CREATE', 'SENT', CHANNEL), ('UPDATE', 'PENDING', CHANNEL)])
            if old:
                assert writes == []
                assert saved.status.value == 'PENDING' and saved.native_entry_progress == before
                assert types == ['CREATED_PENDING']
            else:
                assert writes and saved.status.value == 'CLOSED' and saved.open_size_percent == 0
                assert saved.exit_price == Decimal(79)
                assert types == ['CREATED_PENDING', 'ACTIVATED', 'ENTRY_LEG_FILLED', 'FINAL_CLOSE']
                assert recorded_recommendation_result(saved) == (True, Decimal('-18.9744'))
    finally:
        event.remove(engine, 'before_cursor_execute', record_writes)
        tasks = [router, *alert._symbol_workers.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        scoped.remove()
