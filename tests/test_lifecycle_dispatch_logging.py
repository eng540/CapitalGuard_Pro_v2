"""Lifecycle error logs only show safe types or state codes, never contents or tracebacks."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.orm import Session

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services import publication_outbox_service as _outbox
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation
from tests.test_reconcile_independent_session import registry  # noqa: F401 (independent storage reads)

SECRET = "SECRET-bot-token-123456:ABCDEF"


import contextlib

from capitalguard.application.services import lifecycle_service as _ls


class _Cap:
    def __init__(self):
        self.records = []

    @property
    def text(self):
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture
def caplog():
    """Handler attached to the module logger: other tests' logging config cannot hide records."""
    cap = _Cap()

    class _H(logging.Handler):
        def emit(self, record):
            cap.records.append(record)

    h = _H(level=logging.DEBUG)
    loggers = (_ls.logger, _outbox.logger)
    previous = [(lg, lg.level, lg.disabled) for lg in loggers]
    for lg, _, _ in previous:
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
        lg.disabled = False
    cap.at_level = lambda level: contextlib.nullcontext()
    yield cap
    for lg, level, disabled in previous:
        lg.removeHandler(h)
        lg.setLevel(level)
        lg.disabled = disabled


def _life():
    return LifecycleService(repo=MagicMock(), notifier=MagicMock())


def _assert_clean(caplog, type_name):
    assert caplog.records
    text = caplog.text
    assert SECRET not in text
    assert type_name in text
    assert all(r.exc_info is None and not r.exc_text for r in caplog.records)


def test_commit_and_dispatch_failure_logs_type_only_and_still_raises(caplog):
    session = MagicMock()
    session.commit.side_effect = RuntimeError(SECRET)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError):
            asyncio.run(_life()._commit_and_dispatch(session, object()))
    _assert_clean(caplog, "RuntimeError")
    session.rollback.assert_called_once()


def test_notify_user_trade_update_failure_logs_type_only(caplog):
    life = _life()

    async def boom(user, text):
        raise ValueError(SECRET)

    life._send_private_to_user = boom
    session = MagicMock()
    with caplog.at_level(logging.ERROR):
        asyncio.run(life._notify_user_trade_update(1, "hi", session))
    _assert_clean(caplog, "ValueError")


@pytest.mark.asyncio
async def test_channel_reply_failure_logs_durable_safe_state(registry, db_engine, monkeypatch, caplog):
    repo = RecommendationRepository()
    notifier = SimpleNamespace(post_notification_reply=AsyncMock(side_effect=KeyError(SECRET)))
    service = _outbox.PublicationOutboxService(repo, notifier)
    # Reserve a separate physical connection before either setup or the worker writes.
    # Do not start its read transaction until those writer scopes have exited.
    with db_engine.connect() as read_connection:
        independent_dbapi = read_connection.connection.dbapi_connection
        with registry() as setup:
            assert setup.connection().connection.dbapi_connection is not independent_dbapi
            rec = _recommendation(setup)
            rid = rec.id
            setup.add(PublishedMessage(recommendation_id=rid, telegram_channel_id=-1001, telegram_message_id=501))
            create, = service.enqueue_create_deliveries(setup, rid, [-1001])
            create.status, create.telegram_message_id = 'SENT', 501
            delivery, = service.enqueue_operation(setup, rid, [-1001], 'REPLY', 'event:1', {'text': 'hi'})
            did = delivery.id
            setup.commit()
        worker_sessions = []
        worker_connections = []
        real_scope = _outbox.session_scope

        @contextlib.contextmanager
        def observe_real_worker_scope():
            with real_scope() as worker_session:
                worker_sessions.append(worker_session)
                worker_connections.append(worker_session.connection().connection.dbapi_connection)
                yield worker_session

        monkeypatch.setattr(_outbox, 'session_scope', observe_real_worker_scope)
        result = await service._deliver_one(did, service._load_delivery_entity(rid))
        assert result['item']['error'] == 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED'
        assert worker_connections and all(conn is not independent_dbapi for conn in worker_connections)
        expected_terminal = ('FAILED', 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED', 1, None)
        with Session(bind=read_connection, autoflush=False) as inspector:
            assert all(inspector is not other for other in [setup, *worker_sessions])
            assert not inspector.in_transaction()
            saved = inspector.get(PublicationDelivery, did)
            assert (saved.status, saved.last_error, saved.attempts, saved.sent_at) == expected_terminal
        _assert_clean(caplog, 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED')
        restarted = _outbox.PublicationOutboxService(repo, notifier)
        assert await restarted.process_due_once() == 0
        # Unconfirmed: Telegram may already hold it, so even the explicit
        # re-publish path reports failed and never re-sends (outputs-C).
        retry = await restarted._deliver_one(did, restarted._load_delivery_entity(rid),
                                             allow_failed_retry=True)
        assert retry['bucket'] == 'failed'
        assert retry['item']['error'] == 'LIVE_LIFECYCLE_REPLY_UNCONFIRMED'
        with Session(bind=read_connection, autoflush=False) as inspector:
            assert all(inspector is not other for other in [setup, *worker_sessions])
            assert all(conn is not independent_dbapi for conn in worker_connections)
            saved = inspector.get(PublicationDelivery, did)
            assert (saved.status, saved.last_error, saved.attempts, saved.sent_at) == expected_terminal
    notifier.post_notification_reply.assert_awaited_once_with(-1001, 501, 'hi · #1', require_reply=True)


def test_missing_outbox_logs_and_never_bypasses_durable_claim(caplog):
    life = _life()
    life.repo.get.return_value = SimpleNamespace(public_ref='REC-1', analyst=None)
    life.repo.get_published_messages.return_value = [SimpleNamespace(telegram_channel_id=-1001)]
    asyncio.run(life.notify_reply(1, SECRET, MagicMock()))
    life.notifier.post_notification_reply.assert_not_called()
    _assert_clean(caplog, 'LIVE_LIFECYCLE_REPLY_OUTBOX_UNAVAILABLE')
