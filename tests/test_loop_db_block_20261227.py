"""Regression: a blocked synchronous DB wait must not park the alert loop.

2026-12-27 live proof: the alert loop thread waited 127-146s inside
psycopg (execute / pool checkout ping) while CPU/memory were idle; no
tick was routed, the BTC symbol queue saturated and Binance sockets
dropped. The lifecycle writers are async in shape but synchronous in
their DB work, so awaiting them on the shared loop parked the router,
every other symbol worker and the socket reader behind one remote wait.

These tests simulate the slow/blocked DB by blocking inside the fake
lifecycle writer (the exact shape of a synchronous psycopg wait) and
prove routing and loop heartbeat continue while it is blocked. They
also pin the engine-level bounded waits.
"""
import asyncio
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import CloseAction
from capitalguard.infrastructure.db.models import RecommendationStatusEnum

pytestmark = pytest.mark.asyncio


def _svc(lifecycle):
    strategy = MagicMock()
    strategy.evaluate_batch = AsyncMock(return_value=[])
    strategy.snapshot_item = MagicMock(return_value=None)
    svc = AlertService(lifecycle, MagicMock(), MagicMock(), strategy)
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.build_triggers_index_preserving_state = AsyncMock(return_value=True)
    return svc


async def _heartbeat(counter):
    while True:
        counter[0] += 1
        await asyncio.sleep(0.01)


async def test_blocked_lifecycle_write_does_not_block_routing_or_heartbeat():
    started = threading.Event()
    release = threading.Event()

    class SlowLifecycle:
        async def process_tp_hit_event(self, item_id, target_index, price, **kwargs):
            # Shape of a synchronous psycopg wait inside an async writer.
            started.set()
            assert release.wait(5), "test release never came"
            return True

    svc = _svc(SlowLifecycle())
    svc.active_triggers = {
        "BTCUSDT:Futures": [{
            "id": 7, "item_type": "recommendation", "asset": "BTCUSDT",
            "market": "Futures", "status": RecommendationStatusEnum.ACTIVE,
            "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
            "targets": [{"price": Decimal("110"), "close_percent": 50}],
            "processed_events": set(), "native_order_kind": None, "user_id": 1,
        }],
        "ETHUSDT:Futures": [{
            "id": 8, "item_type": "recommendation", "asset": "ETHUSDT",
            "market": "Futures", "status": RecommendationStatusEnum.ACTIVE,
            "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
            "targets": [{"price": Decimal("110"), "close_percent": 50}],
            "processed_events": set(), "native_order_kind": None, "user_id": 1,
        }],
    }
    svc.price_queue = asyncio.Queue()
    counter = [0]
    beat = asyncio.create_task(_heartbeat(counter))
    router = asyncio.create_task(svc._route_ticks())
    try:
        await svc.price_queue.put({"symbol": "BTCUSDT", "market": "Futures",
                                   "low": "109", "high": "111", "close": "110"})
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "lifecycle writer never started"

        # While the BTC writer is blocked in its DB wait, the loop must
        # keep beating and must route + process an ETH tick (no level
        # touched, so ETH completes without any lifecycle write).
        beats_before = counter[0]
        await svc.price_queue.put({"symbol": "ETHUSDT", "market": "Futures",
                                   "low": "100", "high": "101", "close": "100"})
        await asyncio.wait_for(svc.price_queue.join(), 2)
        eth_queue = svc._symbol_queues.get("ETHUSDT:Futures")
        if eth_queue is not None:
            await asyncio.wait_for(eth_queue.join(), 2)
        await asyncio.sleep(0.2)
        assert counter[0] - beats_before >= 10, "alert loop heartbeat stalled behind DB wait"
        assert not release.is_set()
    finally:
        release.set()
        btc_queue = svc._symbol_queues.get("BTCUSDT:Futures")
        if btc_queue is not None:
            await asyncio.wait_for(btc_queue.join(), 5)
        router.cancel()
        beat.cancel()
        for task in list(svc._symbol_workers.values()):
            task.cancel()
        await asyncio.gather(router, beat, *svc._symbol_workers.values(),
                             return_exceptions=True)


async def test_blocked_close_dispatch_does_not_block_heartbeat():
    started = threading.Event()
    release = threading.Event()

    class SlowLifecycle:
        async def close_recommendation_async(self, **kwargs):
            started.set()
            assert release.wait(5), "test release never came"

    svc = _svc(SlowLifecycle())
    triggers = [{"id": 7, "item_type": "recommendation", "asset": "BTCUSDT",
                 "market": "Futures", "user_id": 1}]
    counter = [0]
    beat = asyncio.create_task(_heartbeat(counter))
    dispatch = asyncio.create_task(svc._dispatch_actions(
        [CloseAction(rec_id=7, price=Decimal("90"), reason="SL_HIT")], triggers))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        beats_before = counter[0]
        await asyncio.sleep(0.2)
        assert counter[0] - beats_before >= 10
        assert not dispatch.done()
    finally:
        release.set()
        await asyncio.wait_for(dispatch, 5)
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    svc.strategy_engine.clear_state.assert_called_once_with(7)


