"""Monitoring chain (MON), offline end to end: real AlertService router + symbol worker iterations, real trigger index
built from the DB, real StrategyEngine, real LifecycleService, real publication outbox service and real session scope
(SQLite, or PostgreSQL when CG_TEST_PG_URL is set). Controlled feed: ticks are put on price_queue, so the real
_route_ticks -> _dispatch_to_symbol -> _symbol_worker path runs (not a direct _symbol_worker call). Nothing here proves
the live Binance feed, the live process, Telegram delivery, or the thread/loop hop of the production runtime:
- the loop is started with asyncio tasks in the test loop (not AlertService.start()'s background thread);
- the post-commit index rebuild request is HONOURED by a stub that schedules the real build_triggers_index
  (parametrised on/off); the worker's inline refresh after a lifecycle mutation is what keeps the index current;
- deliveries stay PENDING rows (no outbox worker, no Telegram).
"""
import asyncio
from datetime import datetime, timedelta, timezone
import threading
import types
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import OrderType
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatus,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

from tests.test_reconcile_independent_session import registry  # noqa: F401  (real registry fixture + DB cleanup)

pytestmark = pytest.mark.asyncio

KEY = "BTCUSDT:Futures"
CHANNEL = -1009990001
D = Decimal


class _Env:
    def __init__(self, registry, side, status, entry, sl, targets, honour_rebuild, real_scheduler=False, market="Futures", created_active=False, order_type=None, created_days_ago=0):
        self.s = registry()
        self.repo = RecommendationRepository()
        user = UserRepository(self.s).find_or_create(telegram_id=7911, first_name="A")
        # The recommendation predates any replay window built before
        # this fixture runs (SQLite created_at is second-precision;
        # a window stamped before creation correctly excludes it).
        rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side=side, entry=D(entry), stop_loss=D(sl),
                             targets=targets, status=status, market=market,
                             created_at=datetime.now(timezone.utc) - timedelta(days=created_days_ago),
                             order_type=order_type or (OrderType.MARKET if created_active else OrderType.LIMIT))
        self.s.add(rec)
        self.s.commit()
        self.s.flush()
        if created_active:
            self.s.add(RecommendationEvent(recommendation_id=rec.id, event_type="CREATED_ACTIVE", event_data={"mode": "MARKET"}))
        self.s.add(PublishedMessage(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=20))
        self.s.commit()
        self.rec_id = rec.id
        self.outbox = PublicationOutboxService(self.repo, MagicMock())
        self.life = LifecycleService(repo=self.repo, notifier=MagicMock(), outbox_service=self.outbox)
        async def _no_cached_price(asset, market):
            return None  # the card update asks for a cached live price; none is available offline
        price_service = types.SimpleNamespace(get_cached_price=_no_cached_price)
        self.svc = AlertService(self.life, price_service, self.repo, StrategyEngine(lifecycle_service=self.life))
        self.svc._triggers_lock = asyncio.Lock()
        self.svc._workers_lock = asyncio.Lock()
        self.life.alert_service = self.svc
        self.rebuilds_requested = 0
        self.rebuild_tasks = []
        self.honour = honour_rebuild

        # Production schedule_rebuild_index is thread-safe
        # (run_coroutine_threadsafe onto the alert loop) and lifecycle
        # writers now run in a worker thread, so the stub must honour
        # the same contract: schedule onto the test loop from any thread.
        # _Env is also built by synchronous tests (no running loop): then
        # an honoured rebuild runs to completion synchronously instead of
        # assuming a loop exists at construction time.
        try:
            _test_loop = asyncio.get_running_loop()
        except RuntimeError:
            _test_loop = None
        _owner_thread = threading.get_ident()

        def _schedule():
            self.rebuilds_requested += 1
            if self.honour:
                def _create():
                    self.rebuild_tasks.append(
                        asyncio.ensure_future(self.svc.build_triggers_index()))
                if _test_loop is not None:
                    _test_loop.call_soon_threadsafe(_create)
                elif threading.get_ident() == _owner_thread:
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        asyncio.run(self.svc.build_triggers_index())
                    else:
                        _create()
                else:
                    asyncio.run(self.svc.build_triggers_index())
            return True
        self.real_scheduler = real_scheduler
        if not real_scheduler:
            self.svc.schedule_rebuild_index = _schedule
        # real_scheduler: the REAL schedule_rebuild_index -> _schedule_on_background_loop -> _rebuild_with_retry ->
        # build_triggers_index path runs; the 'background loop' is the test loop (set in start()).
        self.svc.price_queue = asyncio.Queue()
        self.router = None

    async def start(self):
        assert await self.svc.build_triggers_index()  # real index from the DB rows
        if self.real_scheduler:
            self.svc._bg_loop = asyncio.get_running_loop()
        self.router = asyncio.ensure_future(self.svc._route_ticks())

    async def feed(self, low, high, close=None, key=KEY):
        sym, mkt = key.split(":")
        await self.svc.price_queue.put({"symbol": sym, "market": mkt, "low": low, "high": high,
                                        "close": close if close is not None else low})
        await asyncio.wait_for(self.svc.price_queue.join(), 5)
        q = self.svc._symbol_queues.get(key)
        if q is not None:
            await asyncio.wait_for(q.join(), 5)
        for t in list(self.rebuild_tasks):
            await asyncio.wait_for(t, 5)
        self.rebuild_tasks.clear()
        if self.real_scheduler:
            for _ in range(30):  # let the loop run the coroutine submitted by the real scheduler
                await asyncio.sleep(0.01)

    async def stop(self):
        tasks = [self.router] + list(self.svc._symbol_workers.values()) + list(self.rebuild_tasks)
        for t in tasks:
            if t is not None:
                t.cancel()
        for t in tasks:
            if t is not None:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
        # A wired tick may have started the checkpoint thread, which
        # commits renew/flush steps on its own sessions: stop and join
        # it before the registry fixture teardown closes every session,
        # or its commit() races that close(). (Full svc.stop() is not
        # usable here: real_scheduler points _bg_loop at the test loop,
        # which stop() would stop.)
        self.svc._stopping = True
        wake = self.svc.__dict__.get("_evaluation_checkpoint_wake")
        if wake is not None:
            wake.set()
        await asyncio.to_thread(
            self.svc._join_evaluation_checkpoint_thread, 10.0)

    def events(self):
        self.s.expire_all()
        rows = self.s.query(RecommendationEvent).filter_by(recommendation_id=self.rec_id).order_by(RecommendationEvent.id).all()
        return [(e.event_type, (e.event_data or {}).get("reason") or (e.event_data or {}).get("mode")) for e in rows]

    def types(self):
        return [t for t, _ in self.events()]

    def rec(self):
        self.s.expire_all()
        return self.s.get(Recommendation, self.rec_id)

    def deliveries(self):
        self.s.expire_all()
        rows = self.s.query(PublicationDelivery).filter_by(recommendation_id=self.rec_id).all()
        return sorted((r.operation, r.status, (r.payload_json or {}).get("text", "")[:18]) for r in rows)


