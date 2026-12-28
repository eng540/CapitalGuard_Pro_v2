"""Resource batch 2026-12-28: tick decisions stay on the alert loop.

A tick that touches no level previously paid a worker thread plus a
fresh event loop per trigger (asyncio.to_thread + asyncio.run, measured
~550us vs ~0.1us direct) because ordinary evaluation was offloaded
wholesale to keep synchronous DB writes off the loop. The decision is
pure; only a planned lifecycle write is offloaded now. These tests pin
both halves, plus per-item memory pruning.
"""
import asyncio
import threading
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import (
    RecommendationStatusEnum, UserTradeStatusEnum,
)

pytestmark = pytest.mark.asyncio


def _svc(lifecycle):
    strategy = MagicMock()
    strategy.evaluate_batch = AsyncMock(return_value=[])
    strategy.snapshot_item = MagicMock(return_value=None)
    svc = AlertService(lifecycle, MagicMock(), MagicMock(), strategy)
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    return svc


def _rec(**over):
    base = {"id": 7, "item_type": "recommendation", "asset": "BTCUSDT",
            "market": "Futures", "status": RecommendationStatusEnum.ACTIVE,
            "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
            "targets": [{"price": Decimal("110"), "close_percent": 50}],
            "processed_events": set(), "native_order_kind": None, "user_id": 1}
    base.update(over)
    return base


async def test_no_touch_tick_never_offloads(monkeypatch):
    calls = []
    orig = AlertService._run_off_loop

    async def spy(coro_factory):
        calls.append(1)
        return await orig(coro_factory)

    monkeypatch.setattr(AlertService, "_run_off_loop", staticmethod(spy))
    lifecycle = MagicMock()
    svc = _svc(lifecycle)
    for _ in range(50):
        acts = await svc._evaluate_core_triggers(
            _rec(), Decimal("101"), Decimal("100"), Decimal("100"))
        assert acts == []
    assert calls == [], "no-touch tick paid a worker thread/loop"
    lifecycle.process_tp_hit_event.assert_not_called()


async def test_target_write_still_offloaded_and_applied():
    seen = {}

    class Lifecycle:
        async def process_tp_hit_event(self, item_id, index, price, **kwargs):
            seen["thread"] = threading.current_thread().name
            seen["args"] = (item_id, index, price)
            return True

    svc = _svc(Lifecycle())
    acts = await svc._evaluate_core_triggers(
        _rec(), Decimal("111"), Decimal("109"), Decimal("110"))
    assert acts == []
    assert seen["args"] == (7, 1, Decimal("110"))
    assert seen["thread"] != threading.current_thread().name


async def test_corrupt_later_target_does_not_prevent_earlier_effect():
    """Lazy planning: materializing the whole plan first (list(...)) let a
    corrupt later target prevent an earlier target effect that precedes
    it; plan/apply order is interleaved again."""
    seen = []

    class Lifecycle:
        async def process_tp_hit_event(self, item_id, index, price, **kwargs):
            seen.append((item_id, index, price))
            return True

    svc = _svc(Lifecycle())
    trigger = _rec(targets=[{"price": Decimal("110"), "close_percent": 50},
                            {"price": "not-a-price", "close_percent": 50}])
    acts = await svc._evaluate_core_triggers(
        trigger, Decimal("115"), Decimal("109"), Decimal("112"))
    assert acts == []
    assert seen == [(7, 1, Decimal("110"))]


async def test_stop_action_needs_no_offload(monkeypatch):
    calls = []

    async def spy(coro_factory):
        calls.append(1)
        return await coro_factory()

    monkeypatch.setattr(AlertService, "_run_off_loop", staticmethod(spy))
    svc = _svc(MagicMock())
    acts = await svc._evaluate_core_triggers(
        _rec(), Decimal("91"), Decimal("89"), Decimal("90"))
    assert len(acts) == 1 and acts[0].reason == "SL_HIT"
    assert calls == []


async def test_user_trade_no_touch_never_offloads(monkeypatch):
    calls = []

    async def spy(coro_factory):
        calls.append(1)
        return await coro_factory()

    monkeypatch.setattr(AlertService, "_run_off_loop", staticmethod(spy))
    svc = _svc(MagicMock())
    trade = {"id": 3, "item_type": "user_trade", "asset": "BTCUSDT",
             "market": "Futures", "status": UserTradeStatusEnum.ACTIVATED,
             "side": "LONG", "entry": Decimal("100"), "stop_loss": Decimal("90"),
             "targets": [{"price": Decimal("110"), "close_percent": 50}],
             "processed_events": set(), "user_id": 1}
    acts = await svc._evaluate_core_triggers(
        trade, Decimal("101"), Decimal("100"), Decimal("100"))
    assert acts == [] and calls == []


async def test_index_apply_prunes_first_eval_and_references():
    svc = _svc(MagicMock())
    svc._first_evaluation("recommendation", 7)
    svc._first_evaluation("recommendation", 8)
    svc._observed_reference("recommendation", 7, Decimal("100"))
    svc._observed_reference("recommendation", 8, Decimal("100"))
    svc._apply_new_index({"BTCUSDT:Futures": [_rec()]})
    assert svc._first_eval_done == {("recommendation", 7)}
    assert set(svc._entry_references) == {("recommendation", 7)}


async def test_engine_mints_no_lock_for_ineligible():
    engine = StrategyEngine(MagicMock())
    tick = {"high": Decimal("101"), "low": Decimal("100"),
            "close": Decimal("100"), "ts": 1}
    pending = {"id": 5, "status": "PENDING", "profit_stop_active": True,
               "side": "LONG", "entry": Decimal("100")}
    no_stop = {"id": 6, "status": "ACTIVE", "profit_stop_active": False,
               "side": "LONG", "entry": Decimal("100")}
    assert await engine.evaluate_batch([pending, no_stop], tick) == []
    assert engine._locks == {}
    engine._get_lock(9)
    engine.clear_state(9)
    assert 9 not in engine._locks


async def test_price_cache_l1_is_bounded():
    from capitalguard.infrastructure.price_cache import AdvancedCacheSystem
    cache = AdvancedCacheSystem()
    cache._L1_MAX = 16
    for i in range(64):
        await cache.set(f"price:FUTURES:S{i}", float(i), ttl=60)
    assert len(cache.l1_cache) <= 16
    assert await cache.get("price:FUTURES:S63") == 63.0
