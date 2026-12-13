"""Local design experiment: a legacy LifecycleService unaware of a DB write gate."""
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import OrderTypeEnum, Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


@pytest.fixture
def gates(factory):
    admin = factory.kw['bind']
    with factory.begin() as s:
        assert s.scalar(text("select inet_server_addr() is null and current_setting('listen_addresses')=''"))
        for name in ('fixture_legacy', 'fixture_v5c'):
            exists = s.scalar(text('select count(*) from pg_roles where rolname=:name'), {'name':name})
            if not exists:
                s.execute(text(f'create role {name} login nosuperuser nocreaterole nocreatedb'))
            s.execute(text(f'grant usage on schema public to {name}'))
            s.execute(text(f'grant select on all tables in schema public to {name}'))
            s.execute(text(f'grant update on recommendations to {name}'))
            s.execute(text(f'grant insert on recommendation_events to {name}'))
            s.execute(text(f'grant usage,select on all sequences in schema public to {name}'))
        s.execute(text('create table if not exists fixture_v5c_cohort (id int primary key)'))
        s.execute(text('truncate fixture_v5c_cohort'))
        s.execute(text('grant select on fixture_v5c_cohort to fixture_legacy,fixture_v5c'))
        owner = UserRepository(s).find_or_create(telegram_id=5859951, first_name='Fixture')
        rows = [Recommendation(public_ref=f'fixture-gate-{n}', analyst_id=owner.id, asset='BTCUSDT', side='LONG',
                               entry=100, stop_loss=90, targets=[{'price':'120','close_percent':100}],
                               status=RecommendationStatusEnum.ACTIVE, order_type=OrderTypeEnum.LIMIT)
                for n in (1,2)]
        s.add_all(rows); s.flush()
        ids = tuple(row.id for row in rows)
        s.execute(text('insert into fixture_v5c_cohort values (:id)'), {'id':ids[0]})
        s.execute(text("""create or replace function fixture_prevent_legacy_write() returns trigger language plpgsql as $$
          declare rec_id int;
          begin
            rec_id := (to_jsonb(new) ->> tg_argv[0])::int;
            if current_user <> 'fixture_v5c' and exists (select 1 from fixture_v5c_cohort where id=rec_id) then
              raise exception 'fixture policy excludes this writer' using errcode='42501';
            end if;
            return new;
          end
        $$"""))
        s.execute(text('create trigger fixture_v5c_rec_gate before update on recommendations '
                       "for each row execute function fixture_prevent_legacy_write('id')"))
        s.execute(text('create trigger fixture_v5c_event_gate before insert on recommendation_events '
                       "for each row execute function fixture_prevent_legacy_write('recommendation_id')"))
    old = create_engine(admin.url.set(username='fixture_legacy'))
    new = create_engine(admin.url.set(username='fixture_v5c'))
    try:
        yield sessionmaker(bind=old, expire_on_commit=False), sessionmaker(bind=new, expire_on_commit=False), ids
    finally:
        old.dispose(); new.dispose()
        with factory.begin() as s:
            s.execute(text('drop trigger fixture_v5c_event_gate on recommendation_events'))
            s.execute(text('drop trigger fixture_v5c_rec_gate on recommendations'))
            s.execute(text('drop function fixture_prevent_legacy_write()'))


@pytest.mark.asyncio
async def test_legacy_close_unaware_of_database_gate_holds_one_cohort_and_allows_the_other(gates):
    legacy, v5c, (held, ordinary) = gates
    outbox = Mock()
    life = LifecycleService(RecommendationRepository(), Mock(), outbox_service=outbox)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life.alert_service = None
    with legacy() as s:
        assert s.scalar(text('select current_user')) == 'fixture_legacy'
        with pytest.raises(DBAPIError, match='fixture policy excludes this writer'):
            await life.close_recommendation_async(held, None, Decimal(90), s, reason='SL_HIT')
        s.rollback()
        outbox.enqueue_operation.assert_not_called()
        assert s.get(Recommendation, held).status is RecommendationStatusEnum.ACTIVE
        assert s.scalar(text('select count(*) from recommendation_events where recommendation_id=:id'), {'id':held}) == 0
        await life.close_recommendation_async(ordinary, None, Decimal(90), s, reason='SL_HIT')
        outbox.enqueue_operation.assert_called_once()
        assert s.get(Recommendation, ordinary).status is RecommendationStatusEnum.CLOSED
    with v5c.begin() as s:
        assert s.scalar(text('select current_user')) == 'fixture_v5c'
        target = s.get(Recommendation, held)
        target.stop_loss = Decimal(95)
    with legacy() as s:
        assert s.get(Recommendation, held).stop_loss == 95
        with pytest.raises(DBAPIError, match='fixture policy excludes this writer'):
            s.execute(text("insert into recommendation_events(recommendation_id,event_type,event_data) "
                           "values (:id,'TP1_HIT','{}')"), {'id':held})
        s.rollback()
        assert s.scalar(text('select count(*) from recommendation_events where recommendation_id=:id'), {'id':held}) == 0


