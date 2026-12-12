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