TP2 = [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 100}]


@pytest.fixture(params=[True, False], ids=["rebuild_honoured", "rebuild_not_honoured"])
def honour(request):
    return request.param


async def _env(registry, honour, side="LONG", status=RecommendationStatusEnum.ACTIVE, entry="100", sl="90", targets=TP2,
               real_scheduler=False):
    e = _Env(registry, side, status, entry, sl, targets, honour, real_scheduler)
    await e.start()
    return e


async def test_long_sl_hit_closes_once_with_a_single_delivery_and_the_trigger_is_removed(registry, honour):
    e = await _env(registry, honour)
    try:
        assert [t["id"] for t in e.svc.active_triggers[KEY]] == [e.rec_id]
        await e.feed("95", "99")  # inside the range: no trigger
        assert e.types() == [] and e.rec().status == RecommendationStatusEnum.ACTIVE
        await e.feed("88", "92", close="88.5")  # SL 90 touched, close below the stop
        assert e.types() == ["FINAL_CLOSE"]
        r = e.rec()
        assert r.status == RecommendationStatusEnum.CLOSED and D(str(r.exit_price)) == D("88.5")  # min(stop, observed)
        assert e.events()[0][1] == "SL_HIT"
        d = e.deliveries()
        # Outputs-C: one channel close reply, the analyst's durable
        # private notice, and one channel-card update, all queued
        # (PENDING), nothing sent.
        assert [(o, st) for o, st, _t in d] == [
            ("CLOSE", "PENDING"), ("FOLLOWER_NOTICE", "PENDING"), ("UPDATE", "PENDING")]
        private = e.s.query(PublicationDelivery).filter_by(
            recommendation_id=e.rec_id, operation="FOLLOWER_NOTICE").one()
        assert private.telegram_channel_id == 7911  # analyst private chat, not the channel
        assert "توصيتك" in private.payload_json["text"]
        await e.feed("85", "86")  # repeated trigger after close: nothing more
        assert e.types() == ["FINAL_CLOSE"] and e.deliveries() == d
        assert not e.svc.active_triggers.get(KEY)
    finally:
        await e.stop()


async def test_short_sl_hit_uses_max_of_stop_and_observed(registry, honour):
    e = await _env(registry, honour, side="SHORT", entry="100", sl="110", targets=[{"price": "90", "close_percent": 100}])
    try:
        await e.feed("101", "105")
        assert e.types() == []
        await e.feed("109", "111.5", close="111")
        assert e.types() == ["FINAL_CLOSE"] and e.events()[0][1] == "SL_HIT"
        assert D(str(e.rec().exit_price)) == D("111")
        assert sorted(o for o, _s, _t in e.deliveries()) == [
            "CLOSE", "FOLLOWER_NOTICE", "UPDATE"]  # + analyst private notice (outputs-C)
    finally:
        await e.stop()