@pytest.mark.asyncio
async def test_old_editor_cannot_change_terms_on_the_held_cohort(gates):
    legacy, _, (held, ordinary) = gates
    outbox = Mock()
    life = LifecycleService(RecommendationRepository(), Mock(), outbox_service=outbox)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    with legacy() as s:
        with pytest.raises(DBAPIError, match='fixture policy excludes this writer'):
            await life.update_sl_for_user_async(held, None, Decimal(95), s)
        s.rollback()
        assert not outbox.enqueue_operation.called
        assert s.get(Recommendation, held).stop_loss == 90
        await life.update_sl_for_user_async(ordinary, None, Decimal(95), s)
        assert s.get(Recommendation, ordinary).stop_loss == 95
        outbox.enqueue_operation.assert_called_once()


def test_cohort_admission_rechecks_status_after_an_inflight_legacy_transaction(gates, factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    legacy, _, (_, ordinary) = gates
    entered = Event()

    def admit():
        with factory.begin() as s:
            s.execute(text("set local lock_timeout='5s'"))
            entered.set()
            row = s.query(Recommendation).filter_by(id=ordinary).with_for_update().one()
            if row.status is not RecommendationStatusEnum.ACTIVE:
                return False
            s.execute(text('insert into fixture_v5c_cohort values (:id)'), {'id':ordinary})
            return True

    with ThreadPoolExecutor(1) as workers:
        with legacy.begin() as s:
            row = s.query(Recommendation).filter_by(id=ordinary).with_for_update().one()
            row.status = RecommendationStatusEnum.CLOSED
            s.flush()
            future = workers.submit(admit)
            assert entered.wait(4) and not future.done()
        assert future.result(6) is False
    with factory() as s:
        assert s.scalar(text('select count(*) from fixture_v5c_cohort where id=:id'), {'id':ordinary}) == 0


@pytest.mark.asyncio
async def test_real_native_close_coexists_with_held_legacy_close(gates, factory, monkeypatch):
    from contextlib import nullcontext
    from dataclasses import replace
    from datetime import datetime, timezone

    from capitalguard.application.services import publication_outbox_service
    from capitalguard.application.services.native_result_writer import evaluation_terms_digest
    from capitalguard.application.services.qualified_native_result import stage_qualified_exit
    from capitalguard.domain.native_result_intake import Status
    from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationEvent
    from tests.test_v5_c_qualified_native_writer_20261212 import CLAIM, SCOPE
    from tests.test_v5_c_recommendation_writer_20261212 import E

    old, new, (held, ordinary) = gates
    old_outbox = Mock()
    life = LifecycleService(RecommendationRepository(), Mock(), outbox_service=old_outbox)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life.alert_service = None
    with old() as s:
        with pytest.raises(DBAPIError, match='fixture policy excludes this writer'):
            await life.close_recommendation_async(held, None, Decimal(90), s, reason='SL_HIT')
        s.rollback()
    old_outbox.enqueue_operation.assert_not_called()

    with factory() as s:
        row = s.get(Recommendation, held)
        identity = replace(SCOPE.contract.identity, reference=row.public_ref)
        scope = replace(SCOPE, contract=replace(SCOPE.contract, identity=identity),
                        accepted_terms=evaluation_terms_digest(row))
    intent = replace(E, recommendation=identity, price=Decimal(90), original_share=Decimal(100))
    claim = replace(CLAIM, evidence=replace(CLAIM.evidence, identity=identity), intent=intent,
                    evaluated_terms=scope.accepted_terms)

    def stage(s):
        return stage_qualified_exit(s, scope=scope, intent=intent, claim=claim,
                                    closed_at=datetime(2026, 12, 13, tzinfo=timezone.utc),
                                    record_notice_intent=True)

    with new() as s:
        assert stage(s).status is Status.READY
        s.rollback()
    with factory() as s:
        assert s.get(Recommendation, held).status is RecommendationStatusEnum.ACTIVE
        assert s.query(RecommendationEvent).count() == 0
    with new.begin() as s:
        assert stage(s).status is Status.READY
    with new.begin() as s:
        assert stage(s).status is Status.DUPLICATE
    with factory() as s:
        assert s.get(Recommendation, ordinary).status is RecommendationStatusEnum.ACTIVE
        assert s.get(Recommendation, held).status is RecommendationStatusEnum.CLOSED
        event = s.query(RecommendationEvent).one()
        assert event.recommendation_id == held
        assert event.event_data['notice_intent']['state'] == 'AWAITING_ROUTING'
        assert s.query(PublicationDelivery).count() == 0
        notifier = Mock()
        monkeypatch.setattr(publication_outbox_service, 'session_scope', lambda: nullcontext(s))
        outbox = publication_outbox_service.PublicationOutboxService(RecommendationRepository(), notifier)
        assert await outbox.process_due_once() == 0
        assert notifier.mock_calls == []
