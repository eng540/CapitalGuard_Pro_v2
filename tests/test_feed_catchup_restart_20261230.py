"""Live catch-up vs hourly restart (2026-12-30 evening).

Measured live on ce1e41a: BTC recovery distance fell ~410 ids/s
19:11-19:49 Aden while ETH barely moved, then the process was
restarted after ~61 minutes (planned shutdown documented) and
the distance jumped back BTC 908,929 -> 1,989,821, ETH
402,844 -> 960,131. The transport watermark had run ~1M ids
ahead of the evaluated frontier: replay payloads were parked in
memory unevaluated, the durable saved mark is capped at the
evaluated frontier, so a restart loses the parked replay and
the catch-up starts again from the frontier. If the platform
recycles hourly, a catch-up needing ~67 minutes never lands.

The fetch must therefore be backpressured by the evaluated
frontier: recovery delivery may not run more than a bounded
number of ids ahead of what was evaluated, so parked memory is
bounded and a restart mid-catch-up regresses by at most that
bound, never by the whole fetched distance.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.market.ws_client import BinanceWSClient

pytestmark = pytest.mark.asyncio


def _rows(start, count):
    return [{"a": start + i, "T": 1000 + start + i, "p": "100"}
            for i in range(count)]


async def _wait_for(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _dump_task_stacks(label):
    # Diagnostic (2026-12-31): the intermittent Core hang keeps
    # moving its candidate; every wait in the current candidate
    # names itself with all task stacks instead of parking the
    # CI step until its 20-minute cap.
    print(f"WAIT TIMEOUT {label}")
    for task in asyncio.all_tasks():
        print(f"TASK {task.get_name()} {task.get_coro()} "
              f"done={task.done()} cancelling={task.cancelling()}")
        task.print_stack()


async def _await_named(awaitable, timeout, label):
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except asyncio.TimeoutError:
        _dump_task_stacks(label)
        raise AssertionError(
            f"{label} timed out after {timeout}s; "
            "task stacks printed above")


def _service_background_tasks(svc):
    """Every svc-owned background task a test can leave pending:
    held replay, hold-persist retry, stale-write cleanup, late
    hold writes and legacy migration. Cancelling only the
    router/worker leaked these (CI 52906139850: the held-replay
    task was destroyed pending in
    test_trailing_db_pause_catchup_over_bound_completes)."""
    tasks = [svc.__dict__.get("_evidence_hold_retry_task"),
             svc.__dict__.get("_legacy_migration_task")]
    tasks += list(svc.__dict__.get("_held_replay_tasks", {}).values())
    tasks += list(svc.__dict__.get("_hold_cleanup_tasks", {}).values())
    tasks += list(svc.__dict__.get("_hold_late_write_tasks", ()))
    tasks += list(svc.__dict__.get("_hold_store_write_tasks", ()))
    tasks += list(svc.__dict__.get("_resync_retry_tasks", {}).values())
    tasks.append(svc.__dict__.get("_rebuild_task"))
    return [t for t in tasks
            if isinstance(t, asyncio.Task) and not t.done()]


async def _cancel_service_background(svc):
    tasks = _service_background_tasks(svc)
    for task in tasks:
        task.cancel()
    if not tasks:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=10)
    except asyncio.TimeoutError:
        stuck = [t for t in tasks if not t.done()]
        for task in stuck:
            print(f"TEARDOWN STUCK {task.get_name()} "
                  f"{task.get_coro()}")
            task.print_stack()
        raise AssertionError(
            f"service background tasks swallowed cancellation: "
            f"{stuck}")


async def test_backfill_never_runs_far_ahead_of_evaluated_frontier():
    frontier = {"value": 0}
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._REPLAY_UNEVALUATED_MAX_IDS = 2500
    client.set_evaluated_frontier_provider(
        lambda symbol, market: frontier["value"])
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 20000
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    try:
        # Fetching races ahead only to the bound, then waits for
        # evaluation instead of parking the whole distance.
        assert await _wait_for(
            lambda: client._last_agg_id["BTCUSDT"] >= 2000)
        await asyncio.sleep(0.3)
        assert client._last_agg_id["BTCUSDT"] <= 3500, (
            client._last_agg_id["BTCUSDT"])
        assert not task.done()
        # Evaluation advances; delivery resumes and completes.
        frontier["value"] = 20000
        await asyncio.wait_for(task, timeout=5)
        assert client._last_agg_id["BTCUSDT"] == 20000
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_restart_mid_catchup_regresses_at_most_the_bound():
    """Saved mark = evaluated frontier; with fetch backpressured
    the distance after a restart is bounded by the same bound."""
    frontier = {"value": 0}
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._REPLAY_UNEVALUATED_MAX_IDS = 2500
    client.set_evaluated_frontier_provider(
        lambda symbol, market: frontier["value"])
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 20000
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    try:
        assert await _wait_for(
            lambda: client._last_agg_id["BTCUSDT"] >= 2000)
        await asyncio.sleep(0.3)
        # What a restart would restore: the evaluated frontier.
        saved = frontier["value"]
        distance_after_restart = 20000 - saved
        distance_before = 20000 - client._last_agg_id["BTCUSDT"]
        assert distance_after_restart - distance_before <= 3500
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ── HOLD 19139: backpressure wait must not deadlock on a failed
#    interval. The fetch is the only producer of the replay copy;
#    if evaluation of an early interval fails transiently and the
#    frontier sticks behind it while delivery waits at the bound,
#    the wait must end by re-fetching from the failed interval
#    (degraded stays owner-visible, frontier never jumps it), so
#    once the transient error clears the catch-up completes with
#    no restart and no unsubscribe. ─────────────────────────────

async def _run_catchup_with_transient_eval_failure(fail_attempts):
    """130,000-id catch-up (real 60,000 bound); the first window
    [1..1000] fails evaluation ``fail_attempts`` times. The
    consumer mirrors AlertService._note_core_eval_failure: it
    requests a resync from the failed interval only on the first
    failure (a repeat failure records no new request)."""
    head = 130_000
    frontier = {"value": 0}
    completed = set()
    attempts = {"first_window": 0}
    queue = asyncio.Queue()

    async def handler(payload):
        await queue.put(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._BACKFILL_RETRY_SECONDS = 0.05
    client._BACKFILL_EXHAUSTED_COOLDOWN = 0.2
    client._REPLAY_FRONTIER_STALL_SECONDS = 0.3
    # Real bound: delivery may run 60,000 ids ahead of frontier.
    assert client._REPLAY_UNEVALUATED_MAX_IDS == 60_000
    client.set_evaluated_frontier_provider(
        lambda symbol, market: frontier["value"])
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = head
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    async def consumer():
        while True:
            payload = await queue.get()
            try:
                if not isinstance(payload, dict) \
                        or payload.get("control"):
                    continue
                end = payload["agg_id"]
                start = end - payload.get("window", 1) + 1
                if start == 1:
                    attempts["first_window"] += 1
                    if attempts["first_window"] == 1:
                        # Note the failure only once delivery is
                        # parked at the bound ahead of the stuck
                        # frontier -- the deadlock posture.
                        assert await _wait_for(
                            lambda: client._last_agg_id["BTCUSDT"]
                            >= 60_000)
                        assert frontier["value"] == 0
                        assert "BTCUSDT" in client._degraded
                        client.request_resync("BTCUSDT", 1)
                    if attempts["first_window"] <= fail_attempts:
                        continue  # transient failure: not evaluated
                completed.add((start, end))
                while (frontier["value"] + 1,
                       frontier["value"] + 1000) in completed:
                    frontier["value"] += 1000
            finally:
                queue.task_done()

    consumer_task = asyncio.ensure_future(consumer())
    # Production launches via _launch_backfill, which registers
    # the running task: a resync request during the episode then
    # reports "running" instead of launching a parallel fetch.
    client._backfill_running.add("BTCUSDT")
    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    client._backfill_task_by_symbol["BTCUSDT"] = task
    client._backfill_tasks.add(task)
    try:
        await asyncio.wait_for(task, timeout=6)
        assert await _wait_for(lambda: frontier["value"] == head)
        assert client._last_agg_id["BTCUSDT"] == head
        assert "BTCUSDT" not in client._degraded
        assert attempts["first_window"] == fail_attempts + 1
    finally:
        for t in (task, consumer_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(task, consumer_task,
                             return_exceptions=True)


async def test_transient_eval_failure_mid_catchup_recovers():
    await _run_catchup_with_transient_eval_failure(fail_attempts=1)


async def test_repeated_eval_failure_mid_catchup_recovers():
    # The re-fetched interval fails once more (no new resync
    # request is recorded for a repeat failure) and only then
    # clears: the stuck wait must still end in a re-fetch from
    # the failed interval, never sleep forever.
    await _run_catchup_with_transient_eval_failure(fail_attempts=2)


# ── HOLD 19143: a stall retry must not re-send over a parked copy.
#    The previous attempt's windows sit parked in the router /
#    symbol queue / dispatch-pending while a slow worker is behind;
#    re-fetching the same span on every 30s stall cycle stacked up
#    to 60,000 duplicate ids per cycle -- the memory pressure that
#    restarted the live process. Recovery payloads therefore carry
#    an attempt generation, and a newer generation drops the parked
#    copy it re-fetches, so parked ids stay under the bound however
#    often evaluation fails. ─────────────────────────────────────

async def test_recovery_attempts_carry_increasing_generation():
    emitted = []

    async def handler(payload):
        emitted.append(payload)

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = handler
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = 2000
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")
    await client._backfill_symbol("BTCUSDT")
    # Retry of the same span (frontier rewound after a failure).
    client._last_agg_id["BTCUSDT"] = 0
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")
    await client._backfill_symbol("BTCUSDT")

    starts = [p for p in emitted if p.get("control") == "resync_start"]
    windows = [p for p in emitted if p.get("replay")]
    assert [p.get("replay_gen") for p in starts] == [1, 2]
    assert [p.get("replay_from") for p in starts] == [1, 1]
    assert {p.get("replay_gen") for p in windows} == {1, 2}


async def test_slow_worker_repeated_failure_parked_stays_under_bound():
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        async def close_recommendation_async(self, **kw):
            return None

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc._evaluate_core_triggers = AsyncMock(return_value=[])
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [{
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
        "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "processed_events": {"ACTIVATED"},
        "profit_stop_mode": "NONE", "profit_stop_active": False}]}
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(
            request_resync=MagicMock(return_value="launched")),
        replay_snapshot={})

    def window(gen, end):
        return {"symbol": "BTCUSDT", "market": "Futures", "low": 99,
                "high": 99, "close": 99, "agg_id": end, "window": 1000,
                "replay": True, "replay_gen": gen}

    # Slow worker: its queue is full and never drains in this test,
    # so every routed window parks in dispatch-pending.
    queue = asyncio.Queue(maxsize=1)
    queue.put_nowait(window(1, 1000))
    svc._symbol_queues[key] = queue

    def parked():
        items = list(queue._queue)
        items += list(svc.__dict__.get("_dispatch_pending", {})
                      .get(key, ()))
        replay = [p for p in items
                  if isinstance(p, dict) and p.get("replay")]
        return replay, sum(p.get("window", 1) for p in replay)

    router = asyncio.ensure_future(svc._route_ticks())
    try:
        for gen in (1, 2, 3):
            await svc.price_queue.put({
                "control": "resync_start", "symbol": "BTCUSDT",
                "market": "Futures", "replay_gen": gen,
                "replay_from": 1})
            for end in range(2000 if gen == 1 else 1000,
                             60_001, 1000):
                await svc.price_queue.put(window(gen, end))
            assert await _wait_for(
                lambda: any(p.get("replay_gen") == gen
                            and p.get("agg_id") == 60_000
                            for p in parked()[0]), timeout=10)
            replay, parked_ids = parked()
            # One generation's span (60,000) plus at most the
            # in-flight window -- never a duplicate span per retry.
            assert parked_ids <= 61_000, (gen, parked_ids)
            assert {p.get("replay_gen") for p in replay} == {gen}
    finally:
        router.cancel()
        workers = list(svc._symbol_workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(router, *workers,
                             return_exceptions=True)
        await _cancel_service_background(svc)


# ── HOLD 19147: trailing DB pause must not deadlock catch-up.
#    The router intercepts resync controls into the pause before
#    replay-generation handling: resync_start sets market_busy and
#    replay collects into the bounded pause cursor without the
#    frontier advancing. _check_paused_trailing_db cannot resume
#    while market_busy, and only resync_done clears it -- but with
#    a catch-up longer than the 60,000 bound the fetch waits at
#    the bound for a frontier the pause itself freezes, so
#    resync_done never issues and /ready stays red even after the
#    DB returns. The bound protects parked payloads; a pause
#    parks none (bounded cursor), so it must not wait on a
#    paused frontier. ──────────────────────────────────────────

async def test_trailing_db_pause_catchup_over_bound_completes():
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        async def close_recommendation_async(self, **kw):
            return None

    head = 130_000
    db_up = {"value": False}
    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc._evaluate_core_triggers = AsyncMock(return_value=[])
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [{
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": "ACTIVE", "side": "LONG", "entry": Decimal("100"),
        "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("105"), "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "processed_events": {"ACTIVATED"},
        "profit_stop_mode": "NONE", "profit_stop_active": False}]}
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(
            request_resync=MagicMock(return_value="launched")),
        replay_snapshot={})

    async def build_index():
        return db_up["value"]

    svc.build_triggers_index_preserving_state = build_index
    # Deterministic durable-hold store (as in the sibling helper
    # below): without it the resume write hits the real DB, and
    # whichever way it lands a svc-owned task stays pending past
    # teardown -- the held-replay task when the write succeeds
    # (CI 52906139850), the persist-retry task when it fails.
    durable_holds = []

    async def hold_store(records):
        durable_holds.extend(dict(r) for r in records)

    async def hold_remove(identities):
        pass

    svc._evidence_hold_store = hold_store
    svc._evidence_hold_remove_store = hold_remove

    # Active trailing DB pause on a real _SymbolQueue, with an
    # evaluated frontier already established at 0 (the bound
    # only engages against a known frontier).
    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    svc._evaluated_state[key] = [0, {}]
    pause = svc._pause_trailing_db(key, queue)
    assert queue.trailing_db_pause is pause

    async def rest_get(symbol, from_id, limit):
        return _rows(from_id, limit)

    client = BinanceWSClient(rest_get=rest_get)
    client.handler = svc.price_queue.put
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._BACKFILL_RETRY_SECONDS = 0.05
    client._BACKFILL_EXHAUSTED_COOLDOWN = 0.2
    client._REPLAY_FRONTIER_STALL_SECONDS = 0.3
    assert client._REPLAY_UNEVALUATED_MAX_IDS == 60_000
    # Production wiring: backpressure frontier, not the raw
    # evaluated frontier the saved-mark cap reads.
    assert svc._backpressure_frontier("BTCUSDT", "Futures") is None
    assert svc._evaluated_frontier(key) == 0
    client.set_evaluated_frontier_provider(svc._backpressure_frontier)
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = head
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    router = asyncio.ensure_future(svc._route_ticks())
    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    client._backfill_running.add("BTCUSDT")
    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    client._backfill_task_by_symbol["BTCUSDT"] = task
    client._backfill_tasks.add(task)
    try:
        # Catch-up longer than the bound completes into the pause
        # cursor while the DB is still down: resync_done issues
        # and clears market_busy instead of the fetch sleeping
        # at the bound forever.
        await asyncio.wait_for(task, timeout=6)
        assert client._last_agg_id["BTCUSDT"] == head
        assert "BTCUSDT" not in client._degraded
        assert await _wait_for(lambda: pause.through == head)
        assert pause.market_busy is False
        assert queue.qsize() == 0  # bounded cursor, nothing parked
        # DB returns: the pause resumes and clears.
        db_up["value"] = True
        assert await _wait_for(
            lambda: queue.trailing_db_pause is None, timeout=5)
        # Bound re-engages against the true frontier on resume.
        assert svc._backpressure_frontier(
            "BTCUSDT", "Futures") == svc._evaluated_frontier(key)
        # The paused replay interval was durably held, not spent.
        assert await _wait_for(lambda: any(
            r.get("observed_head_agg_id") == head
            for r in durable_holds)), durable_holds
    finally:
        for handle in list(client._retry_timers.values()):
            handle.cancel()
        extra = [t for t in client._backfill_tasks if t is not task]
        for t in (task, router, worker, *extra):
            if not t.done():
                t.cancel()
        await asyncio.gather(task, router, worker, *extra,
                             return_exceptions=True)
        svc.stop()
        await _cancel_service_background(svc)


# ── HOLD 19152: breaking the pause deadlock must not spend the
#    evidence. Replay ticks collected into a trailing DB pause
#    are rejected by TrailingPoint.from_payload (replay=True), so
#    the pause cursor retains only first/through; on DB return
#    the frontier must not advance over that interval until it
#    is re-simulated in true order or durably held owner-visible.
#    Actual trailing stop, production 60,000 bound, stop crossed
#    inside the paused interval. ───────────────────────────────

async def _run_trailing_pause_replay_interval(live_after_fetch):
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)

    head = 130_000
    crossing_id = 2_000
    db_up = {"value": False}
    moves, closes, durable_holds = [], [], []
    trigger = {
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("130"), "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "processed_events": {"ACTIVATED"},
        "profit_stop_mode": "TRAILING", "profit_stop_active": True,
        "profit_stop_trailing_value": Decimal("5"),
        "profit_stop_trailing_unit": "price_distance"}

    class _Life:
        async def update_sl_for_user_async(self, rec_id, user_id,
                                           new_sl, **kw):
            moves.append(Decimal(str(new_sl)))
            trigger["stop_loss"] = Decimal(str(new_sl))

        async def close_recommendation_async(self, **kw):
            closes.append(kw)
            svc.active_triggers[key] = []

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    svc._index_built_at = 1
    svc._held_replay_retry_seconds = 0.05
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [trigger]}
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(
            request_resync=MagicMock(return_value="launched")),
        client_for_market=lambda market: SimpleNamespace(
            verified_restart_prefix=AsyncMock(return_value=[])),
        replay_snapshot={})
    if live_after_fetch:
        # A durable trailing anchor before the interval and an
        # empty proven prefix: the pre-fix resume settles the
        # whole paused interval on the live point alone.
        from capitalguard.application.services.trailing_restart import (
            TrailingPoint)
        anchor = TrailingPoint("Futures", "BTCUSDT", 0, 1000,
                               Decimal("100"))
        state = {"highest": "100", "lowest": "100",
                 "last_trailing_sl": "95"}
        svc._trailing_latest = lambda rec_id: (7, (anchor, state))

    async def build_index():
        return db_up["value"]

    svc.build_triggers_index_preserving_state = build_index

    async def hold_store(records):
        durable_holds.extend(dict(r) for r in records)

    async def hold_remove(identities):
        pass

    svc._evidence_hold_store = hold_store
    svc._evidence_hold_remove_store = hold_remove

    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    svc._evaluated_state[key] = [0, {}]
    pause = svc._pause_trailing_db(key, queue)
    assert queue.trailing_db_pause is pause

    def price_at(agg_id):
        if agg_id < 1_000:
            return "100"
        if agg_id < crossing_id:
            return "120"  # peak: trailing stop ratchets to 115
        return "114"      # crosses the ratcheted stop inside

    async def rest_get(symbol, from_id, limit):
        return [{"a": from_id + i, "T": 1000 + from_id + i,
                 "p": price_at(from_id + i)}
                for i in range(limit)]

    svc._held_replay_rest = rest_get
    client = BinanceWSClient(rest_get=rest_get)
    client.handler = svc.price_queue.put
    client._acquire_rest_budget = AsyncMock(return_value=None)
    client._BACKFILL_COLLAPSE_AFTER_PAGES = 0
    client._BACKFILL_COLLAPSED_PAGE_PACE = 0
    client._BACKFILL_RETRY_SECONDS = 0.05
    client._BACKFILL_EXHAUSTED_COOLDOWN = 0.2
    client._REPLAY_FRONTIER_STALL_SECONDS = 0.3
    assert client._REPLAY_UNEVALUATED_MAX_IDS == 60_000
    client.set_evaluated_frontier_provider(svc._backpressure_frontier)
    client._last_agg_id["BTCUSDT"] = 0
    client._observed_head["BTCUSDT"] = head
    client._resync_buffers["BTCUSDT"] = []
    client._degraded.add("BTCUSDT")

    router = asyncio.ensure_future(svc._route_ticks())
    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    client._backfill_running.add("BTCUSDT")
    task = asyncio.ensure_future(client._backfill_symbol("BTCUSDT"))
    client._backfill_task_by_symbol["BTCUSDT"] = task
    client._backfill_tasks.add(task)
    try:
        await asyncio.wait_for(task, timeout=6)
        assert await _wait_for(lambda: pause.through == head)
        assert pause.market_busy is False
        expected_head = head
        if live_after_fetch:
            # HOLD 19156: fetch done (resync_done consumed), DB
            # still down, then a live tick lands in the pause
            # before the DB returns. Its presence must not let
            # resume settle the replay interval unevaluated.
            expected_head = head + 1
            queue.put_nowait({
                "symbol": "BTCUSDT", "market": "Futures",
                "scalar_source_market": "Futures",
                "low": "114", "high": "114", "close": "114",
                "agg_id": expected_head,
                "venue_ts": 1000 + expected_head})
            assert await _wait_for(
                lambda: pause.through == expected_head
                and pause.newest_live is not None)
        # Nothing evaluated yet: frontier still behind the interval.
        assert svc._evaluated_frontier(key) == 0
        assert not moves and not closes
        # DB returns: the paused replay interval is durably held
        # and re-simulated in order -- the trailing stop ratchets
        # on the in-interval peak and closes on the in-interval
        # crossing, instead of the frontier jumping the interval
        # and the result being invented from a later price.
        db_up["value"] = True
        assert await _wait_for(lambda: bool(closes), timeout=10), (
            moves, svc._evaluated_frontier(key), durable_holds)
        assert moves and max(moves) == Decimal("115"), moves
        assert durable_holds, "pause interval was not durably held"
        assert any(r.get("observed_head_agg_id") == expected_head
                   for r in durable_holds), durable_holds
        # Frontier advanced only through evaluated replay, never
        # jumped straight to the pause head on resume.
        assert svc._evaluated_frontier(key) < expected_head
    finally:
        for handle in list(client._retry_timers.values()):
            handle.cancel()
        held_tasks = _service_background_tasks(svc)
        extra = [t for t in client._backfill_tasks if t is not task]
        for t in (task, router, worker, *extra, *held_tasks):
            if not t.done():
                t.cancel()
        # Bounded teardown: a task that swallows cancellation
        # must name itself in the log with its stack instead of
        # parking this gather until the CI step cap (the
        # 120s+ hangs on this helper, 2026-12-31).
        teardown = (task, router, worker, *extra, *held_tasks)
        try:
            await asyncio.wait_for(
                asyncio.gather(*teardown, return_exceptions=True),
                timeout=10)
        except asyncio.TimeoutError:
            stuck = [t for t in teardown if not t.done()]
            for t in stuck:
                print(f"TEARDOWN STUCK {t.get_name()} {t.get_coro()}")
                t.print_stack()
            raise AssertionError(
                f"teardown tasks swallowed cancellation: {stuck}")


async def test_trailing_pause_replay_interval_resimulated_not_skipped():
    await _run_trailing_pause_replay_interval(live_after_fetch=False)


async def test_trailing_pause_replay_with_live_tick_not_skipped():
    # HOLD 19156: same interval, but a live tick arrives after
    # the fetch and before the DB returns; replay evidence in
    # the cursor forces the durable hold / re-simulation either
    # way, so the in-interval peak and stop crossing decide.
    await _run_trailing_pause_replay_interval(live_after_fetch=True)


async def test_held_replay_page_eval_failure_aborts_promptly():
    # A page-end tick whose core evaluation raises was dropped
    # without noting page completion, so _emit_held_points sat
    # in its 120s page wait and the whole held replay retried
    # from the start only after that wait -- one failing tick
    # stalls recovery 120s per attempt (the 120s+ CI hangs on
    # the two tests above). The page must abort promptly with
    # the hold standing, never clear on an unevaluated page.
    from decimal import Decimal
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [{
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("130"),
                     "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "native_order_kind": None,
        "profit_stop_mode": "NONE", "profit_stop_active": False}]}
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(
            request_resync=MagicMock(return_value="launched")),
        replay_snapshot={})

    async def evaluate_strategy(key_, triggers, tick):
        return []

    async def evaluate_core(trig, high, low, close=None, **kw):
        raise RuntimeError("core evaluation failed")

    svc._evaluate_strategy_actions = evaluate_strategy
    svc._evaluate_core_triggers = evaluate_core
    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    router = asyncio.ensure_future(svc._route_ticks())
    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    rows = [{"a": i, "T": 1000 + i, "p": "100"} for i in (1, 2, 3)]
    try:
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(
                svc._emit_held_points(
                    key, [{"id": 1, "key": key}], rows),
                timeout=5)
    finally:
        router.cancel()
        worker.cancel()
        await asyncio.gather(router, worker,
                             return_exceptions=True)
        await _cancel_service_background(svc)


async def test_held_replay_cancel_at_page_boundary_not_lost():
    # Cancellation delivered while the page wait completes is
    # suppressed by wait_for: the emitter then fetched and
    # emitted the NEXT page into a dead router/worker and
    # parked in its 120s wait, so teardown (and live shutdown)
    # gathered for ~120s before the retry loop noticed the
    # trigger had ended -- the pass-after-120s CI signature on
    # the two tests above. A cancelling emitter must stop at
    # the page boundary instead of resurrecting recovery.
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc.price_queue = asyncio.Queue()
    key = "BTCUSDT:Futures"
    rows = [{"a": i, "T": 1000 + i, "p": "100"} for i in (1, 2, 3)]
    task = asyncio.ensure_future(
        svc._emit_held_points(key, [{"id": 1, "key": key}], rows))
    assert await _wait_for(
        lambda: bool(svc.__dict__.get("_held_replay_events")))
    task.cancel()
    # Page completes in the same loop turn as the cancellation.
    svc._note_held_replay_complete(
        {"_held_replay_complete": (key, frozenset({1}), 3)})
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)


async def test_trailing_pause_resume_never_hangs_on_triggers_lock():
    # CI 52812102350: Core hung with an idle asyncio loop. The
    # only unbounded await added in ba6db74..00321fb is the
    # triggers-lock acquisition in _check_paused_trailing_db:
    # if that lock is contended by a task that never completes,
    # the symbol worker (and every router tick behind the same
    # lock) waits forever. Resume must stay paused and retry
    # instead of hanging.
    from types import SimpleNamespace

    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._trailing_pause_lock_timeout_seconds = 0.2
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [{"id": 1,
                                  "item_type": "recommendation"}]}

    async def build_index():
        return True

    svc.build_triggers_index_preserving_state = build_index
    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    pause = svc._pause_trailing_db(key, queue)
    pause.collect(key, {"symbol": "BTCUSDT", "market": "Futures",
                        "low": "114", "high": "114", "close": "114",
                        "agg_id": 10, "venue_ts": 1010,
                        "replay": True})
    assert pause.replay_first == 10

    await svc._triggers_lock.acquire()
    try:
        result = await asyncio.wait_for(
            svc._check_paused_trailing_db(key, queue, pause),
            timeout=2)
    finally:
        svc._triggers_lock.release()
    # Not resumed, not settled: the pause stands for retry.
    assert result == (False, None, [], False)
    assert queue.trailing_db_pause is pause


async def test_trailing_pause_lock_wait_keeps_symbol_degraded():
    # HOLD 19193: with transport_started the pause was detached
    # and the degraded state cleared BEFORE the bounded triggers-
    # lock wait, so the unevaluated interval vanished from
    # degraded_symbols() (and /ready) for the whole wait, until
    # the durable hold landed. The symbol must stay visibly
    # degraded until the hold is persisted or evaluation settles
    # it -- including when the worker is cancelled mid-wait.
    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._trailing_pause_lock_timeout_seconds = 5.0
    key = "BTCUSDT:Futures"
    svc.active_triggers = {key: [{"id": 1,
                                  "item_type": "recommendation"}]}

    async def build_index():
        return True

    svc.build_triggers_index_preserving_state = build_index
    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    svc._degraded_symbols.add("BTCUSDT")
    svc._worker_degraded.add(key)
    pause = svc._pause_trailing_db(key, queue)
    pause.collect(key, {"symbol": "BTCUSDT", "market": "Futures",
                        "low": "114", "high": "114", "close": "114",
                        "agg_id": 10, "venue_ts": 1010,
                        "replay": True})
    # resync_done reaches the pause cursor: transport free again
    # (market_busy False) with transport_started set, while the
    # symbol degraded state still stands until disposition.
    pause.collect(key, {"control": "resync_done",
                        "symbol": "BTCUSDT", "market": "Futures"})
    assert pause.transport_started and not pause.market_busy
    assert pause.replay_first == 10
    assert svc.degraded_symbols() == ["BTCUSDT"]

    await svc._triggers_lock.acquire()
    task = asyncio.ensure_future(
        svc._check_paused_trailing_db(key, queue, pause))
    try:
        await asyncio.sleep(0.2)
        assert not task.done()
        # Mid-wait: the unevaluated interval is still owner-visible.
        assert svc.degraded_symbols() == ["BTCUSDT"], (
            svc.degraded_symbols())
        assert "BTCUSDT" in svc._degraded_symbols
        assert key in svc._worker_degraded
        # Cancelling the worker mid-wait must not lose the pause
        # or its degraded visibility either.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert queue.trailing_db_pause is pause
        assert svc.degraded_symbols() == ["BTCUSDT"]
    finally:
        svc._triggers_lock.release()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_proven_tape_keeps_symbol_degraded_until_evaluated():
    # HOLD 19196: the proven-tape branch cleared the resync
    # degraded state when it RETURNED the tape, before the
    # worker evaluated the interval -- /ready went green while
    # the recovered interval was still unevaluated on the live
    # path. The symbol must stay degraded between tape return
    # and replay completion, and clear only after evaluation.
    from decimal import Decimal
    from types import SimpleNamespace

    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.services.trailing_restart import (
        TrailingRecoveryFence)
    from capitalguard.application.strategy.engine import StrategyEngine
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    key = "BTCUSDT:Futures"
    trigger = {
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("130"),
                     "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "native_order_kind": None,
        "profit_stop_mode": "TRAILING", "profit_stop_active": True}
    svc.active_triggers = {key: [trigger]}

    async def build_index():
        return True

    svc.build_triggers_index_preserving_state = build_index
    fence = TrailingRecoveryFence(1, 7, 9)
    tape = [{"symbol": "BTCUSDT", "market": "Futures",
             "scalar_source_market": "Futures",
             "low": "100", "high": "100", "close": "100",
             "replay": True, "venue_ts": 1009, "agg_id": 9}]

    async def prepare(key_, point, not_after=None):
        return None, fence, list(tape)

    svc._prepare_trailing_restart = prepare

    evaluating = asyncio.Event()
    release = asyncio.Event()
    newer_evaluating = asyncio.Event()
    newer_release = asyncio.Event()
    evaluated = []

    async def evaluate_strategy(key_, triggers, tick):
        if tick["agg_id"] == 20:
            newer_evaluating.set()
            await _await_named(
                newer_release.wait(), 10,
                "proven-tape newer evaluation release")
        else:
            evaluating.set()
            await _await_named(
                release.wait(), 10,
                "proven-tape evaluation release")
        evaluated.append(tick["agg_id"])
        return []

    async def evaluate_core(trig, high, low, close=None, **kw):
        return []

    svc._evaluate_strategy_actions = evaluate_strategy
    svc._evaluate_core_triggers = evaluate_core

    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    svc._degraded_symbols.add("BTCUSDT")
    svc._worker_degraded.add(key)
    pause = svc._pause_trailing_db(key, queue)
    pause.collect(key, {"symbol": "BTCUSDT", "market": "Futures",
                        "scalar_source_market": "Futures",
                        "low": "100", "high": "100", "close": "100",
                        "agg_id": 10, "venue_ts": 1010})
    pause.collect(key, {"control": "resync_done",
                        "symbol": "BTCUSDT", "market": "Futures"})
    assert pause.transport_started and not pause.market_busy
    assert svc.degraded_symbols() == ["BTCUSDT"]

    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    try:
        # Tape returned and its first point is being evaluated:
        # the interval is not settled yet, so the symbol must
        # still read degraded (owner face and /ready alike).
        await _await_named(
            evaluating.wait(), 5, "proven-tape evaluating start")
        assert queue.trailing_db_pause is None
        assert svc.degraded_symbols() == ["BTCUSDT"], (
            svc.degraded_symbols())
        assert "BTCUSDT" in svc._degraded_symbols
        assert key in svc._worker_degraded
        # Evaluation completes: only now the degraded state lifts.
        release.set()
        if not await _wait_for(
                lambda: svc.degraded_symbols() == [], timeout=5):
            _dump_task_stacks("proven-tape degraded clear")
            raise AssertionError(
                "proven-tape degraded clear timed out after 5s; "
                f"degraded={svc.degraded_symbols()} "
                f"evaluated={evaluated}; task stacks printed above")
        assert evaluated == [9, 10]
        assert "BTCUSDT" not in svc._degraded_symbols
        assert key not in svc._worker_degraded
    finally:
        release.set()
        newer_release.set()
        worker.cancel()
        # Bounded teardown: a worker swallowing cancellation
        # names itself with its stack instead of parking this
        # gather until the CI step cap.
        try:
            await asyncio.wait_for(
                asyncio.gather(worker, return_exceptions=True),
                timeout=10)
        except asyncio.TimeoutError:
            _dump_task_stacks("proven-tape teardown")
            raise AssertionError(
                "proven-tape teardown timed out after 10s; "
                "task stacks printed above")
        await _cancel_service_background(svc)


def _overlap_service():
    from capitalguard.application.services.alert_service import (
        AlertService, _SymbolQueue)
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    svc.price_queue = asyncio.Queue()
    key = "BTCUSDT:Futures"
    queue = _SymbolQueue(maxsize=1000)
    svc._symbol_queues[key] = queue
    svc._degraded_symbols.add("BTCUSDT")
    svc._worker_degraded.add(key)

    async def build_index():
        return True

    svc.build_triggers_index_preserving_state = build_index
    return svc, key, queue


async def _route_control(svc, ctrl):
    await svc.price_queue.put(
        {"control": ctrl, "symbol": "BTCUSDT",
         "market": "Futures"})


async def test_newer_episode_survives_proven_tape_clear():
    # HOLD 19204: the pending clear after tape evaluation had no
    # episode identity. A newer resync_start routed during tape
    # evaluation registered its own pending completion; the old
    # tape's clear popped that completion, so the newer done
    # could never lift degradation -- stuck degraded forever.
    from decimal import Decimal

    from capitalguard.application.services.trailing_restart import (
        TrailingRecoveryFence)
    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)

    svc, key, queue = _overlap_service()
    trigger = {
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("130"),
                     "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "native_order_kind": None,
        "profit_stop_mode": "TRAILING", "profit_stop_active": True}
    svc.active_triggers = {key: [trigger]}
    fence = TrailingRecoveryFence(1, 7, 9)
    tape = [{"symbol": "BTCUSDT", "market": "Futures",
             "scalar_source_market": "Futures",
             "low": "100", "high": "100", "close": "100",
             "replay": True, "venue_ts": 1009, "agg_id": 9}]

    async def prepare(key_, point, not_after=None):
        return None, fence, list(tape)

    svc._prepare_trailing_restart = prepare
    evaluating = asyncio.Event()
    release = asyncio.Event()
    newer_evaluating = asyncio.Event()
    newer_release = asyncio.Event()
    evaluated = []

    async def evaluate_strategy(key_, triggers, tick):
        if tick["agg_id"] == 20:
            newer_evaluating.set()
            await newer_release.wait()
        else:
            evaluating.set()
            await release.wait()
        evaluated.append(tick["agg_id"])
        return []

    async def evaluate_core(trig, high, low, close=None, **kw):
        return []

    svc._evaluate_strategy_actions = evaluate_strategy
    svc._evaluate_core_triggers = evaluate_core
    pause = svc._pause_trailing_db(key, queue)
    pause.collect(key, {"symbol": "BTCUSDT", "market": "Futures",
                        "scalar_source_market": "Futures",
                        "low": "100", "high": "100", "close": "100",
                        "agg_id": 10, "venue_ts": 1010})
    pause.collect(key, {"control": "resync_done",
                        "symbol": "BTCUSDT", "market": "Futures"})
    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await asyncio.wait_for(evaluating.wait(), timeout=5)
        # Newer episode through the router while the old tape is
        # still evaluating: start, its replay evidence, done.
        await _route_control(svc, "resync_start")
        await svc.price_queue.put(
            {"symbol": "BTCUSDT", "market": "Futures",
             "scalar_source_market": "Futures",
             "low": "100", "high": "100", "close": "100",
             "replay": True, "venue_ts": 1020, "agg_id": 20})
        await _route_control(svc, "resync_done")
        assert await _wait_for(
            lambda: "BTCUSDT" in svc._pending_resync_completion,
            timeout=5), svc._pending_resync_completion
        release.set()
        # Old tape drains; the worker then consumes the newer
        # start and blocks evaluating its replay evidence. The
        # old clear must not have deleted the newer episode's
        # degraded state or pending completion.
        await asyncio.wait_for(newer_evaluating.wait(), timeout=5)
        assert evaluated == [9, 10], evaluated
        assert svc.degraded_symbols() == ["BTCUSDT"], (
            svc.degraded_symbols())
        assert "BTCUSDT" in svc._pending_resync_completion
        newer_release.set()
        assert await _wait_for(
            lambda: svc.degraded_symbols() == [], timeout=5), (
            svc.degraded_symbols(),
            svc._pending_resync_completion)
        assert "BTCUSDT" not in svc._pending_resync_completion
    finally:
        release.set()
        newer_release.set()
        worker.cancel()
        router.cancel()
        await asyncio.gather(worker, router,
                             return_exceptions=True)
        await _cancel_service_background(svc)


async def test_newer_episode_survives_hold_persist_clear():
    # HOLD 19204, second path: the same identity-less clear ran
    # after the durable hold write landed. A newer episode routed
    # during the lock wait / hold write lost its pending
    # completion to the old clear and stayed degraded forever.
    from decimal import Decimal

    from capitalguard.infrastructure.db.models import (
        RecommendationStatusEnum)

    svc, key, queue = _overlap_service()
    svc.active_triggers = {key: [{
        "id": 1, "item_type": "recommendation", "user_id": "111",
        "status": RecommendationStatusEnum.ACTIVE, "side": "LONG",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("130"),
                     "close_percent": 100.0}],
        "asset": "BTCUSDT", "market": "Futures",
        "native_order_kind": None,
        "profit_stop_mode": "TRAILING",
        "profit_stop_active": True}]}
    newer_evaluating = asyncio.Event()
    newer_release = asyncio.Event()

    async def evaluate_strategy(key_, triggers, tick):
        if tick["agg_id"] == 20:
            newer_evaluating.set()
            await newer_release.wait()
        return []

    async def evaluate_core(trig, high, low, close=None, **kw):
        return []

    svc._evaluate_strategy_actions = evaluate_strategy
    svc._evaluate_core_triggers = evaluate_core
    persisting = asyncio.Event()
    release = asyncio.Event()

    persisted = []

    async def persist(records):
        persisting.set()
        await release.wait()
        persisted.append(records)
        return True

    svc._persist_evidence_holds = persist
    pause = svc._pause_trailing_db(key, queue)
    pause.collect(key, {"symbol": "BTCUSDT", "market": "Futures",
                        "low": "114", "high": "114", "close": "114",
                        "agg_id": 10, "venue_ts": 1010,
                        "replay": True})
    pause.collect(key, {"control": "resync_done",
                        "symbol": "BTCUSDT", "market": "Futures"})
    assert pause.transport_started and not pause.market_busy
    worker = asyncio.ensure_future(svc._symbol_worker(key, queue))
    svc._symbol_workers[key] = worker
    router = asyncio.ensure_future(svc._route_ticks())
    try:
        await asyncio.wait_for(persisting.wait(), timeout=5)
        # A second, unheld trigger so the newer episode's
        # replay evidence actually evaluates (the held one is
        # filtered from live evaluation by design).
        svc.active_triggers[key].append(
            dict(svc.active_triggers[key][0], id=2))
        # Newer episode through the router while the hold write
        # is still in flight: start, replay evidence, done.
        await _route_control(svc, "resync_start")
        await svc.price_queue.put(
            {"symbol": "BTCUSDT", "market": "Futures",
             "scalar_source_market": "Futures",
             "low": "100", "high": "100", "close": "100",
             "replay": True, "venue_ts": 1020, "agg_id": 20})
        await _route_control(svc, "resync_done")
        assert await _wait_for(
            lambda: "BTCUSDT" in svc._pending_resync_completion,
            timeout=5), svc._pending_resync_completion
        release.set()
        # Hold lands; the worker then consumes the newer start
        # and blocks evaluating its replay evidence. The landed
        # hold's clear must not have deleted the newer state.
        await asyncio.wait_for(newer_evaluating.wait(), timeout=5)
        assert persisted
        assert svc.degraded_symbols() == ["BTCUSDT"], (
            svc.degraded_symbols())
        assert "BTCUSDT" in svc._pending_resync_completion
        newer_release.set()
        assert await _wait_for(
            lambda: svc.degraded_symbols() == [], timeout=5), (
            svc.degraded_symbols(),
            svc._pending_resync_completion)
        assert "BTCUSDT" not in svc._pending_resync_completion
    finally:
        release.set()
        newer_release.set()
        worker.cancel()
        router.cancel()
        await asyncio.gather(worker, router,
                             return_exceptions=True)
        await _cancel_service_background(svc)


async def test_stop_ends_hold_background_tasks_without_cancellation():
    # CI 52906139850: a svc-owned held-replay task outlived its
    # test and was destroyed pending. stop() must end the
    # service's own background loops (held replay waiting on the
    # trigger index, hold-persist retry sleeping between writes)
    # by itself, not leave them for the loop to destroy.
    from types import SimpleNamespace

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(), replay_snapshot={})
    svc._hold_persist_retry_seconds = 0.05
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 1,
              "symbol": "BTCUSDT", "market": "Futures"}
    async def failing_store(records):
        raise RuntimeError("durable store down")

    svc._evidence_hold_store = failing_store
    svc._hold_evidence_gap([record])
    svc._schedule_hold_persist_retry([record])
    svc._schedule_held_replay([record])
    background = _service_background_tasks(svc)
    assert len(background) == 2, background
    await asyncio.sleep(0.1)
    assert all(not t.done() for t in background)
    svc.stop()
    await asyncio.wait_for(
        asyncio.gather(*background, return_exceptions=True),
        timeout=2)
    assert all(t.done() and not t.cancelled() for t in background)


def _stop_test_service():
    from types import SimpleNamespace

    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.application.strategy.engine import StrategyEngine

    class _Life:
        pass

    svc = AlertService(_Life(), None, None,
                       StrategyEngine(lifecycle_service=None))
    svc.streamer = SimpleNamespace(
        client=SimpleNamespace(), replay_snapshot={})
    return svc


async def test_shielded_hold_write_registered_until_it_lands():
    # Reviewer HOLD on 11a5beae: _await_hold_store_write shields
    # the write task, so a cancelled/timed-out caller leaves it
    # running -- but nothing registered it, so stop() could not
    # drain it and the loop destroyed it pending. The write must
    # sit in the service ownership registry from start until it
    # lands, surviving its caller's cancellation.
    svc = _stop_test_service()
    gate = asyncio.Event()
    started = asyncio.Event()

    async def gated_store(records):
        started.set()
        await gate.wait()

    svc._evidence_hold_store = gated_store
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 1,
              "symbol": "BTCUSDT", "market": "Futures"}
    write = svc._start_hold_store_write([record])
    generations = svc._hold_generations([record])

    async def caller():
        await svc._await_hold_store_write(
            write, [record], generations)

    waiting = asyncio.ensure_future(caller())
    await asyncio.wait_for(started.wait(), timeout=2)
    assert write in svc.__dict__.get("_hold_store_write_tasks", ())
    assert write in _service_background_tasks(svc)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    # Shielded: caller cancellation does not kill the write, and
    # the registry still owns it while it is in flight.
    assert not write.done()
    assert write in svc.__dict__["_hold_store_write_tasks"]
    gate.set()
    await asyncio.wait_for(write, timeout=2)
    await asyncio.sleep(0)
    assert write not in svc.__dict__.get(
        "_hold_store_write_tasks", ())
    await _cancel_service_background(svc)


async def test_stop_waits_for_blocked_db_write_to_land_on_real_bg_thread():
    # Reviewer HOLD on fa515e07: cancelling the asyncio wrapper
    # does not wait for the to_thread worker, so stop() could
    # drain the write registry and stop the loop before the DB
    # write landed. With the sync store blocked in its thread,
    # stop() must not return until the write actually lands.
    import threading
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import AlertService

    write_started = threading.Event()
    release_write = threading.Event()
    order = []

    class _OkStreamer:
        def start(self, *args, **kwargs):
            pass

        def stop(self):
            pass

    svc = AlertService(
        lifecycle_service=MagicMock(),
        price_service=MagicMock(),
        repo=MagicMock(),
        strategy_engine=MagicMock(),
        streamer=_OkStreamer(),
    )

    def blocked_store(records):
        write_started.set()
        release_write.wait(timeout=30)
        order.append("landed")

    svc._persist_holds_sync = blocked_store
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 1,
              "symbol": "BTCUSDT", "market": "Futures"}
    svc.start()
    stop_thread = None
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running()), "bg thread did not start"

        async def launch():
            return svc._start_hold_store_write([record])

        write = await asyncio.wait_for(
            asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                launch(), svc._bg_loop)),
            timeout=5)
        assert await _wait_for(write_started.is_set), \
            "hold write never started on the bg loop"
        assert write in svc.__dict__.get(
            "_hold_store_write_tasks", ())

        def run_stop():
            svc.stop()
            order.append("stop_returned")

        stop_thread = threading.Thread(target=run_stop)
        stop_thread.start()
        await asyncio.sleep(1.0)
        assert stop_thread.is_alive(), \
            "stop() returned before the blocked DB write landed"
        assert order == []
    finally:
        release_write.set()
        if stop_thread is not None:
            stop_thread.join(timeout=10)
        elif svc.is_running():
            svc.stop()
    assert order == ["landed", "stop_returned"], order
    assert not svc.is_running(), "bg thread did not exit on stop()"
    assert write.done() and not write.cancelled()
    assert write not in svc.__dict__.get(
        "_hold_store_write_tasks", ())
    pending = [t for t in asyncio.all_tasks(svc._bg_loop)
               if not t.done()]
    assert pending == [], pending


async def test_stop_drains_rebuild_tasks_on_real_bg_thread():
    # Reviewer HOLD on fa515e07: the rebuild task sat outside
    # the background-task helper and had no isolated drain test
    # on a real loop. Both the startup rebuild task and a
    # scheduled rebuild must be tracked and drained by stop().
    import threading
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import AlertService

    rebuild_started = threading.Event()

    class _OkStreamer:
        def start(self, *args, **kwargs):
            pass

        def stop(self):
            pass

    svc = AlertService(
        lifecycle_service=MagicMock(),
        price_service=MagicMock(),
        repo=MagicMock(),
        strategy_engine=MagicMock(),
        streamer=_OkStreamer(),
    )

    async def gated_rebuild():
        rebuild_started.set()
        await asyncio.sleep(3600)
        return True

    svc._rebuild_with_retry = gated_rebuild
    svc._rebuild_missed = True
    svc.start()
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running()), "bg thread did not start"
        assert await _wait_for(rebuild_started.is_set), \
            "startup rebuild never started"
        rebuild = svc.__dict__.get("_rebuild_task")
        assert rebuild is not None and not rebuild.done()
        assert rebuild in _service_background_tasks(svc)
        assert svc.schedule_rebuild_index() is True
        scheduled = list(svc.__dict__.get("_background_futures", ()))
        assert scheduled and not scheduled[0].done()
    finally:
        svc.stop()
    assert await _wait_for(lambda: not svc.is_running()), \
        "bg thread did not exit on stop()"
    assert rebuild.done(), "rebuild task not drained by stop()"
    assert all(f.done() for f in scheduled), \
        "scheduled rebuild not drained by stop()"
    pending = [t for t in asyncio.all_tasks(svc._bg_loop)
               if not t.done()]
    assert pending == [], pending


def _shutdown_write_service():
    import threading
    from unittest.mock import MagicMock

    from capitalguard.application.services.alert_service import AlertService

    class _OkStreamer:
        def start(self, *args, **kwargs):
            pass

        def stop(self):
            pass

    svc = AlertService(
        lifecycle_service=MagicMock(),
        price_service=MagicMock(),
        repo=MagicMock(),
        strategy_engine=MagicMock(),
        streamer=_OkStreamer(),
    )
    svc._stop_drain_timeout_seconds = 0.3
    # Settlement debt is durable in production; capture it here so
    # these shutdown tests never write debt into the shared test
    # database for a later service to recover.
    svc._debt_entries = []

    async def capture_debt(entry):
        svc._debt_entries.append(entry)
    svc._evidence_hold_debt_store = capture_debt
    return svc, threading


async def _launch_shutdown_write(svc, record):
    async def launch():
        return svc._start_hold_store_write([record])

    return await asyncio.wait_for(
        asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
            launch(), svc._bg_loop)),
        timeout=5)


async def test_stop_bounded_and_settles_stuck_hold_write():
    # Reviewer HOLD on 51826ce3: stop() awaited write landing
    # with no bound, so a permanently stuck writer meant stop()
    # never returned. The drain must be bounded, name the stuck
    # write, and settle it explicitly as outstanding debt --
    # never count it drained.
    svc, threading = _shutdown_write_service()
    write_started = threading.Event()
    release_write = threading.Event()

    def stuck_store(records):
        write_started.set()
        release_write.wait(timeout=30)

    svc._persist_holds_sync = stuck_store
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 1,
              "symbol": "BTCUSDT", "market": "Futures"}
    svc.start()
    stop_thread = threading.Thread(target=svc.stop)
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running())
        await _launch_shutdown_write(svc, record)
        assert await _wait_for(write_started.is_set)
        stop_thread.start()
        stop_thread.join(timeout=5)
        assert not stop_thread.is_alive(), \
            "stop() never returned with a stuck hold writer"
        settlements = svc.__dict__.get(
            "_stop_unsettled_hold_writes", [])
        assert [s["reason"] for s in settlements] == [
            "hold_write_stuck_at_shutdown"], settlements
        assert settlements[0]["identities"] == [
            ("BTCUSDT:Futures", "recommendation", 1)]
        assert any(
            "hold_write_stuck_at_shutdown" in error
            for error in svc.__dict__.get(
                "_stop_drain_errors", [])), \
            svc.__dict__.get("_stop_drain_errors")
        pending = svc.__dict__.get("_hold_persist_pending", [])
        assert [svc._hold_identity(r) for r in pending] == [
            ("BTCUSDT:Futures", "recommendation", 1)], pending
        assert "BTCUSDT" in svc.__dict__.get(
            "_hold_persist_blocked_symbols", set())
        assert settlements[0]["durable"] is True
        assert [e["reason"] for e in svc._debt_entries] == [
            "hold_write_stuck_at_shutdown"], svc._debt_entries
        assert svc.feed_diagnostics()["hold_write_debt"][0][
            "durable"] is True
    finally:
        release_write.set()
        if stop_thread.is_alive():
            stop_thread.join(timeout=5)
        await asyncio.sleep(0.1)


async def test_stop_real_thread_debt_write_lands_late():
    # Timing gap on a real bg thread: the hold write is stuck,
    # the drain expires, and the settlement debt write itself is
    # a real thread that lands only after each per-attempt
    # timeout. The timeout must not cancel the wrapper and lose
    # the landing, and stop()'s join must reserve the full
    # debt-write limit so it returns only once the debt is
    # durable -- never declaring a hard outage for a write that
    # lands late inside the reserved budget.
    import time as _time

    svc, threading = _shutdown_write_service()
    svc._stop_drain_timeout_seconds = 0.2
    svc._hold_debt_persist_timeout_seconds = 0.15
    svc._hold_debt_persist_attempts = 3
    # Real sync debt path (to_thread), not the async capture.
    svc._evidence_hold_debt_store = None
    debt_landed = threading.Event()
    debt_entries = []

    def slow_debt_store(entry):
        _time.sleep(0.6)
        debt_entries.append(entry)
        debt_landed.set()

    svc._persist_hold_debt_sync = slow_debt_store
    write_started = threading.Event()
    release_write = threading.Event()

    def stuck_store(records):
        write_started.set()
        release_write.wait(timeout=30)

    svc._persist_holds_sync = stuck_store
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 3,
              "symbol": "BTCUSDT", "market": "Futures"}
    svc.start()
    stop_thread = threading.Thread(target=svc.stop)
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running())
        await _launch_shutdown_write(svc, record)
        assert await _wait_for(write_started.is_set)
        stop_thread.start()
        stop_thread.join(timeout=10)
        assert not stop_thread.is_alive(), \
            "stop() never returned with a late-landing debt write"
        assert debt_landed.is_set(), \
            "stop() returned before the debt write landed"
        settlements = svc.__dict__.get(
            "_stop_unsettled_hold_writes", [])
        assert [s["reason"] for s in settlements] == [
            "hold_write_stuck_at_shutdown"], settlements
        assert settlements[0]["durable"] is True, settlements
        assert not any(
            "hold_write_debt_persist_failed" in error
            for error in svc.__dict__.get(
                "_stop_drain_errors", [])), \
            svc.__dict__.get("_stop_drain_errors")
        assert "stop_bg_thread_join_timeout" not in \
            svc.__dict__.get("_stop_drain_errors", [])
        assert debt_entries and debt_entries[0]["reason"] == \
            "hold_write_stuck_at_shutdown", debt_entries
    finally:
        release_write.set()
        if stop_thread.is_alive():
            stop_thread.join(timeout=5)
        await asyncio.sleep(0.1)


async def test_stop_debt_worker_slower_than_budget_is_unknown():
    # Reviewer HOLD on 11246df1, reproduced with a slow sync debt
    # worker: per-attempt timeouts named TimeoutError a hard
    # storage outage and stop() returned before the write landed,
    # then the workers completed their writes after the return.
    # A worker still active at the declared deadline is
    # pending/unknown -- never a confirmed hard outage -- no
    # duplicate workers are spawned beside it, and its late
    # landing updates the owner state even after loop.stop().
    import time as _time

    svc, threading = _shutdown_write_service()
    svc._stop_drain_timeout_seconds = 0.2
    svc._hold_debt_persist_timeout_seconds = 0.1
    svc._hold_debt_persist_attempts = 3
    # Declared debt budget: 3x0.1 + 0.25+0.5 sleeps + 0.1 final
    # window = 1.15s. The worker below is slower than all of it.
    svc._evidence_hold_debt_store = None
    debt_calls = []
    debt_landed = threading.Event()

    def slow_debt_store(entry):
        debt_calls.append(entry)
        _time.sleep(1.8)
        debt_landed.set()

    svc._persist_hold_debt_sync = slow_debt_store
    write_started = threading.Event()
    release_write = threading.Event()

    def stuck_store(records):
        write_started.set()
        release_write.wait(timeout=30)

    svc._persist_holds_sync = stuck_store
    record = {"key": "BTCUSDT:Futures",
              "item_type": "recommendation", "id": 4,
              "symbol": "BTCUSDT", "market": "Futures"}
    svc.start()
    stop_thread = threading.Thread(target=svc.stop)
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running())
        await _launch_shutdown_write(svc, record)
        assert await _wait_for(write_started.is_set)
        stop_thread.start()
        stop_thread.join(timeout=10)
        assert not stop_thread.is_alive(), \
            "stop() never returned with an over-budget debt worker"
        assert not debt_landed.is_set(), \
            "test premise broken: worker landed inside the budget"
        settlements = svc.__dict__.get(
            "_stop_unsettled_hold_writes", [])
        assert len(settlements) == 1, settlements
        entry = settlements[0]
        assert entry["durable"] is False, entry
        assert entry.get("persist_state") == "unknown", entry
        errors = svc.__dict__.get("_stop_drain_errors", [])
        assert any("hold_write_debt_persist_unknown" in e
                   for e in errors), errors
        assert not any("hold_write_debt_persist_failed" in e
                       for e in errors), errors
        assert len(debt_calls) == 1, \
            "duplicate debt workers spawned beside a pending one"
        face = svc.feed_diagnostics()["hold_write_debt"][0]
        assert face["persist_state"] == "unknown", face
        assert face["durable"] is False, face
        # The worker lands late, after loop.stop(): the owner
        # state must become durable and the unknown name retract.
        assert await _wait_for(debt_landed.is_set, timeout=5)
        assert await _wait_for(
            lambda: entry.get("persist_state") == "durable",
            timeout=5), entry
        assert entry["durable"] is True, entry
        assert not any("hold_write_debt_persist_unknown" in e
                       for e in svc.__dict__.get(
                           "_stop_drain_errors", [])), \
            svc.__dict__.get("_stop_drain_errors")
        assert len(debt_calls) == 1, debt_calls
    finally:
        release_write.set()
        if stop_thread.is_alive():
            stop_thread.join(timeout=5)
        await asyncio.sleep(0.1)


async def test_stop_retries_then_settles_failed_hold_write():
    # Reviewer HOLD on 51826ce3: a write failing during
    # shutdown was gathered with return_exceptions=True and
    # counted drained with no durable hold. It must get one
    # bounded retry inside the drain budget, then be settled
    # explicitly as outstanding debt with a named error.
    svc, threading = _shutdown_write_service()
    attempts = []
    gate = threading.Event()

    def failing_store(records):
        attempts.append(list(records))
        gate.wait(timeout=30)
        raise RuntimeError("durable store down")

    svc._persist_holds_sync = failing_store
    record = {"key": "ETHUSDT:Futures",
              "item_type": "recommendation", "id": 2,
              "symbol": "ETHUSDT", "market": "Futures"}
    svc.start()
    stop_thread = threading.Thread(target=svc.stop)
    try:
        assert await _wait_for(
            lambda: svc.is_running()
            and svc._bg_loop is not None
            and svc._bg_loop.is_running())
        await _launch_shutdown_write(svc, record)
        assert await _wait_for(lambda: len(attempts) == 1)
        stop_thread.start()
        await asyncio.sleep(0.05)
        gate.set()
        stop_thread.join(timeout=5)
        assert not stop_thread.is_alive(), \
            "stop() never returned with a failing hold store"
        assert len(attempts) == 2, \
            "failed shutdown write got no bounded retry"
        settlements = svc.__dict__.get(
            "_stop_unsettled_hold_writes", [])
        assert [s["reason"] for s in settlements] == [
            "hold_write_failed_at_shutdown"], settlements
        assert settlements[0]["error"] == "RuntimeError"
        assert settlements[0]["identities"] == [
            ("ETHUSDT:Futures", "recommendation", 2)]
        assert any(
            "hold_write_failed_at_shutdown" in error
            for error in svc.__dict__.get(
                "_stop_drain_errors", [])), \
            svc.__dict__.get("_stop_drain_errors")
        pending = svc.__dict__.get("_hold_persist_pending", [])
        assert [svc._hold_identity(r) for r in pending] == [
            ("ETHUSDT:Futures", "recommendation", 2)], pending
        assert "ETHUSDT" in svc.__dict__.get(
            "_hold_persist_blocked_symbols", set())
        assert settlements[0]["durable"] is True
        assert [e["reason"] for e in svc._debt_entries] == [
            "hold_write_failed_at_shutdown"], svc._debt_entries
    finally:
        gate.set()
        if stop_thread.is_alive():
            stop_thread.join(timeout=5)
