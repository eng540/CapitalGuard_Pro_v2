"""Real PostgreSQL: a DB error inside one follower's notice (after the source change committed) aborts the session's
new transaction. Does the next follower still get its notice? (#518 review note 2.)"""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


def _life(sent):
    from capitalguard.application.services.lifecycle_service import LifecycleService

    life = LifecycleService(repo=SimpleNamespace(), notifier=SimpleNamespace())

    async def send(user, txt):
        sent.append((user.telegram_user_id, txt))

    life._send_private_to_user = send
    return life


def _trade(user_id, tid, source_rec=None):
    return SimpleNamespace(
        user_id=user_id, id=tid, public_ref=f"TRD-{tid}", trader_sequence=None, source_recommendation_id=source_rec,
        source_type="DIRECT_INPUT", user=SimpleNamespace(user_code="USR-X"), watched_channel=None,
    )


def test_db_error_in_first_notice_does_not_lose_the_second(factory):
    from capitalguard.infrastructure.db.models import User

    s = factory()
    a = User(telegram_user_id=7001, user_type="TRADER", is_active=True)
    b = User(telegram_user_id=7002, user_type="TRADER", is_active=True)
    s.add_all([a, b])
    s.commit()  # a fresh transaction starts on the next statement, like after the lifecycle commit
    sent = []
    life = _life(sent)

    def poisoned_get(session, rec_id):
        session.execute(text("select 1/0"))  # real PG error: aborts the transaction

    life.repo = SimpleNamespace(get=poisoned_get)
    notices = [(_trade(a.id, 1, source_rec=99), "T1", "d1", "AUTO"), (_trade(b.id, 2), "T2", "d2", "AUTO")]
    s.info["cg_follower_notices"] = notices
    asyncio.run(life._flush_follower_notices(s))
    s.rollback()
    s.close()  # release locks so the next test's TRUNCATE does not wait
    assert [uid for uid, _ in sent] == [7002], sent  # follower 2 must still be told


def test_db_error_in_the_user_lookup_step_does_not_lose_the_second(factory):
    from capitalguard.infrastructure.db.models import User

    s = factory()
    a = User(telegram_user_id=7011, user_type="TRADER", is_active=True)
    b = User(telegram_user_id=7012, user_type="TRADER", is_active=True)
    s.add_all([a, b])
    s.commit()
    sent = []
    life = _life(sent)
    real_send = life._send_private_to_user

    async def send(user, txt):
        if user.telegram_user_id == 7011:
            s.execute(text("select 1/0"))  # DB error in the step that _notify_user_trade_update swallows itself
        await real_send(user, txt)

    life._send_private_to_user = send
    s.info["cg_follower_notices"] = [(_trade(a.id, 1), "T1", "d1", "AUTO"), (_trade(b.id, 2), "T2", "d2", "AUTO")]
    asyncio.run(life._flush_follower_notices(s))
    s.rollback()
    s.close()
    assert [uid for uid, _ in sent] == [7012], sent


def test_db_error_inside_an_outer_transaction_keeps_the_outer_work_and_the_next_notice(engine, factory):
    """Waffar note: the session joins an outer transaction (create_savepoint, as the test fixture and some callers do).
    The rollback after a failed notice then only unwinds the savepoint: the outer work survives and notice 2 is sent."""
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models import User

    setup = factory()
    a = User(telegram_user_id=7021, user_type="TRADER", is_active=True)
    b = User(telegram_user_id=7022, user_type="TRADER", is_active=True)
    setup.add_all([a, b])
    setup.commit()
    ids = (a.id, b.id)
    setup.close()

    conn = engine.connect()
    outer = conn.begin()
    try:
        s = sessionmaker(bind=conn, join_transaction_mode="create_savepoint")()
        marker = User(telegram_user_id=7023, user_type="TRADER", is_active=True)
        s.add(marker)
        s.commit()  # releases the savepoint; the outer transaction still holds the row
        sent = []
        life = _life(sent)

        def poisoned_get(session, rec_id):
            session.execute(text("select 1/0"))

        life.repo = SimpleNamespace(get=poisoned_get)
        s.info["cg_follower_notices"] = [(_trade(ids[0], 1, source_rec=99), "T1", "d1", "AUTO"), (_trade(ids[1], 2), "T2", "d2", "AUTO")]
        asyncio.run(life._flush_follower_notices(s))
        still_there = s.query(User).filter_by(telegram_user_id=7023).count()
        s.close()
    finally:
        outer.rollback()
        conn.close()
    assert [uid for uid, _ in sent] == [7022], sent
    assert still_there == 1  # the outer transaction's work was not rolled back by the notice failure
