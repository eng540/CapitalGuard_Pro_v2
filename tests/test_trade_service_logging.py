"""trade_service error logs carry the exception type only: no message text, no traceback."""
import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import trade_service as ts
from capitalguard.application.services.trade_service import TradeService
from capitalguard.infrastructure.db.models import Recommendation, UserTrade

SECRET = "SECRET-bot-token-123456:ABCDEF"


class _Cap:
    """Handler attached straight to the module logger, so other tests' logging config cannot hide records."""
    def __init__(self):
        self.records = []

    @property
    def text(self):
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture
def caplog():
    cap = _Cap()

    class _H(logging.Handler):
        def emit(self, record):
            cap.records.append(record)

    h = _H(level=logging.DEBUG)
    lg = ts.logger
    old = (lg.level, lg.disabled, lg.propagate)
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    lg.disabled = False
    cap.at_level = lambda level: contextlib.nullcontext()
    yield cap
    lg.removeHandler(h)
    lg.setLevel(old[0])
    lg.disabled = old[1]


def _svc():
    s = TradeService(repo=MagicMock(), notifier=MagicMock(), market_data_service=MagicMock(),
                     price_service=MagicMock(), creation_service=MagicMock(), lifecycle_service=MagicMock())
    s.alert_service = MagicMock()
    return s


def _clean(caplog, type_name):
    assert SECRET not in caplog.text
    assert type_name in caplog.text
    assert caplog.records
    assert all(r.exc_info is None and not r.exc_text for r in caplog.records)


def test_commit_failure_logs_type_only_and_still_raises(caplog):
    s, session = _svc(), MagicMock()
    session.commit.side_effect = RuntimeError(SECRET)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError):
            asyncio.run(s._commit_and_dispatch(session, Recommendation()))
    _clean(caplog, "RuntimeError")
    session.rollback.assert_called_once()


def test_recommendation_alert_rebuild_failure_logs_type_only(caplog):
    s = _svc()
    s.alert_service.schedule_rebuild_index.side_effect = KeyError(SECRET)
    s.repo._to_entity.return_value = None
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s._commit_and_dispatch(MagicMock(), Recommendation()))
    _clean(caplog, "KeyError")


def test_recommendation_notify_failure_logs_type_only(caplog):
    s = _svc()
    s.repo._to_entity.return_value = MagicMock()
    s.notify_card_update = AsyncMock(side_effect=ValueError(SECRET))
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s._commit_and_dispatch(MagicMock(), Recommendation()))
    _clean(caplog, "ValueError")


def test_user_trade_alert_rebuild_failure_logs_type_only(caplog):
    s = _svc()
    s.alert_service.schedule_rebuild_index.side_effect = OSError(SECRET)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s._commit_and_dispatch(MagicMock(), UserTrade()))
    _clean(caplog, "OSError")


def _entity():
    e = MagicMock()
    e.is_shadow = False
    e.id = 7
    return e


def test_card_update_notifier_task_failure_logs_type_only(caplog):
    s = _svc()
    s.repo.get_published_messages.return_value = [MagicMock()]
    s.notifier.edit_recommendation_card_by_ids = AsyncMock(side_effect=ConnectionError(SECRET))
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s.notify_card_update(_entity(), MagicMock()))
    _clean(caplog, "ConnectionError")


def test_card_update_fetch_failure_logs_type_only(caplog):
    s = _svc()
    s.repo.get_published_messages.side_effect = LookupError(SECRET)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s.notify_card_update(_entity(), MagicMock()))
    _clean(caplog, "LookupError")


def test_private_notification_failure_logs_type_only(caplog, monkeypatch):
    s = _svc()

    @contextlib.contextmanager
    def boom():
        raise TimeoutError(SECRET)
        yield

    monkeypatch.setattr(ts, "independent_read_session", boom)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(s._notify_user_trade_update(1, "hi"))
    _clean(caplog, "TimeoutError")


def test_background_publish_is_a_delegate_to_the_single_activation_path():
    """P1: the TradeService copy (direct publish, no symbol announce) is gone. Its crash logging now lives in
    CreationService.background_publish_and_index; see tests/test_p1_unified_activation_20261206.py."""
    s = _svc()
    s.creation_service = MagicMock()
    s.creation_service.background_publish_and_index = AsyncMock(return_value="done")
    out = asyncio.run(s.background_publish_and_index(1, 2, {5}))
    assert out == "done"
    s.creation_service.background_publish_and_index.assert_awaited_once_with(rec_id=1, user_db_id=2, target_channel_ids={5})
