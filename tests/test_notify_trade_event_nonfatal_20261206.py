# tests/test_notify_trade_event_nonfatal_20261206.py
"""_notify_trade_event is non-fatal by contract.

After the F-20 reorder the notification runs after the commit, so a failure
inside it (identity lookup, text build, send) must not propagate to a caller
whose change already committed. The whole body is wrapped like
_notify_user_trade_update. Removing the wrapper fails both tests.
"""
import logging
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db import uow
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum as UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

from tests.test_reconcile_independent_session import registry  # noqa: F401

pytestmark = pytest.mark.asyncio

D = Decimal


def _service():
    notifier = MagicMock()
    notifier.send_private_text = AsyncMock()
    return LifecycleService(repo=RecommendationRepository(), notifier=notifier)


def _broken_identity(self, session, trade):
    raise RuntimeError("identity lookup exploded")


async def test_notify_trade_event_swallows_internal_failure(registry, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr(LifecycleService, "_trade_identity_context", _broken_identity)
    service = _service()
    with uow.session_scope() as s:
        user = UserRepository(s).find_or_create(telegram_id=4221, first_name="NT")
        s.flush()
        trade = UserTrade(
            user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
            targets=[{"price": "110", "close_percent": 100.0}],
            status=UserTradeStatus.ACTIVATED, open_size_percent=D("100"),
        )
        s.add(trade)
        s.flush()
        with caplog.at_level(logging.ERROR):
            await service._notify_trade_event(s, trade, "🛑 Stop Loss Hit", "detail")  # must not raise
    assert "error_type=RuntimeError" in caplog.text
    service.notifier.send_private_text.assert_not_called()


async def test_sl_hit_close_still_commits_when_notification_fails(registry, monkeypatch):  # noqa: F811
    monkeypatch.setattr(LifecycleService, "_trade_identity_context", _broken_identity)
    service = _service()
    with uow.session_scope() as s:
        user = UserRepository(s).find_or_create(telegram_id=4222, first_name="NT2")
        s.flush()
        trade = UserTrade(
            user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
            targets=[{"price": "110", "close_percent": 100.0}],
            status=UserTradeStatus.ACTIVATED, open_size_percent=D("100"),
        )
        s.add(trade)
        s.flush()
        trade_id = trade.id
    await service.process_user_trade_sl_hit_event(trade_id, D("90"))  # must not raise despite the broken notify
    with uow.independent_read_session() as reader:
        row = reader.get(UserTrade, trade_id)
        assert row.status == UserTradeStatus.CLOSED
        assert float(row.close_price) == 90.0