async def test_pending_activation_then_tp1_partial_then_tp2_final_close_each_exactly_once(registry, honour):
    e = await _env(registry, honour, status=RecommendationStatusEnum.PENDING)
    try:
        await e.feed("102", "105")  # above entry for a LONG limit order: low>entry, no activation
        assert e.types() == [] and e.rec().status == RecommendationStatusEnum.PENDING
        await e.feed("99.5", "101")  # entry touched
        assert e.types() == ["ACTIVATED"] and e.rec().status == RecommendationStatusEnum.ACTIVE
        assert e.rebuilds_requested >= 1, "activation must ask AlertService to rebuild so TP/SL become visible"
        await e.feed("99.6", "101")  # repeated: no second activation
        assert e.types() == ["ACTIVATED"]
        # Even when the scheduled rebuild is never honoured, the worker refreshed the index inline after the activation
        # (lifecycle mutation), so the next TP tick is seen. (Before the correction this variant needed a rebuild.)
        await e.feed("105", "111")  # TP1 (110) hit, 50% closed
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        assert e.rec().status == RecommendationStatusEnum.ACTIVE and D(str(e.rec().open_size_percent)) == D("50")
        await e.feed("106", "112")  # repeated TP1 tick: no second TP1 or partial
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        await e.feed("115", "121")  # TP2 hit, final close
        assert e.types()[:3] == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        assert e.types().count("TP2_HIT") == 1 and e.types().count("FINAL_CLOSE") == 1
        assert e.rec().status == RecommendationStatusEnum.CLOSED
        n = len(e.types())
        await e.feed("125", "130")
        assert len(e.types()) == n, "a closed recommendation must not produce more events"
        ops = [o for o, _st, _t in e.deliveries()]
        assert ops.count("CLOSE") == 1
        rows = (e.s.query(PublicationDelivery).filter_by(recommendation_id=e.rec_id)
                .order_by(PublicationDelivery.id).all())
        # Event order is preserved in row order; each newer compound
        # event supersedes the still-unpublished earlier notice in its
        # scope, so only the final close (channel + analyst private)
        # and the latest card update remain pending.
        channel_pending = [r.operation for r in rows
                           if r.telegram_channel_id == CHANNEL and r.status == "PENDING"]
        assert channel_pending == ["CLOSE", "UPDATE"]
        private = [r for r in rows if r.operation == "FOLLOWER_NOTICE"]
        # Activation, TP1, TP2 and final-close notices in event order:
        # every earlier one superseded by its successor, only the final
        # close notice pending.
        assert len(private) >= 3
        assert [r.status for r in private[:-1]] == ["FAILED"] * (len(private) - 1)
        assert private[-1].status == "PENDING"
        assert all(r.last_error == "SUPERSEDED_BY_NEWER_EVENT" and
                   (r.payload_json or {}).get("superseded_by") for r in private[:-1])
        assert private[-1].telegram_channel_id == 7911
    finally:
        await e.stop()


async def test_pending_invalidated_when_stop_is_hit_before_entry(registry, honour):
    e = await _env(registry, honour, status=RecommendationStatusEnum.PENDING, entry="100", sl="90")
    try:
        await e.feed("89", "91")  # SL touched while still PENDING (entry also satisfied by low<=entry: SL wins)
        assert e.types() == ["INVALIDATED"] and e.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


async def test_ticks_for_other_symbols_and_unindexed_symbols_write_nothing(registry, honour):
    e = await _env(registry, honour)
    try:
        await e.feed("1", "2", key="ETHUSDT:Futures")
        await e.feed("80", "130", key="BTCUSDT:Spot")
        assert e.types() == [] and e.rec().status == RecommendationStatusEnum.ACTIVE and e.deliveries() == []
        assert "ETHUSDT:Futures" not in e.svc._symbol_workers
    finally:
        await e.stop()


async def test_missing_index_means_no_close_the_test_cannot_bypass_the_wiring(registry):
    """Boundary: with no index built, a hit tick does nothing. Shows the chain depends on the real index and router."""
    e = _Env(registry, "LONG", RecommendationStatusEnum.ACTIVE, "100", "90", TP2, True)
    e.router = asyncio.ensure_future(e.svc._route_ticks())  # router started, index deliberately NOT built
    try:
        await e.feed("80", "85")
        assert e.types() == [] and e.rec().status == RecommendationStatusEnum.ACTIVE
        assert e.svc.active_triggers == {}
    finally:
        await e.stop()


async def test_REAL_scheduler_path_activation_then_tp_then_close_without_any_stub(registry):
    """The normally scheduled hook: commit -> _refresh_alert_index_after_commit -> real schedule_rebuild_index ->
    run_coroutine_threadsafe onto the loop -> _rebuild_with_retry -> build_triggers_index. No stub, no manual rebuild."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        await e.feed("99.5", "101")
        assert e.types() == ["ACTIVATED"]
        await e.feed("105", "111")  # TP1 is seen because the real scheduled rebuild refreshed the index
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        await e.feed("115", "121")
        assert e.types().count("TP2_HIT") == 1 and e.types().count("FINAL_CLOSE") == 1
        assert e.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


async def test_scheduler_failure_recovery_retry_and_missed_flag(registry, monkeypatch):
    """A failed first rebuild read is retried (bounded); a miss with no running loop is remembered and honoured."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        monkeypatch.setattr(als, "_REBUILD_RETRY_DELAYS", (0, 0, 0))
        real_build = e.svc.build_triggers_index
        calls = {"n": 0}

        async def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("model: transient read failure")
            return await real_build()
        e.svc.build_triggers_index = flaky
        await e.feed("99.5", "101")  # activation -> real scheduler -> first build raises, second succeeds
        assert calls["n"] == 2
        await e.feed("105", "111")
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        # loop not running at request time: nothing scheduled, the miss is remembered, then honoured by the runner step
        e.svc._bg_loop = None
        assert e.svc.schedule_rebuild_index() is False and e.svc._rebuild_missed is True
        e.svc._bg_loop = asyncio.get_running_loop()
        await e.svc._rebuild_if_missed()
        assert e.svc._rebuild_missed is False
    finally:
        await e.stop()


