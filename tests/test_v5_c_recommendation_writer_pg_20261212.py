"""Race the candidate writer on PostgreSQL, restricted to the disposable CI harness."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_v5_c_recommendation_writer_20261212 import C, E
from capitalguard.application.services.native_result_writer import stage_partial
from capitalguard.domain.native_result_intake import Evidence, Status
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository


def test_candidate_partial_uses_actual_row_lock_for_concurrent_retry(factory):
    with factory.begin() as session:
        owner = UserRepository(session).find_or_create(telegram_id=7982111, first_name='Fixture')
        session.add(Recommendation(public_ref=C.identity.reference, analyst_id=owner.id,
                                   asset='BTCUSDT', side='LONG', entry=100, stop_loss=90,
                                   targets=[], status=RecommendationStatusEnum.ACTIVE))
    barrier = Barrier(2)

    def submit():
        with factory.begin() as session:
            session.execute(text("set local lock_timeout='6s'"))
            session_id = session.scalar(text('select pg_backend_pid()'))
            barrier.wait(6)
            return session_id, stage_partial(session, contract=C, intent=E, evidence=Evidence.PROVEN).status

    with ThreadPoolExecutor(2) as pool:
        first, second = (pool.submit(submit) for _ in range(2))
        a, b = first.result(10), second.result(10)
    assert a[0] != b[0] and {a[1], b[1]} == {Status.READY, Status.DUPLICATE}
    with factory() as session:
        assert session.query(Recommendation).one().open_size_percent == 75
        assert session.query(RecommendationEvent).one().event_data['price'] == '120'


def test_partial_and_terminal_cannot_both_spend_same_original_share(factory):
    from dataclasses import replace
    from datetime import datetime, timezone
    from capitalguard.application.services.native_result_writer import stage_final

    with factory.begin() as session:
        owner = UserRepository(session).find_or_create(telegram_id=7982111, first_name='Fixture')
        session.add(Recommendation(public_ref=C.identity.reference, analyst_id=owner.id,
                                   asset='BTCUSDT', side='LONG', entry=100, stop_loss=90,
                                   targets=[], status=RecommendationStatusEnum.ACTIVE))
    barrier = Barrier(2)
    final = replace(E, key='finish', price=type(E.price)(90), original_share=4 * E.original_share)
    when = datetime(2026, 12, 12, tzinfo=timezone.utc)

    def submit(terminal):
        with factory.begin() as session:
            session.execute(text("set local lock_timeout='6s'"))
            pid = session.scalar(text('select pg_backend_pid()'))
            barrier.wait(6)
            if terminal:
                result = stage_final(session, contract=C, intent=final, evidence=Evidence.PROVEN, closed_at=when)
            else:
                result = stage_partial(session, contract=C, intent=E, evidence=Evidence.PROVEN)
            return pid, result.status, result.reason

    with ThreadPoolExecutor(2) as pool:
        partial_future, final_future = pool.submit(submit, False), pool.submit(submit, True)
        partial, terminal = partial_future.result(10), final_future.result(10)
    assert partial[0] != terminal[0]
    assert {partial[1], terminal[1]} == {Status.READY, Status.REJECTED}
    with factory() as session:
        row = session.query(Recommendation).one()
        event = session.query(RecommendationEvent).one()
        if partial[1] is Status.READY:
            assert terminal[2] == 'NOT_REMAINING_SHARE'
            assert row.open_size_percent == 75 and row.status is RecommendationStatusEnum.ACTIVE
            assert event.event_data['key'] == E.key
        else:
            assert partial[2] == 'NOT_ACTIVE'
            assert row.open_size_percent == 0 and row.status is RecommendationStatusEnum.CLOSED
            assert event.event_data['key'] == final.key and row.exit_price == 90


def test_matching_final_requests_stage_one_unrouted_notice_under_concurrency(factory):
    from dataclasses import replace
    from datetime import datetime, timezone
    from decimal import Decimal
    from capitalguard.application.services.native_result_writer import stage_final
    from capitalguard.infrastructure.db.models import PublicationDelivery

    with factory.begin() as session:
        owner = UserRepository(session).find_or_create(telegram_id=7982111, first_name='Fixture')
        session.add(Recommendation(public_ref=C.identity.reference, analyst_id=owner.id,
                                   asset='BTCUSDT', side='LONG', entry=100, stop_loss=90,
                                   targets=[], status=RecommendationStatusEnum.ACTIVE))
    barrier = Barrier(2)
    final = replace(E, key='finish-notice', price=Decimal('90'), original_share=Decimal('100'))
    when = datetime(2026, 12, 12, tzinfo=timezone.utc)

    def submit():
        with factory.begin() as session:
            session.execute(text("set local lock_timeout='6s'"))
            pid = session.scalar(text('select pg_backend_pid()'))
            barrier.wait(6)
            return pid, stage_final(session, contract=C, intent=final, evidence=Evidence.PROVEN,
                                    closed_at=when, record_notice_intent=True).status

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(submit) for _ in range(2)]
        first, second = [f.result(10) for f in futures]
    assert first[0] != second[0] and {first[1], second[1]} == {Status.READY, Status.DUPLICATE}
    with factory() as session:
        event = session.query(RecommendationEvent).one().event_data
        assert event['notice_intent']['state'] == 'AWAITING_ROUTING'
        assert len(event['notice_intent']['key']) == 64
        assert Decimal(event['weighted_closed_original_size_return_pct']) == Decimal('-10')
        assert session.query(Recommendation).one().status is RecommendationStatusEnum.CLOSED
        assert session.query(PublicationDelivery).count() == 0