async def test_stop_reconcile_read_does_not_block_caller_loop():
    started = threading.Event()
    release = threading.Event()

    def slow_reconcile(item_type, item_id):
        started.set()
        assert release.wait(5), "test release never came"
        return "ok"

    life = LifecycleService(repo=MagicMock(), notifier=MagicMock())
    life.alert_service = SimpleNamespace(
        apply_committed_stop=MagicMock(),
        reconcile_stop_from_db=slow_reconcile,
        schedule_rebuild_index=MagicMock(return_value=True),
    )
    counter = [0]
    beat = asyncio.create_task(_heartbeat(counter))
    refresh = asyncio.create_task(
        life._refresh_alert_index_after_commit([("recommendation", 7, Decimal("90"))]))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        beats_before = counter[0]
        await asyncio.sleep(0.2)
        assert counter[0] - beats_before >= 10
        assert not refresh.done()
    finally:
        release.set()
        await asyncio.wait_for(refresh, 5)
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    life.alert_service.schedule_rebuild_index.assert_called_once_with()


async def test_engine_waits_are_bounded():
    from capitalguard.infrastructure.db.base import (
        CONNECT_TIMEOUT_SECONDS, LOCK_TIMEOUT_MS, POOL_TIMEOUT_SECONDS,
        STATEMENT_TIMEOUT_MS, _apply_transaction_timeouts, connect_args_for,
    )

    pg = connect_args_for("postgresql+psycopg://u@h/db")
    assert pg["connect_timeout"] == CONNECT_TIMEOUT_SECONDS > 0
    assert pg["prepare_threshold"] is None
    assert pg["keepalives"] == 1
    # Dead-peer detection bounded well below the proven 127s stall.
    assert pg["keepalives_idle"] + pg["keepalives_interval"] * pg["keepalives_count"] <= 30
    pg2 = connect_args_for("postgresql://u@h/db")
    assert pg2["connect_timeout"] == CONNECT_TIMEOUT_SECONDS
    assert "prepare_threshold" not in pg2
    assert connect_args_for("sqlite:///./x.db") == {"check_same_thread": False}
    assert 0 < POOL_TIMEOUT_SECONDS <= 10
    assert 0 < STATEMENT_TIMEOUT_MS <= 30_000
    assert 0 < LOCK_TIMEOUT_MS <= STATEMENT_TIMEOUT_MS

    # Transaction timeouts: SET LOCAL form (pooler-safe), PG only.
    calls = []
    fake_pg = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        execute=lambda stmt, params: calls.append((str(stmt), params)),
    )
    _apply_transaction_timeouts(fake_pg)
    assert len(calls) == 1
    assert "set_config('statement_timeout'" in calls[0][0]
    assert "set_config('lock_timeout'" in calls[0][0]
    assert calls[0][1] == {"statement_ms": str(STATEMENT_TIMEOUT_MS),
                           "lock_ms": str(LOCK_TIMEOUT_MS)}

    fake_sqlite = SimpleNamespace(
        dialect=SimpleNamespace(name="sqlite"),
        execute=lambda stmt, params: calls.append((str(stmt), params)),
    )
    _apply_transaction_timeouts(fake_sqlite)
    assert len(calls) == 1, "SQLite must not receive PostgreSQL settings"


async def test_remove_single_trigger_from_foreign_loop_hops_to_bg_loop():
    # Lifecycle writers run in worker threads; _triggers_lock belongs to
    # the background loop. Removal requested from a foreign loop must hop
    # to the owning loop and still complete before returning.
    svc = _svc(MagicMock())
    svc.active_triggers = {"BTCUSDT:Futures": [
        {"id": 7, "item_type": "recommendation"}]}
    bg_loop = asyncio.new_event_loop()
    thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
    thread.start()
    try:
        svc._bg_loop = bg_loop
        svc._triggers_lock = asyncio.run_coroutine_threadsafe(
            _make_lock(), bg_loop).result(5)
        await asyncio.wait_for(
            svc.remove_single_trigger("recommendation", 7), 5)
        assert svc.active_triggers == {}
        svc.strategy_engine.clear_state.assert_called_once_with(7)
    finally:
        bg_loop.call_soon_threadsafe(bg_loop.stop)
        thread.join(5)
        bg_loop.close()


async def _make_lock():
    return asyncio.Lock()


async def test_blocked_native_stuck_settlement_does_not_block_heartbeat():
    # plan_candle_ready reaches the stuck-final-target settlement on the
    # alert loop for native triggers; its DB write must run off-loop.
    started = threading.Event()
    release = threading.Event()

    class SlowLifecycle:
        async def process_tp_hit_event(self, item_id, target_index, price, **kwargs):
            started.set()
            assert release.wait(5), "test release never came"
            return True

    svc = _svc(SlowLifecycle())
    trigger = {
        "id": 7, "item_type": "recommendation", "asset": "BTCUSDT",
        "market": "Futures", "status": RecommendationStatusEnum.ACTIVE,
        "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
        "targets": [{"price": Decimal("110"), "close_percent": 100}],
        "processed_events": {"TP1_HIT"}, "open_size_percent": Decimal("0"),
        "native_order_kind": "PLAN", "user_id": 1,
    }
    counter = [0]
    beat = asyncio.create_task(_heartbeat(counter))
    evaluate = asyncio.create_task(
        svc._evaluate_core_triggers(trigger, Decimal("110"), Decimal("109")))
    try:
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "stuck settlement never started"
        beats_before = counter[0]
        await asyncio.sleep(0.2)
        assert counter[0] - beats_before >= 10
        assert not evaluate.done()
    finally:
        release.set()
        await asyncio.wait_for(evaluate, 5)
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
