"""The shared Spot switch must not backdate another cohort on its first input."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus as U
from capitalguard.infrastructure.db.models import RecommendationStatusEnum as R
from tests.test_alert_loop_lifecycle_e2e import TP2, _Env
from tests.test_reconcile_independent_session import registry  # noqa: F401

BOUNDARY = datetime(2026, 12, 16, 14, 35, tzinfo=timezone.utc)


def _enabled(monkeypatch):
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2026-12-16T14:35:00Z')


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['PERSONAL', 'WATCH'])
@pytest.mark.parametrize('old', [True, False])
async def test_spot_user_trade_first_tick_is_held_before_strategy_and_writer(registry, monkeypatch, kind, old):
    _enabled(monkeypatch)
    env = _Env(registry, 'LONG', R.ACTIVE, '100', '90', TP2, True)
    at = BOUNDARY - timedelta(seconds=1) if old else BOUNDARY
    trade = UserTrade(user_id=env.rec().analyst_id, asset='BTCUSDT', side='LONG', entry=Decimal(100),
                      stop_loss=Decimal(90), targets=TP2, status=U.WATCHLIST, tracking_kind=kind,
                      market='Spot', market_assumed=False, created_at=at)
    env.s.add(trade)
    env.s.commit()
    trade_id = trade.id
    await env.start()
    try:
        assert any(t['id'] == trade_id for t in env.svc.active_triggers['BTCUSDT:Spot'])
        generation, roster = env.svc.spot_cutover_inventory()
        assert generation > 0 and [r['cohort'] for r in roster] == [
            'WATCH' if kind == 'WATCH' else 'PERSONAL_USER_TRADE']
        assert roster[0]['id'] == trade_id and roster[0]['created_at'] == at.isoformat()
        assert env.svc.scalar_spot_reconciliation_held_count() == 0
        assert env.svc.other_spot_cutover_held_count() == int(old)
        await env.feed('85', '88', key='BTCUSDT:Spot')
        if old:  # replaying/resuming with a rebuilt index does not pick a new boundary
            assert await env.svc.build_triggers_index()
            await env.feed('85', '88', key='BTCUSDT:Spot')
        env.s.expire_all()
        row = env.s.get(UserTrade, trade_id)
        assert bool(row.events) is (not old)
        expected = U.WATCHLIST if old else (U.CANCELLED if kind == 'WATCH' else U.CLOSED)
        assert row.status == expected
        assert len(row.events) == (0 if old else 1)
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('ingress', ['tick', 'plan_candle_ready'])
@pytest.mark.parametrize('old', [True, False])
async def test_spot_plan_ordinary_and_candle_control_never_reach_writer_before_cutoff(registry, monkeypatch, ingress, old):
    _enabled(monkeypatch)
    env = _Env(registry, 'LONG', R.ACTIVE, '100', '90', TP2, True, market='Spot')
    row = env.rec()
    row.native_order_kind = 'PLAN'
    row.native_acceptance_revision = 'telegram-plan:guard-fixture'
    row.created_at = BOUNDARY - timedelta(seconds=1) if old else BOUNDARY
    env.s.commit()
    owner = SimpleNamespace(due_for_write=Mock(return_value=True), recover_slice=AsyncMock(return_value=None))
    env.svc.streamer = SimpleNamespace(plan_evidence=SimpleNamespace(for_item=lambda _: owner))
    fence = Mock(return_value=None)
    monkeypatch.setattr(env.life, 'bind_live_plan_fence', fence)
    await env.start()
    try:
        if ingress == 'tick':
            await env.feed('85', '88', key='BTCUSDT:Spot')
        else:
            await env.svc.price_queue.put({'control': ingress, 'symbol': 'BTCUSDT', 'market': 'Spot'})
            await asyncio.wait_for(env.svc.price_queue.join(), 5)
            await asyncio.wait_for(env.svc._symbol_queues['BTCUSDT:Spot'].join(), 5)
        assert owner.recover_slice.await_count == (0 if old else 1)
        assert fence.call_count == (0 if old else 1)
        assert env.types() == [] and env.deliveries() == []
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['admin-private', 'admin-group', 'other-private'])
async def test_inventory_never_leaves_the_existing_private_admin_boundary(monkeypatch, who):
    from capitalguard.interfaces.telegram import admin_commands, helpers

    monkeypatch.setattr(admin_commands.settings, 'TELEGRAM_ADMIN_CHAT_ID', '77')
    read_index = Mock(return_value=(9, [{'cohort': 'PLAN', 'id': 40, 'market': 'Spot', 'status': 'PENDING',
                                         'order_kind': 'PLAN', 'created_at': BOUNDARY.isoformat(),
                                         'plan_scope_verified': True}]))
    monkeypatch.setattr(helpers, 'get_service', Mock(return_value=SimpleNamespace(
        alert_service=SimpleNamespace(spot_cutover_inventory=read_index))))
    send = AsyncMock()
    update = SimpleNamespace(effective_chat=SimpleNamespace(type='group' if who == 'admin-group' else 'private'),
                             effective_user=SimpleNamespace(id=77 if who.startswith('admin') else 78),
                             effective_message=SimpleNamespace(reply_text=send))
    await admin_commands.close_stale_recommendations_cmd(update, SimpleNamespace(args=['spot_inventory']))
    if who != 'admin-private':
        read_index.assert_not_called()
        send.assert_not_awaited()
        return
    read_index.assert_called_once_with()
    send.assert_awaited_once()
    text = send.await_args.args[0]
    assert 'SCALAR_RECOMMENDATION=0, PLAN=1' in text and 'PLAN #40 · Spot · PENDING · PLAN' in text
    assert 'index_generation=9' in text and 'plan_scope=VERIFIED' in text
