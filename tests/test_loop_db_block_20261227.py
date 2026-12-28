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


# ── Shared state between worker threads and the alert loop (HOLD lift) ──
# Ordinary evaluation runs in worker threads now. These tests pin the
# shared-state contract, not only that a tick does not block the loop:
# first-evaluation / entry-reference / mutated-keys are atomic across
# threads, engine re-seed is ordered against evaluation and rebuild,
# and per-symbol FIFO still holds while another symbol proceeds.

async def test_eval_state_atomic_across_worker_threads():
    svc = _svc(MagicMock())
    n = 16
    barrier = threading.Barrier(n)
    firsts, refs = [], []

    def probe(i):
        barrier.wait(5)
        firsts.append(svc._first_evaluation("recommendation", 7))
        refs.append(svc._observed_reference(
            "recommendation", 7, Decimal(100 + i)))
        svc._mark_mutated({"asset": f"SYM{i}", "market": "Futures"})

    threads = [threading.Thread(target=probe, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert firsts.count(True) == 1, "exactly one first evaluation"
    assert len(set(refs)) == 1, "one stored entry reference for all callers"
    assert svc._mutated_keys == {f"SYM{i}:Futures" for i in range(n)}


async def test_reseed_from_worker_thread_runs_on_bg_loop_and_completes():
    from capitalguard.application.strategy.engine import StrategyEngine

    engine = StrategyEngine(lifecycle_service=None)
    svc = AlertService(MagicMock(), MagicMock(), MagicMock(), engine)
    seeded_on = []
    real_init = engine.initialize_state_for_recommendation

    def recording_init(data):
        seeded_on.append(threading.get_ident())
        return real_init(data)

    engine.initialize_state_for_recommendation = recording_init
    svc.build_trigger_data_from_orm = lambda rec: {
        "id": 7, "entry": Decimal("100"),
        "entry_activation_price": Decimal("105"), "status": "ACTIVE",
    }
    bg_loop = asyncio.new_event_loop()
    bg_thread = threading.Thread(target=bg_loop.run_forever, daemon=True)
    bg_thread.start()
    try:
        svc._bg_loop = bg_loop
        # Activation writer shape: a worker thread with its own loop.
        await svc._run_off_loop(
            lambda: _reseed_coro(svc))
        assert seeded_on == [bg_thread.ident], (
            "engine state write must be confined to the owning loop")
        assert engine._state[7].highest == Decimal("105")
    finally:
        bg_loop.call_soon_threadsafe(bg_loop.stop)
        bg_thread.join(5)
        bg_loop.close()


async def _reseed_coro(svc):
    svc.reseed_engine_state_for_recommendation(SimpleNamespace(id=7))


async def test_engine_state_concurrent_reseed_evaluate_rebuild():
    from capitalguard.application.strategy.engine import StrategyEngine

    engine = StrategyEngine(lifecycle_service=None)
    rec = {"id": 7, "entry": Decimal("100"), "stop_loss": Decimal("90"),
           "side": "LONG", "status": "ACTIVE", "profit_stop_active": True,
           "profit_stop_mode": "TRAILING",
           "profit_stop_trailing_value": Decimal("2"),
           "profit_stop_trailing_unit": "percentage"}
    errors = []

    def reseed():
        try:
            for i in range(200):
                engine.initialize_state_for_recommendation(
                    {**rec, "entry_activation_price": Decimal(100 + i % 5)})
        except Exception as exc:  # noqa: BLE001 - collected and asserted
            errors.append(exc)

    def rebuild():
        try:
            for _ in range(200):
                with engine.locked_state():
                    engine.clear_all_states()
                    engine.initialize_state_for_recommendation(rec)
                engine.snapshot_item(7)
                engine.serialize_state()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    async def evaluate_many():
        for _ in range(200):
            await engine.evaluate_batch(
                [rec], {"high": "110", "low": "109", "close": "110", "ts": 1})

    threads = [threading.Thread(target=reseed),
               threading.Thread(target=rebuild)]
    for t in threads:
        t.start()
    await evaluate_many()
    for t in threads:
        t.join(10)
    assert errors == []
    # After all writers join, a final re-seed is the state that stands.
    engine.initialize_state_for_recommendation(
        {**rec, "entry_activation_price": Decimal("105")})
    assert engine._state[7].highest == Decimal("105")


async def test_same_symbol_fifo_while_other_symbol_proceeds():
    # Tick 1 for BTC blocks inside its lifecycle writer; tick 2 for BTC
    # must not start evaluation until tick 1 completes (per-symbol FIFO),
    # while an ETH tick proceeds meanwhile.
    order = []
    started = threading.Event()
    release = threading.Event()

    class Lifecycle:
        async def process_tp_hit_event(self, item_id, target_index, price, **kw):
            order.append(("start", item_id))
            if item_id == 7:
                started.set()
                assert release.wait(5), "test release never came"
            order.append(("end", item_id))
            return True

    svc = _svc(Lifecycle())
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
    router = asyncio.create_task(svc._route_ticks())
    try:
        tick = {"symbol": "BTCUSDT", "market": "Futures",
                "low": "109", "high": "111", "close": "110"}
        await svc.price_queue.put(tick)
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        await svc.price_queue.put(dict(tick))  # second BTC tick, queued
        await svc.price_queue.put({"symbol": "ETHUSDT", "market": "Futures",
                                   "low": "109", "high": "111", "close": "110"})
        await asyncio.wait_for(svc.price_queue.join(), 2)
        eth_queue = svc._symbol_queues.get("ETHUSDT:Futures")
        if eth_queue is not None:
            await asyncio.wait_for(eth_queue.join(), 2)
        await asyncio.sleep(0.2)
        # ETH completed; second BTC evaluation has not started.
        assert order == [("start", 7), ("start", 8), ("end", 8)], order
        release.set()
        btc_queue = svc._symbol_queues.get("BTCUSDT:Futures")
        if btc_queue is not None:
            await asyncio.wait_for(btc_queue.join(), 5)
        assert order == [("start", 7), ("start", 8), ("end", 8),
                         ("end", 7), ("start", 7), ("end", 7)], order
    finally:
        release.set()
        router.cancel()
        for task in list(svc._symbol_workers.values()):
            task.cancel()
        await asyncio.gather(router, *svc._symbol_workers.values(),
                             return_exceptions=True)


def _blocked_bg_loop():
    """A background loop that is running but never schedules again until
    released -- the caller-visible shape of a loop that stops after the
    is_running() check and before the hopped coroutine runs."""
    loop = asyncio.new_event_loop()
    release = threading.Event()
    entered = threading.Event()

    def _block():
        entered.set()
        release.wait(10)

    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    loop.call_soon_threadsafe(_block)
    assert entered.wait(5), "blocking callback never entered the bg loop"
    return loop, thread, release


def _stop_bg_loop(loop, thread, release):
    release.set()
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


async def test_reseed_bounded_when_bg_loop_stops_during_wait(monkeypatch):
    # Reviewer HOLD: reseed waited on the owning loop with no timeout.
    # process_activation_event re-seeds before commit, so a loop stopping
    # mid-wait parked the writer thread with its session and row lock
    # open forever. The wait must fail explicitly, release the caller,
    # cancel the late re-seed and schedule a rebuild instead.
    import time as _time

    from capitalguard.application.services import alert_service as _mod

    monkeypatch.setattr(_mod, "OWNER_LOOP_HOP_TIMEOUT_S", 0.3)
    svc = _svc(MagicMock())
    svc.build_trigger_data_from_orm = lambda rec: {
        "id": 7, "entry": Decimal("100"),
        "entry_activation_price": Decimal("105"), "status": "ACTIVE",
    }
    svc.schedule_rebuild_index = MagicMock(return_value=True)
    loop, thread, release = _blocked_bg_loop()
    try:
        svc._bg_loop = loop
        session_closed = threading.Event()
        row_lock = threading.Lock()
        elapsed = []

        def _activation_writer():
            # Shape of process_activation_event: session + row lock held
            # across the re-seed, commit/close only after it returns.
            row_lock.acquire()
            try:
                start = _time.monotonic()
                svc.reseed_engine_state_for_recommendation(SimpleNamespace(id=7))
                elapsed.append(_time.monotonic() - start)
            finally:
                row_lock.release()
                session_closed.set()

        writer = threading.Thread(target=_activation_writer, daemon=True)
        writer.start()
        writer.join(5)
        assert not writer.is_alive(), "reseed parked the writer thread"
        assert elapsed and elapsed[0] < 3, elapsed
        assert session_closed.is_set(), "session left open after reseed timeout"
        assert row_lock.acquire(timeout=1), "row lock left held after reseed timeout"
        row_lock.release()
        svc.schedule_rebuild_index.assert_called_once_with()
        # The cancelled re-seed must not land late once the loop recovers.
        release.set()
        await asyncio.sleep(0.3)
        svc.strategy_engine.initialize_state_for_recommendation.assert_not_called()
    finally:
        _stop_bg_loop(loop, thread, release)


async def test_add_remove_trigger_bounded_when_bg_loop_stops_during_wait(monkeypatch):
    import time as _time

    from capitalguard.application.services import alert_service as _mod

    monkeypatch.setattr(_mod, "OWNER_LOOP_HOP_TIMEOUT_S", 0.3)
    svc = _svc(MagicMock())
    svc.schedule_rebuild_index = MagicMock(return_value=True)
    item = {"id": 7, "item_type": "recommendation", "asset": "BTCUSDT",
            "market": "Futures"}
    svc.active_triggers = {"BTCUSDT:Futures": [dict(item)]}
    loop, thread, release = _blocked_bg_loop()
    try:
        svc._bg_loop = loop
        # required add: explicit TimeoutError, bounded, and the rebuild
        # fallback is still scheduled so the committed row is tracked.
        start = _time.monotonic()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                svc.add_trigger_data(dict(item, id=8), required=True), 5)
        assert _time.monotonic() - start < 3
        # non-required add: returns, rebuild scheduled.
        await asyncio.wait_for(svc.add_trigger_data(dict(item, id=9)), 5)
        # remove: returns (caller may hold session/row lock), rebuild.
        await asyncio.wait_for(svc.remove_single_trigger("recommendation", 7), 5)
        assert svc.schedule_rebuild_index.call_count == 3
        # Nothing lands late after the loop recovers: the cancelled add
        # never appears and the cancelled removal does not fire; the
        # scheduled rebuild is what re-derives the index from the DB.
        release.set()
        await asyncio.sleep(0.3)
        ids = [t["id"] for t in svc.active_triggers.get("BTCUSDT:Futures", [])]
        assert ids == [7], ids
    finally:
        _stop_bg_loop(loop, thread, release)


async def test_add_timeout_rebuild_waits_for_caller_commit(monkeypatch, tmp_path):
    # Reviewer HOLD on f7c6a352: creation callers may hold an uncommitted
    # session (UoW commits after the handler returns). A fallback rebuild
    # scheduled at timeout could run before that commit, miss the new
    # row, and leave it untracked until the periodic sync. The rebuild
    # must be bound to the caller's commit, and by the time it is
    # scheduled the row must be visible to another connection.
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from capitalguard.application.services import alert_service as _mod

    monkeypatch.setattr(_mod, "OWNER_LOOP_HOP_TIMEOUT_S", 0.3)
    engine = create_engine(f"sqlite:///{tmp_path}/hold.db")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
    session = sessionmaker(bind=engine)()
    session.execute(text("INSERT INTO t (id) VALUES (42)"))
    session.flush()  # flushed, NOT committed -- the UoW shape

    svc = _svc(MagicMock())
    scheduled = []

    def _record_schedule():
        with engine.connect() as conn:
            visible = conn.execute(
                text("SELECT COUNT(*) FROM t WHERE id = 42")).scalar()
        scheduled.append(visible)
        return True

    svc.schedule_rebuild_index = _record_schedule
    loop, thread, release = _blocked_bg_loop()
    try:
        svc._bg_loop = loop
        item = {"id": 42, "item_type": "user_trade", "asset": "BTCUSDT",
                "market": "Futures"}
        await asyncio.wait_for(
            svc.add_trigger_data(item, session=session), 5)
        # Timed out, but no rebuild yet: the row is not visible to the
        # background loop's DB read until the caller commits.
        assert scheduled == []
        session.commit()
        # Exactly one rebuild, scheduled after commit with the row
        # already visible to a separate connection.
        assert scheduled == [1]
        # Let the abandoned coroutine run (and no-op) on recovery so no
        # pending task leaks into teardown.
        release.set()
        await asyncio.sleep(0.3)
    finally:
        session.close()
        engine.dispose()
        _stop_bg_loop(loop, thread, release)