async def test_breakeven_move_then_real_router_tick_closes_through_the_real_lifecycle(registry, honour):
    """BE move (real lifecycle) -> committed stop reaches the index -> tick through the real router -> real close."""
    e = await _env(registry, honour)
    try:
        async def _be_price(asset, market):
            return D("110")  # live price strictly above the new stop (BE guard)
        e.life._fetch_breakeven_price = _be_price
        await e.life.move_sl_to_breakeven_async(e.rec_id, e.s)
        new_stop = D(str(e.rec().stop_loss))
        assert new_stop > D("100")
        await e.feed("99.9", "100.2", close="99.9")  # below the new BE stop, above the old stop 90
        assert e.types()[-1] == "FINAL_CLOSE" and e.events()[-1][1] == "SL_HIT"
        assert D(str(e.rec().exit_price)) == D("99.9")  # min(stop, observed)
        assert e.rec().status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


async def _burst(e, ticks, key=KEY):
    sym, mkt = key.split(":")
    for lo, hi, cl in ticks:
        await e.svc.price_queue.put({"symbol": sym, "market": mkt, "low": lo, "high": hi, "close": cl})
    await asyncio.wait_for(e.svc.price_queue.join(), 5)
    q = e.svc._symbol_queues.get(key)
    if q is not None:
        await asyncio.wait_for(q.join(), 5)
    for _ in range(40):
        await asyncio.sleep(0.01)


async def test_tp_tick_queued_behind_activation_tick_is_not_lost_real_scheduler(registry):
    """Reviewer's real-scheduler probe, kept: both ticks are already queued when the activation commits, so the scheduled
    rebuild has not run yet. The TP touch must still be seen (inline refresh before the next tick)."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        await _burst(e, [("99.5", "101", "100.5"), ("105", "111", "110.5")])
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()


async def test_transient_tp_touch_then_retreat_queued_behind_activation_is_recorded(registry):
    """Touch of TP1 then retreat below it: with the old snapshot the touch was lost for good (the later tick no longer
    reaches 110). Reaching a target level once is a hit; it must be recorded exactly once."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        await _burst(e, [("99.5", "101", "100.5"), ("105", "110.2", "106"), ("104", "107", "105")])
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        assert D(str(e.rec().open_size_percent)) == D("50")
    finally:
        await e.stop()


