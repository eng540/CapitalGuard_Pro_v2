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
@pytest.mark.parametrize('kind', ['PERSONAL', 'WATCH', None])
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
        trigger, = [t for t in env.svc.active_triggers['BTCUSDT:Spot'] if t['id'] == trade_id]
        created = trigger['created_at']
        assert created.replace(tzinfo=timezone.utc) == at
        generation, rows = env.svc.spot_cutover_inventory()
        assert generation == env.svc._index_generation > 0
        cohort = 'WATCH' if kind == 'WATCH' else 'PERSONAL_USER_TRADE'
        assert rows == [dict(cohort=cohort, id=trade_id, market='Spot', status='WATCHLIST', kind='LIMIT')]
        assert env.svc.scalar_spot_reconciliation_held_count() == 0
        assert env.svc.other_spot_cutover_held_count() == int(old)
        await env.feed('85', '88', key='BTCUSDT:Spot')
        if old:  # replaying/resuming with a rebuilt index does not pick a new boundary
            assert await env.svc.build_triggers_index()
            after_generation, after_rows = env.svc.spot_cutover_inventory()
            assert after_generation > generation and after_rows == rows
            assert env.svc.other_spot_cutover_held_count() == 1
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
        assert env.svc.scalar_spot_reconciliation_held_count() == 0
        assert env.svc.other_spot_cutover_held_count() == int(old)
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
    read_index = Mock(return_value=(9, [{'cohort': 'PLAN', 'id': 40, 'market': 'Spot', 'status': 'PENDING',
                                    'kind': 'LIVE_PLAN', 'asset': 'SHOULD_NOT_LEAK', 'created_at': 'NOT_IN_OUTPUT',
                                    'owner_id': 'NOT_IN_OUTPUT'}]))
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
        generation, rows = env.svc.spot_cutover_inventory()
        assert generation == env.svc._index_generation > 0
        assert rows == ([{'cohort': 'NATIVE_RECOMMENDATION', 'id': env.rec_id, 'market': 'Spot',
                          'status': 'ACTIVE', 'kind': 'BREAKOUT'}] if visible else [])
        assert env.svc.other_spot_cutover_held_count() == int(old and visible)
        await env.feed('85', '88', key='BTCUSDT:Spot')
        assert recover.await_count == expected_calls
        assert env.types() == [] and env.deliveries() == []
    finally:
        await env.stop()


@pytest.mark.parametrize('overflow', ['keys', 'single_bucket', 'combined_rows'])
def test_inventory_aborts_before_visiting_rows_on_large_synthetic_index(overflow):
    import threading
    import time
    from capitalguard.application.services.alert_service import AlertService

    class NoKeys(dict):
        def items(self):
            raise AssertionError('inventory traversed too many symbol keys')

    class NoRows(list):
        def __iter__(self):
            raise AssertionError('inventory visited row content before checking the whole budget')

    alert = AlertService.__new__(AlertService)
    alert._diag_lock = threading.Lock()
    alert._index_generation = 1
    alert._index_built_at = time.monotonic()
    alert._index_applied_read_ticket = alert._index_failed_read_ticket = 0
    alert.active_triggers = {
        'keys': NoKeys({f'SYM{i}:Futures': [] for i in range(10000)}),
        'single_bucket': {'BTCUSDT:Spot': NoRows([None] * 10000)},
        'combined_rows': {'BTCUSDT:Spot': NoRows([None] * 200), 'ETHUSDT:Spot': NoRows([None] * 200)},
    }[overflow]
    assert alert.spot_cutover_inventory() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('old', [True, False])
async def test_legacy_null_spot_personal_uses_stored_creation_in_incremental_index(registry, monkeypatch, old):
    _enabled(monkeypatch)
    env = _Env(registry, 'LONG', R.ACTIVE, '100', '90', TP2, True)
    await env.start()
    try:
        assert 'BTCUSDT:Spot' not in env.svc.active_triggers
        generation_before, _ = env.svc.spot_cutover_inventory()
        at = BOUNDARY - timedelta(seconds=1) if old else BOUNDARY
        trade = UserTrade(user_id=env.rec().analyst_id, asset='BTCUSDT', side='LONG', entry=Decimal(100),
                          stop_loss=Decimal(90), targets=TP2, status=U.WATCHLIST, tracking_kind=None,
                          market='Spot', market_assumed=False, created_at=at)
        env.s.add(trade)
        env.s.commit()
        trade_id = trade.id
        env.s.refresh(trade)
        await env.svc.add_trigger_data(env.svc.build_trigger_data_from_orm(trade), required=True)
        trigger, = env.svc.active_triggers['BTCUSDT:Spot']
        assert trigger['created_at'].replace(tzinfo=timezone.utc) == at
        assert env.svc._trigger_loaded['user_trade', trade_id][:2] == (generation_before, 'add')
        generation, rows = env.svc.spot_cutover_inventory()
        assert generation == generation_before
        assert rows == [dict(cohort='PERSONAL_USER_TRADE', id=trade_id, market='Spot', status='WATCHLIST', kind='LIMIT')]
        assert env.svc.scalar_spot_reconciliation_held_count() == 0
        assert env.svc.other_spot_cutover_held_count() == int(old)
        await env.feed('85', '88', key='BTCUSDT:Spot')
        env.s.expire_all()
        row = env.s.get(UserTrade, trade_id)
        assert row.status == (U.WATCHLIST if old else U.CLOSED)
        assert [event.event_type for event in row.events] == ([] if old else ['INVALIDATED'])
    finally:
        await env.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [None, 25])
async def test_private_inventory_reports_unverifiable_or_truncates_details_without_losing_counts(monkeypatch, size):
    from capitalguard.interfaces.telegram import admin_commands, helpers

    monkeypatch.setattr(admin_commands.settings, 'TELEGRAM_ADMIN_CHAT_ID', '77')
    rows = None if size is None else (413, [dict(cohort='WATCH', id=i, market='Spot', status='WATCHLIST', kind='LIMIT')
                                             for i in range(1, size + 1)])
    monkeypatch.setattr(helpers, 'get_service', Mock(return_value=SimpleNamespace(
        alert_service=SimpleNamespace(spot_cutover_inventory=lambda: rows))))
    send = AsyncMock()
    update = SimpleNamespace(effective_chat=SimpleNamespace(type='private'), effective_user=SimpleNamespace(id=77),
                             effective_message=SimpleNamespace(reply_text=send))
    await admin_commands.close_stale_recommendations_cmd(update, SimpleNamespace(args=['spot_inventory']))
    send.assert_awaited_once()
    text = send.await_args.args[0]
    if size is None:
        assert text == 'جرد Spot: INVENTORY_UNVERIFIABLE'
        return
    lines = text.splitlines()
    assert len(lines) == 22 and lines[0].endswith('WATCH=25')
    assert lines[1:21] == [f'#{i} · Spot · WATCHLIST · WATCH/LIMIT' for i in range(1, 21)]
    assert lines[-1].startswith('INVENTORY_TRUNCATED: 20/25') and '413' not in text
