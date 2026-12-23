"""Disposable PostgreSQL proofs for the PARTIAL resume claim fence.

1. Expired-claim takeover vs a fresh reservation for the same actor:
   exactly one may hold the one-per-account slot, forced in BOTH
   directions (each contender is made to take the shared capacity lock
   first while the other contends), never merely raced once.
2. The claim/entry fence waits never block the Core event loop: while
   the actual job-row lock is held by another transaction, a health
   probe completes and the sweep/entry task is still waiting
   (held-event assertion, not a final tick count).
"""
import asyncio
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_scope import PublicChannelSource
from capitalguard.infrastructure.db.models import User
from capitalguard.infrastructure.db.models.channel_audit_retry_job import (
    ChannelAuditRetryJob,
)
from tests.test_publication_outbox_pg_concurrency import pg_engine, pg_url  # noqa: F401

SOURCE = PublicChannelSource.from_input("https://t.me/pg_retry_source")


@pytest.fixture(autouse=True)
def clear_audit_batches(pg_engine):
    with pg_engine.begin() as connection:
        connection.execute(text(
            "TRUNCATE channel_audit_retry_jobs, historical_import_batches, users CASCADE"))


def _sessions(pg_engine):
    factory = sessionmaker(pg_engine)

    @contextmanager
    def sessions():
        with factory.begin() as session:
            yield session

    return sessions


def _setup_expired_claim(sessions, *, telegram_user_id=823_990):
    """FINISHED batch whose CLAIMED resume lease has already expired."""
    now = datetime.now(timezone.utc)
    with sessions() as session:
        user = User(telegram_user_id=telegram_user_id)
        session.add(user)
        session.flush()
        actor_id = user.id
        batch = audit.reserve_public_audit(session, actor_id=actor_id, source=SOURCE)
        batch_id = batch.id
        audit._set_meta(batch, phase="FINISHED", scope_complete=True)
        batch.created_at = now - timedelta(minutes=11)
        session.add(ChannelAuditRetryJob(
            batch_id=batch_id, actor_id=actor_id, status="CLAIMED",
            receipt_ids=[], next_attempt_at=now - timedelta(minutes=30),
            lease_until=now - timedelta(seconds=1), claim_token="dead-worker"))
    return actor_id, batch_id


@pytest.mark.parametrize("winner", ["takeover", "reserve"])
def test_pg_expired_takeover_and_reservation_forced_both_directions(
        pg_engine, monkeypatch, winner):
    sessions = _sessions(pg_engine)
    actor_id, batch_id = _setup_expired_claim(sessions)

    # Force the direction: the named contender takes the shared capacity
    # lock first and holds its admission transaction open while the other
    # contender actually contends against it.
    entered = threading.Event()
    release = threading.Event()
    original_lock = audit._lock_public_audit_capacity

    def gated_lock(session):
        original_lock(session)
        if threading.current_thread().name == winner:
            entered.set()
            assert release.wait(15)

    monkeypatch.setattr(audit, "_lock_public_audit_capacity", gated_lock)
    outcomes = {}

    def takeover():
        outcomes["takeover"] = audit.claim_due_audit_retry(
            sessions, batch_id=batch_id) is not None

    def reserve():
        try:
            with sessions() as session:
                audit.reserve_public_audit(session, actor_id=actor_id, source=SOURCE)
            outcomes["reserve"] = True
        except audit.ChannelAuditBusy:
            outcomes["reserve"] = False

    contenders = {"takeover": takeover, "reserve": reserve}
    loser = "reserve" if winner == "takeover" else "takeover"
    winner_thread = threading.Thread(target=contenders[winner], name=winner)
    loser_thread = threading.Thread(target=contenders[loser], name=loser)
    winner_thread.start()
    assert entered.wait(15), "winner never took the capacity lock"
    loser_thread.start()
    loser_thread.join(15)
    assert not loser_thread.is_alive(), "loser never resolved under contention"
    # The loser resolved while the winner still held admission: it lost.
    assert outcomes[loser] is False
    release.set()
    winner_thread.join(15)
    assert not winner_thread.is_alive()
    assert outcomes[winner] is True


def _hold_job_row(pg_engine, batch_id):
    connection = pg_engine.connect()
    transaction = connection.begin()
    connection.execute(text(
        "SELECT id FROM channel_audit_retry_jobs WHERE batch_id = :batch_id"
        " FOR UPDATE"), {"batch_id": batch_id})
    return connection, transaction


async def _probe_while_held(task):
    """Health probe completes while the fence wait is still held."""
    await asyncio.sleep(0.5)
    assert not task.done(), "fence wait resolved before the lock was released"
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.05)
        ticks += 1
    assert ticks == 5  # the loop stayed responsive during the held wait
    assert not task.done()


def test_pg_claim_fence_wait_never_blocks_event_loop(pg_engine):
    sessions = _sessions(pg_engine)
    _actor_id, batch_id = _setup_expired_claim(sessions)

    async def extractor(text_value, _actor):  # never called: no due rows
        raise AssertionError("extractor must not run for an empty resume")

    async def scenario():
        connection, transaction = _hold_job_row(pg_engine, batch_id)
        try:
            sweep = asyncio.create_task(audit.resume_due_audit_retries(
                sessions=sessions, extractor=extractor))
            await _probe_while_held(sweep)
        finally:
            transaction.commit()
            connection.close()
        assert await asyncio.wait_for(sweep, 20) == 1

    asyncio.run(scenario())
    with sessions() as session:
        job = session.query(ChannelAuditRetryJob).filter_by(batch_id=batch_id).one()
        assert job.status == "DONE"
        assert job.claim_token is None


def test_pg_entry_fence_wait_never_blocks_event_loop(pg_engine):
    sessions = _sessions(pg_engine)
    _actor_id, batch_id = _setup_expired_claim(sessions)
    claim = audit.claim_due_audit_retry(sessions, batch_id=batch_id)
    assert claim

    async def extractor(text_value, _actor):  # never called: no due rows
        raise AssertionError("extractor must not run for an empty resume")

    async def scenario():
        connection, transaction = _hold_job_row(pg_engine, batch_id)
        try:
            entry = asyncio.create_task(audit.execute_public_audit(
                batch_id, sessions=sessions, extractor=extractor,
                _resume_claim_token=claim["claim_token"]))
            await _probe_while_held(entry)
        finally:
            transaction.commit()
            connection.close()
        await asyncio.wait_for(entry, 20)

    asyncio.run(scenario())
    with sessions() as session:
        job = session.query(ChannelAuditRetryJob).filter_by(batch_id=batch_id).one()
        assert job.status == "DONE"