async def test_same_candle_touching_entry_and_tp_activates_only_current_semantics(registry):
    """DOCUMENTED SEMANTICS (not changed): one candle that spans entry and TP1 activates the trade; the TP level is judged
    on the next tick, so a candle that touches TP and retreats is not credited with TP1 (intrabar order is unknown)."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        await _burst(e, [("99.5", "111", "110.5")])
        assert e.types() == ["ACTIVATED"]
        await _burst(e, [("104", "107", "105")])
        assert e.types() == ["ACTIVATED"]
    finally:
        await e.stop()


async def test_activation_in_the_same_tick_as_another_trades_close_still_refreshes_the_index(registry):
    """Mutation and a CloseAction in one tick (the dispatch branch): rec A activates while rec B on the same symbol is
    stopped out; A's queued TP1 tick must still be seen."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        b = Recommendation(analyst_id=e.rec().analyst_id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("99.8"),
                           targets=[{"price": "150", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE,
                           market="Futures")
        e.s.add(b)
        e.s.commit()
        e.s.add(PublishedMessage(recommendation_id=b.id, telegram_channel_id=CHANNEL, telegram_message_id=21))
        e.s.commit()
        assert await e.svc.build_triggers_index()
        await _burst(e, [("99.5", "101", "99.5"), ("105", "111", "110.5")])
        assert e.types() == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
        e.s.expire_all()
        assert e.s.get(Recommendation, b.id).status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


@pytest.mark.parametrize("fail_first", [False, True], ids=["both_commit", "first_commit_fails"])
async def test_distinct_same_tick_closes_commit_independently(registry, fail_first):
    e = await _env(registry, False)
    try:
        b = Recommendation(analyst_id=e.rec().analyst_id, asset="BTCUSDT", side="LONG", entry=D("100"),
                           stop_loss=D("93"), targets=TP2, status=RecommendationStatusEnum.ACTIVE, market="Futures")
        e.s.add(b)
        e.s.commit()
        b_id = b.id
        e.s.add(PublishedMessage(recommendation_id=b_id, telegram_channel_id=CHANNEL, telegram_message_id=21))
        e.s.commit()
        assert await e.svc.build_triggers_index()
        e.svc.active_triggers[KEY].sort(key=lambda t: t["id"] != e.rec_id)
        assert [t["id"] for t in e.svc.active_triggers[KEY]] == [e.rec_id, b_id]
        before_commit_failures = []
        lock_rec = e.repo.get_for_update
        notify_reply = e.life.notify_reply

        def lock_with_transaction(session, rec_id):
            # The shared SQLite fixture runs in pysqlite autocommit mode. Open a real
            # transaction before the writer can flush rows so commit failure rolls them back.
            if session.bind.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            return lock_rec(session, rec_id)

        e.repo.get_for_update = lock_with_transaction

        async def fail_a_once(rec_id, text, session, **kwargs):
            if fail_first and rec_id == e.rec_id and not before_commit_failures:
                def fail_commit(_session):
                    # Outputs-C stages notices in savepoints, whose release
                    # also fires before_commit; the modelled failure is the
                    # OUTER commit that commits recommendation + event.
                    if _session.get_nested_transaction() is not None:
                        return
                    if before_commit_failures:
                        return
                    before_commit_failures.append(rec_id)
                    raise RuntimeError("synthetic close transaction failure before commit")
                event.listen(session, "before_commit", fail_commit)
            return await notify_reply(rec_id, text, session, **kwargs)

        e.life.notify_reply = fail_a_once

        def read_effect(rec_id):
            e.s.expire_all()
            rec = e.s.get(Recommendation, rec_id)
            events = e.s.query(RecommendationEvent).filter_by(recommendation_id=rec_id).all()
            deliveries = e.s.query(PublicationDelivery).filter_by(recommendation_id=rec_id).all()
            return (rec.status, rec.exit_price,
                    [(row.event_type, row.event_data["reason"], D(str(row.event_data["price"]))) for row in events],
                    sorted((row.operation, row.status) for row in deliveries))

        def closed(price):
            return (RecommendationStatusEnum.CLOSED, D(price), [("FINAL_CLOSE", "SL_HIT", D(price))],
                    [("CLOSE", "PENDING"), ("FOLLOWER_NOTICE", "PENDING"),
                     ("UPDATE", "PENDING")])  # + analyst private notice (outputs-C)

        # Low=89 hits both stops. Existing pricing yields 90 for A (stop 90) and 91.5 for B (stop 93).
        await e.feed("89", "94", close="91.5")
        assert before_commit_failures == ([e.rec_id] if fail_first else [])
        assert read_effect(b_id) == closed("91.5")
        assert read_effect(e.rec_id) == ((RecommendationStatusEnum.ACTIVE, None, [], [])
                                          if fail_first else closed("90.0"))

        # Rebuild from committed rows, then redeliver the same update. B must not appear or close again.
        assert await e.svc.build_triggers_index()
        assert [t["id"] for t in e.svc.active_triggers.get(KEY, [])] == ([e.rec_id] if fail_first else [])
        await e.feed("89", "94", close="91.5")
        assert read_effect(e.rec_id) == closed("90.0")
        assert read_effect(b_id) == closed("91.5")
    finally:
        await e.stop()


async def test_failing_lifecycle_handler_does_not_trigger_a_rebuild_per_tick(registry):
    """A lifecycle call that raises changed nothing: it must not mark the symbol, so a persistent failure cannot turn into
    one full index rebuild per tick (reviewer probe P1)."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        async def boom(item_id):
            raise RuntimeError("model: persistent failure")
        e.life.process_activation_event = boom
        builds = {"n": 0}
        orig = e.svc._apply_new_index

        def counted(*a, **k):
            builds["n"] += 1
            return orig(*a, **k)
        e.svc._apply_new_index = counted
        await _burst(e, [("99.5", "101", "100")] * 6)
        assert e.types() == [] and builds["n"] == 0
    finally:
        await e.stop()


async def test_inline_refresh_keeps_running_engine_state_of_other_items(registry):
    """The inline refresh must not reset the strategy engine's running state (highest/lowest, profit zone, trailing stop)
    of items that stay indexed, for this or any other symbol; a full scheduled rebuild still does (pre-existing)."""
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING, real_scheduler=False)
    try:
        eng = e.svc.strategy_engine
        eng.initialize_state_for_recommendation({"id": 987654, "entry": "50", "created_at": 1})
        eng._state[987654].highest = D("777")
        eng._state[987654].in_profit_zone = True
        # keep the other id indexed so only the preservation (not the 'left the index' cleanup) is under test
        other = Recommendation(analyst_id=e.rec().analyst_id, asset="ETHUSDT", side="LONG", entry=D("50"), stop_loss=D("40"),
                               targets=[{"price": "60", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE,
                               market="Futures")
        e.s.add(other)
        e.s.commit()
        eng.initialize_state_for_recommendation({"id": other.id, "entry": "50", "created_at": 1})
        eng._state[other.id].highest = D("777")
        eng._state[other.id].in_profit_zone = True
        await e.feed("99.5", "101")
        assert e.types() == ["ACTIVATED"]
        assert eng._state[other.id].highest == D("777") and eng._state[other.id].in_profit_zone is True
        assert e.rec_id in eng._state  # the newly active item has an engine state
        # contrast, pre-existing behavior of the full rebuild: it resets the running state
        assert await e.svc.build_triggers_index()
        assert eng._state[other.id].highest != D("777")
    finally:
        await e.stop()


async def test_user_trade_activation_then_queued_tp_tick_is_not_lost(registry):
    """User-trade path (activation commits with rebuild_alerts=True; TP hit and close with False): the queued TP tick behind
    the activation tick is still evaluated against the refreshed index."""
    e = await _env(registry, True, status=RecommendationStatusEnum.CLOSED, real_scheduler=True)
    try:
        user = UserRepository(e.s).find_or_create(telegram_id=7912, first_name="U")
        t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                      targets=[{"price": "110", "close_percent": 100}], status=UserTradeStatus.PENDING_ACTIVATION)
        e.s.add(t)
        e.s.commit()
        assert await e.svc.build_triggers_index()
        assert any(x.get("item_type") == "user_trade" for x in e.svc.active_triggers.get(KEY, []))
        await _burst(e, [("99.5", "101", "100.5"), ("105", "111", "110.5")])
        e.s.expire_all()
        evs = [x.event_type for x in e.s.query(UserTradeEvent).filter_by(user_trade_id=t.id).order_by(UserTradeEvent.id)]
        assert evs[0] == "ACTIVATED" and any(x.startswith("TP1") for x in evs), evs
    finally:
        await e.stop()


# ---- pin every changed mark site: the scheduled rebuild is NOT honoured (stub), so the index can only change through
# ---- the worker's inline refresh. Each test mutates through one lifecycle handler and checks the index right after.

def _trig(e, item_type, item_id, key=KEY):
    for t in e.svc.active_triggers.get(key, []):
        if t.get("item_type") == item_type and t.get("id") == item_id:
            return t
    return None


def _ut(e, status, targets=None, entry="100", sl="90", tg=7912):
    user = UserRepository(e.s).find_or_create(telegram_id=tg, first_name="U")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D(entry), stop_loss=D(sl),
                  targets=targets or [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 100}],
                  status=status)
    e.s.add(t)
    e.s.commit()
    return t


def _ut_events(e, t):
    e.s.expire_all()
    return [x.event_type for x in e.s.query(UserTradeEvent).filter_by(user_trade_id=t.id).order_by(UserTradeEvent.id)]


async def test_mark_site_rec_invalidation_refreshes_index_and_clears_state(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING)
    try:
        assert _trig(e, "recommendation", e.rec_id) is not None and e.rec_id in e.svc.strategy_engine._state
        await e.feed("85", "89")  # stop level touched before entry: invalidated
        assert e.types() == ["INVALIDATED"]
        assert _trig(e, "recommendation", e.rec_id) is None, "inline refresh must drop the invalidated item"
        assert e.rec_id not in e.svc.strategy_engine._state, "state of an item that left the index is cleared"
    finally:
        await e.stop()


async def test_mark_site_rec_tp_hit_refreshes_index(registry):
    e = await _env(registry, False)
    try:
        before = _trig(e, "recommendation", e.rec_id)
        assert "TP1_HIT" not in (before.get("processed_events") or set())
        await e.feed("105", "111")
        assert e.types() == ["TP1_HIT", "PARTIAL"]
        assert "TP1_HIT" in (_trig(e, "recommendation", e.rec_id).get("processed_events") or set())
    finally:
        await e.stop()


async def test_mark_site_user_trade_invalidation_refreshes_index(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.CLOSED)
    try:
        t = _ut(e, UserTradeStatus.PENDING_ACTIVATION)
        assert await e.svc.build_triggers_index()
        assert _trig(e, "user_trade", t.id) is not None
        await e.feed("85", "89")
        assert _ut_events(e, t) == ["INVALIDATED"]
        assert _trig(e, "user_trade", t.id) is None
    finally:
        await e.stop()


async def test_mark_site_user_trade_sl_hit_refreshes_index(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.CLOSED)
    try:
        t = _ut(e, UserTradeStatus.ACTIVATED)
        assert await e.svc.build_triggers_index()
        assert _trig(e, "user_trade", t.id) is not None
        await e.feed("85", "89")
        assert any(x in ("SL_HIT", "FINAL_CLOSE") for x in _ut_events(e, t)), _ut_events(e, t)
        assert _trig(e, "user_trade", t.id) is None
    finally:
        await e.stop()


async def test_mark_site_user_trade_tp_hit_refreshes_index(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.CLOSED)
    try:
        t = _ut(e, UserTradeStatus.ACTIVATED)
        assert await e.svc.build_triggers_index()
        assert "TP1_HIT" not in (_trig(e, "user_trade", t.id).get("processed_events") or set())
        await e.feed("105", "111")
        assert any(x.startswith("TP1") for x in _ut_events(e, t)), _ut_events(e, t)
        assert "TP1_HIT" in (_trig(e, "user_trade", t.id).get("processed_events") or set())
    finally:
        await e.stop()


async def test_refresh_runs_once_per_mutation_and_the_flag_is_discarded(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING)
    try:
        builds = {"n": 0}
        orig = e.svc._apply_new_index

        def counted(*a, **k):
            builds["n"] += 1
            return orig(*a, **k)
        e.svc._apply_new_index = counted
        await e.feed("99.5", "101")  # activation: one inline refresh
        assert builds["n"] == 1 and e.svc._mutated_keys == set()
        await e.feed("102", "104")   # no lifecycle change: no refresh
        await e.feed("102", "104")
        assert builds["n"] == 1
    finally:
        await e.stop()


async def test_preserving_builder_initialises_new_ids_keeps_running_state_and_clears_gone_ids(registry):
    e = await _env(registry, False)
    try:
        eng = e.svc.strategy_engine
        eng._state[e.rec_id].highest = D("555")
        new = Recommendation(analyst_id=e.rec().analyst_id, asset="ETHUSDT", side="LONG", entry=D("50"), stop_loss=D("40"),
                             targets=[{"price": "60", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE,
                             market="Futures")
        e.s.add(new)
        e.s.commit()
        assert new.id not in eng._state
        assert await e.svc.build_triggers_index_preserving_state()
        assert new.id in eng._state, "a new indexed id gets an engine state"
        assert eng._state[e.rec_id].highest == D("555"), "a still-indexed id keeps its running state"
        # the other id leaves the index (closed in the DB): its state is cleared, the first id's state stays
        row = e.s.get(Recommendation, new.id)
        row.status = RecommendationStatusEnum.CLOSED
        e.s.commit()
        assert await e.svc.build_triggers_index_preserving_state()
        assert new.id not in eng._state and eng._state[e.rec_id].highest == D("555")
    finally:
        await e.stop()


async def test_multi_symbol_refresh_leaves_other_symbol_state_and_ticks_intact(registry):
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING)
    try:
        eng = e.svc.strategy_engine
        other = Recommendation(analyst_id=e.rec().analyst_id, asset="ETHUSDT", side="LONG", entry=D("50"), stop_loss=D("40"),
                               targets=[{"price": "60", "close_percent": 100}], status=RecommendationStatusEnum.ACTIVE,
                               market="Futures")
        e.s.add(other)
        e.s.commit()
        e.s.add(PublishedMessage(recommendation_id=other.id, telegram_channel_id=CHANNEL, telegram_message_id=22))
        e.s.commit()
        assert await e.svc.build_triggers_index()
        eng._state[other.id].highest = D("66")
        await e.feed("99.5", "101")  # BTC activation -> inline refresh
        assert e.types() == ["ACTIVATED"] and eng._state[other.id].highest == D("66")
        await e.feed("38", "39", key="ETHUSDT:Futures")  # the other symbol still evaluates and closes
        e.s.expire_all()
        assert e.s.get(Recommendation, other.id).status == RecommendationStatusEnum.CLOSED
    finally:
        await e.stop()


async def _count_applies(e):
    builds = {"n": 0}
    orig = e.svc._apply_new_index

    def counted(*a, **k):
        builds["n"] += 1
        return orig(*a, **k)
    e.svc._apply_new_index = counted
    return builds


async def test_precommit_failure_costs_zero_builds_even_across_many_ticks(registry, monkeypatch):
    """The failure happens BEFORE the commit (notification before commit raises): nothing committed, no signal, no inline
    refresh, no amplification."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        async def boom(*a, **k):
            raise RuntimeError("model: pre-commit failure")
        monkeypatch.setattr(e.life, "notify_reply", boom)
        builds = await _count_applies(e)
        await _burst(e, [("99.5", "101", "100.5")] * 5)
        assert e.types() == [] and e.rec().status == RecommendationStatusEnum.PENDING and builds["n"] == 0
    finally:
        await e.stop()


async def test_postcommit_raise_still_refreshes_once_and_the_queued_tp_tick_is_seen(registry, monkeypatch):
    """Commit happened, then the card update raises (handler raises, no post-return mark). The commit signal made the
    worker refresh once before the next queued tick, so the queued TP tick is judged on the new snapshot."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        async def boom(*a, **k):
            raise RuntimeError("model: card update failed after commit")
        monkeypatch.setattr(e.life, "notify_card_update", boom)
        await _burst(e, [("99.5", "101", "100.5"), ("105", "111", "110.5")])
        assert e.types()[:3] == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()


async def test_postcommit_raise_transient_tp_touch_then_retreat_is_recorded(registry, monkeypatch):
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        async def boom(*a, **k):
            raise RuntimeError("model: card update failed after commit")
        monkeypatch.setattr(e.life, "notify_card_update", boom)
        await _burst(e, [("99.5", "101", "100.5"), ("105", "110.2", "106"), ("104", "107", "105")])
        assert "TP1_HIT" in e.types() and e.types().count("TP1_HIT") == 1
    finally:
        await e.stop()


async def test_commit_signal_outside_a_worker_tick_leaves_no_stale_flag(registry):
    """A commit noted from a foreign context (bot thread, another task) is ignored: it cannot cause a later refresh."""
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING)
    try:
        builds = await _count_applies(e)
        e.svc.note_committed_mutation("BTCUSDT", "Futures")
        await e.feed("102", "104")  # no lifecycle change
        assert builds["n"] == 0 and e.svc._mutated_keys == set()
    finally:
        await e.stop()


async def test_each_tick_gets_a_fresh_commit_bag(registry, monkeypatch):
    """A key noted in one tick must not be visible in the next: the worker installs a NEW set object per tick."""
    seen = []

    class _Spy:
        def __init__(self, inner):
            self._inner = inner

        def set(self, value):
            seen.append(value)
            return self._inner.set(value)

        def get(self):
            return self._inner.get()
    monkeypatch.setattr(als, "_TICK_COMMITS", _Spy(als._TICK_COMMITS))
    e = await _env(registry, False, status=RecommendationStatusEnum.PENDING)
    try:
        await e.feed("99.5", "101")  # activation: the commit is noted in tick 1's bag
        await e.feed("102", "104")
        await e.feed("102", "104")
        assert len(seen) >= 3 and len({id(b) for b in seen}) == len(seen)
        assert seen[1] == set() and seen[2] == set(), "later ticks start with an empty bag"
    finally:
        await e.stop()


async def test_null_market_commit_signal_key_matches_the_index_key(registry, monkeypatch):
    """A recommendation with a NULL market is indexed under asset:Futures (was asset:None until the NULL-market fix). The commit signal must use the same
    key, otherwise a post-commit raise on such an item would be signalled under the wrong symbol."""
    e = await _env(registry, True, status=RecommendationStatusEnum.PENDING, real_scheduler=True)
    try:
        r = e.rec()
        r.market = None
        e.s.commit()
        assert await e.svc.build_triggers_index()
        key = "BTCUSDT:Futures"
        assert list(e.svc.active_triggers) == [key]

        async def boom(*a, **k):
            raise RuntimeError("model: card update failed after commit")
        monkeypatch.setattr(e.life, "notify_card_update", boom)
        await _burst(e, [("99.5", "101", "100.5"), ("105", "111", "110.5")], key=key)
        assert e.types()[:3] == ["ACTIVATED", "TP1_HIT", "PARTIAL"]
    finally:
        await e.stop()


@pytest.mark.parametrize('market', ['Spot', 'Futures'])
@pytest.mark.parametrize('effect', ['target', 'stop', 'limit', 'stop_market'])
async def test_published_scalar_market_and_direction_queue_channel_events(registry, market, effect):
    pending = effect in ('limit', 'stop_market')
    env = _Env(registry, 'LONG', RecommendationStatusEnum.PENDING if pending else RecommendationStatusEnum.ACTIVE,
               '100', '90', TP2, True, market=market, created_active=not pending,
               order_type=OrderType.STOP_MARKET if effect == 'stop_market' else None)
    await env.start()
    key = f'BTCUSDT:{market}'
    wrong_key = f'BTCUSDT:{"Spot" if market == "Futures" else "Futures"}'
    initial = [] if pending else ['CREATED_ACTIVE']
    assert env.svc.scalar_spot_trigger_count() == (1 if market == 'Spot' else 0)
    try:
        low, high = {'target': ('110', '111'), 'stop': ('88', '89'), 'limit': ('99', '100'),
                     'stop_market': ('102', '103')}[effect]
        await env.feed(low, high, key=wrong_key)
        assert env.types() == initial and env.deliveries() == []
        if pending:
            untouched = ('102', '109') if effect == 'limit' else ('95', '99')
            await env.feed(*untouched, key=key)
            assert env.types() == [] and env.deliveries() == []
        await env.feed(low, high, key=key)
        assert env.types() == initial + {'target': ['TP1_HIT', 'PARTIAL'], 'stop': ['FINAL_CLOSE'], 'limit': ['ACTIVATED'], 'stop_market': ['ACTIVATED']}[effect]
        rows = env.s.query(PublicationDelivery).filter_by(recommendation_id=env.rec_id).all()
        channel_rows = [r for r in rows if r.telegram_channel_id == CHANNEL]
        private_rows = sorted((r for r in rows if r.operation == 'FOLLOWER_NOTICE'),
                              key=lambda r: r.id)
        assert ('CLOSE' if effect == 'stop' else 'REPLY') in {r.operation for r in channel_rows}
        # The compound target event's earlier channel notice is
        # superseded by its successor; the surviving channel rows stay
        # pending in event order.
        assert channel_rows
        assert all(r.status == 'PENDING' or
                   (r.status == 'FAILED' and r.last_error == 'SUPERSEDED_BY_NEWER_EVENT')
                   for r in channel_rows)
        assert ('CLOSE' if effect == 'stop' else 'REPLY') in {
            r.operation for r in channel_rows if r.status == 'PENDING'}
        # Outputs-C: the analyst also hears the event privately, durable
        # in the same box, addressed to their own chat only; a compound
        # event supersedes its earlier unpublished private notice.
        assert private_rows and private_rows[-1].status == 'PENDING'
        assert all(r.status == 'FAILED' and
                   r.last_error == 'SUPERSEDED_BY_NEWER_EVENT'
                   for r in private_rows[:-1])
        assert all(r.telegram_channel_id == 7911 for r in private_rows)
        assert 'توصيتك' in private_rows[-1].payload_json['text']
    finally:
        await env.stop()
