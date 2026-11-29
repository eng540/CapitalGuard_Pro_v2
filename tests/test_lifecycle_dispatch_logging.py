"""Lifecycle error logs carry the exception type only: no message text, no traceback."""
import asyncio
import logging
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService

SECRET = "SECRET-bot-token-123456:ABCDEF"


def _life():
    return LifecycleService(repo=MagicMock(), notifier=MagicMock())


def _assert_clean(caplog, type_name):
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


def test_channel_reply_failure_logs_type_only(caplog):
    life = _life()
    life.notifier.post_notification_reply.side_effect = KeyError(SECRET)
    with caplog.at_level(logging.ERROR):
        asyncio.run(life._send_reply(1, 2, "hi"))
    _assert_clean(caplog, "KeyError")
