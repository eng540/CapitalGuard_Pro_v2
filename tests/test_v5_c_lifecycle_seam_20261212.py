"""Characterize the existing close operation around the shared field application."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
from tests.test_financial_trading_reality_regression_matrix import _FakeRepo


@pytest.mark.asyncio
@pytest.mark.parametrize('pending_cancel', [False, True])
async def test_existing_close_event_order_and_retry(monkeypatch, pending_cancel):
    rec = SimpleNamespace(id=1, status=RecommendationStatusEnum.PENDING if pending_cancel else
                          RecommendationStatusEnum.ACTIVE, open_size_percent=Decimal(75),
                          exit_price=None, closed_at=None, profit_stop_active=True)
    order = []

    def check_fields():
        assert rec.status is RecommendationStatusEnum.CLOSED
        assert rec.closed_at is not None and rec.open_size_percent == 0 and not rec.profit_stop_active
        assert rec.exit_price == (None if pending_cancel else Decimal(110))

    def append(event):
        check_fields()
        order.append(('event', event.event_type, event.event_data))

    async def sync(_, row, event_type, payload, **kwargs):
        assert row is rec
        check_fields()
        order.append(('sync', event_type, payload, kwargs['mode']))

    async def remove(*args):
        order.append(('alert', args))

    async def notify(_, message, __, *, operation):
        order.append(('notify', message, operation))

    async def commit(*args, **kwargs):
        assert kwargs['rebuild_alerts'] is False
        order.append(('commit-and-dispatch',))

    service = LifecycleService(_FakeRepo(rec), SimpleNamespace())
    service.alert_service = SimpleNamespace(remove_single_trigger=remove)
    monkeypatch.setattr(service, '_sync_tracked_trades_from_recommendation', sync)
    monkeypatch.setattr(service, 'notify_reply', notify)
    monkeypatch.setattr(service, '_commit_and_dispatch', commit)
    session = SimpleNamespace(add=append)
    args = (1, None, Decimal(110), session, 'MANUAL_CLOSE')
    assert await service.close_recommendation_async(*args, rebuild_alerts=False) is rec
    event = 'PENDING_CANCELLED' if pending_cancel else 'FINAL_CLOSE'
    sync_event = 'SOURCE_CANCELLED' if pending_cancel else 'SOURCE_CLOSED'
    data = {'mode':'MANUAL', 'reason':'MANUAL_CLOSE'}
    if not pending_cancel:
        data['price'] = 110.0
    assert order[:3] == [('event', event, data), ('sync', sync_event, data, 'MANUAL'),
                         ('alert', ('recommendation', 1))]
    assert order[3][0] == 'notify' and order[3][2] == 'CLOSE'
    assert order[4:] == [('commit-and-dispatch',)]
    original_time = rec.closed_at
    assert await service.close_recommendation_async(*args, rebuild_alerts=False) is rec
    assert len(order) == 5 and rec.closed_at == original_time
