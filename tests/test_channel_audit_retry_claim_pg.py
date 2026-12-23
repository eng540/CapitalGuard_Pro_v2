"""Disposable PostgreSQL proof: expired-claim takeover vs new reservation.

Exactly one of (takeover of an expired CLAIMED resume, a fresh
reservation for the same actor) may hold the one-per-account slot when
they contend under the shared capacity lock.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Barrier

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


@pytest.fixture(autouse=True)
def clear_audit_batches(pg_engine):
    with pg_engine.begin() as connection:
        connection.execute(text(
            "TRUNCATE channel_audit_retry_jobs, historical_import_batches, users CASCADE"))


def test_pg_expired_takeover_and_reservation_exactly_one_wins(pg_engine):
    factory = sessionmaker(pg_engine)

    @contextmanager
    def sessions():
        with factory.begin() as session:
            yield session

    source = PublicChannelSource.from_input("https://t.me/pg_retry_source")
    now = datetime.now(timezone.utc)
    with sessions() as session:
        user = User(telegram_user_id=823_990)
        session.add(user)
        session.flush()
        actor_id = user.id
        batch = audit.reserve_public_audit(session, actor_id=actor_id, source=source)
        batch_id = batch.id
        audit._set_meta(batch, phase="FINISHED", scope_complete=True)
        batch.created_at = now - timedelta(minutes=11)
        session.add(ChannelAuditRetryJob(
            batch_id=batch_id, actor_id=actor_id, status="CLAIMED",
            receipt_ids=[], next_attempt_at=now - timedelta(minutes=30),
            lease_until=now - timedelta(seconds=1), claim_token="dead-worker"))
    together = Barrier(2)

    def takeover():
        together.wait(5)
        return audit.claim_due_audit_retry(sessions, batch_id=batch_id) is not None

    def reserve():
        together.wait(5)
        try:
            with sessions() as session:
                audit.reserve_public_audit(session, actor_id=actor_id, source=source)
            return True
        except audit.ChannelAuditBusy:
            return False

    with ThreadPoolExecutor(max_workers=2) as threads:
        outcomes = list(threads.map(lambda fn: fn(), (takeover, reserve)))
    assert sorted(outcomes) == [False, True]
