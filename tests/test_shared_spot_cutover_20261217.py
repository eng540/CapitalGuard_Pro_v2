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
    from capitalguard.infrastructure.db import uow

    monkeypatch.setattr(admin_commands.settings, 'TELEGRAM_ADMIN_CHAT_ID', '77')
    no_db = Mock(side_effect=AssertionError('inventory opened DB'))
    monkeypatch.setattr(uow, 'independent_read_session', no_db)
    monkeypatch.setattr(uow, 'independent_write_session', no_db)
    monkeypatch.setattr(uow, 'session_scope', no_db)
    read_index = Mock(return_value=[{'cohort': 'PLAN', 'id': 40, 'market': 'Spot', 'status': 'PENDING',
                                    'kind': 'LIVE_PLAN', 'asset': 'SHOULD_NOT_LEAK', 'created_at': 'NOT_IN_OUTPUT',
                                    'owner_id': 'NOT_IN_OUTPUT'}])
    monkeypatch.setattr(helpers, 'get_service', Mock(return_value=SimpleNamespace(
        alert_service=SimpleNamespace(spot_cutover_inventory=read_index))))
    send = AsyncMock()
    update = SimpleNamespace(effective_chat=SimpleNamespace(type='group' if who == 'admin-group' else 'private'),
                             effective_user=SimpleNamespace(id=77 if who.startswith('admin') else 78),
                             effective_message=SimpleNamespace(reply_text=send))
    await admin_commands.close_stale_recommendations_cmd(update, SimpleNamespace(args=['spot_inventory']))
    no_db.assert_not_called()
    if who != 'admin-private':
        read_index.assert_not_called()
        send.assert_not_awaited()
        return
    read_index.assert_called_once_with()
    send.assert_awaited_once()
    text = send.await_args.args[0]
    assert text.splitlines() == [
        'جرد Spot (قراءة فقط) · SCALAR_RECOMMENDATION=0, PLAN=1, LIVE_PLAN=1, UNAVAILABLE_PLAN_SCOPE=0, '
        'NATIVE_RECOMMENDATION=0, PERSONAL_USER_TRADE=0, WATCH=0',
        '#40 · Spot · PENDING · PLAN/LIVE_PLAN',
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('revision,old,visible,expected_calls', [
    ('reviewed-breakout:fixture', True, True, 0),
    ('reviewed-breakout:fixture', False, True, 1),
    ('spot-paper-v1:' + 'a' * 32, True, False, 0),
])
async def test_other_native_spot_stays_with_its_existing_owner_and_paper_stays_outside(
        registry, monkeypatch, revision, old, visible, expected_calls):
    _enabled(monkeypatch)
    env = _Env(registry, 'LONG', R.ACTIVE, '100', '90', TP2, True, market='Spot')
    row = env.rec()
    row.native_order_kind = 'BREAKOUT'
    row.native_acceptance_revision = revision
    row.created_at = BOUNDARY - timedelta(seconds=1) if old else BOUNDARY
    env.s.commit()
    recover = AsyncMock(return_value=None)
    env.svc.native_stage_b_evidence_owner = SimpleNamespace(recover=recover)
    await env.start()
    try:
        rows = env.svc.spot_cutover_inventory()
        assert rows == ([{'cohort': 'NATIVE_RECOMMENDATION', 'id': env.rec_id, 'market': 'Spot',
                          'status': 'ACTIVE', 'kind': 'BREAKOUT'}] if visible else [])
        assert env.svc.other_spot_cutover_held_count() == int(old and visible)
        await env.feed('85', '88', key='BTCUSDT:Spot')
        assert recover.await_count == expected_calls
        assert env.types() == [] and env.deliveries() == []
    finally:
        await env.stop()
