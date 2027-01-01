#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/sched/price_streamer.py ---
# File: src/capitalguard/infrastructure/sched/price_streamer.py
# Version: v8.0.0-PUBSUB
#
# ✅ THE UPGRADE (P1 — Redis Pub/Sub بدل Polling):
#
#   المشكلة في v7.x:
#     _watch_db_loop() كان يستعلم DB كل 5 ثوانٍ:
#       "هل توجد رموز جديدة؟" — حتى لو لا شيء تغيّر
#     هذا polling مكلف ومزعج.
#
#   الحل — طبقتان بدلاً من polling:
#
#   الطبقة 1: Initial Load (مرة واحدة عند startup)
#     يجلب كل الرموز النشطة من DB مرة واحدة فقط
#     يُشترك بها في Binance WS
#
#   الطبقة 2: Redis Pub/Sub (event-driven)
#     يستمع لـ channel "cg:symbol_update"
#     عند نشر توصية جديدة: creation_service يُرسل رسالة
#     PriceStreamer يستيقظ فوراً ويُشترك بالرمز الجديد
#     لا polling — لا DB queries دورية
#
#   الطبقة 3: Safety Sweep (كل 5 دقائق — من الذاكرة لا DB)
#     يُزامن WS subscriptions مع active_triggers في RAM
#     لا يستعلم DB — يقرأ فقط ما هو موجود في الذاكرة
#     يُزيل رموزاً انتهت توصياتها
#
#   النتيجة:
#     قبل: SQL query كل 5 ثوانٍ = 17,280 query/يوم
#     بعد: SQL query واحدة عند startup + 0 queries دورية
#
# ✅ محفوظ من v7.1.0:
#   - BUG-W2: self._loop + call_soon_threadsafe في stop()
#   - _handle_price() بدون تغيير
#   - interface مع AlertService بدون تغيير
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-17

import asyncio
from functools import partial
import time
import json
import logging
import os
from typing import Set, Dict, Optional

from capitalguard.infrastructure.market.card_quotes import StreamCardQuotes
from capitalguard.infrastructure.market.ws_client import BinanceWSClient, BinanceSpotWSClient
from capitalguard.infrastructure.market.market_venue import spot_feed_enabled, venue_for_market, venue_of_key, FUTURES, SPOT
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.db.models import (
    RecommendationStatusEnum,
    UserTradeStatusEnum,
    Recommendation,
    UserTrade,
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)

# Channel اسم قناة Redis للأحداث
SYMBOL_UPDATE_CHANNEL = "cg:symbol_update"

# فترة الـ Safety Sweep (دقائق) — من الذاكرة لا DB
SAFETY_SWEEP_INTERVAL = 300  # 5 دقائق

# A held plan's evidence recovery must not wait for the 5-minute sweep
# or an unrelated subscription event: while a hold stands, re-sync on
# this short cadence, bounded per unchanged hold signature so a
# permanently refused resync falls back to the sweep instead of
# spinning. Accepted resyncs are separately bounded by the registry.
HELD_PLAN_RETRY_SECONDS = 20.0
HELD_PLAN_RETRY_MAX = 15


class PriceStreamer:
    """
    يُدير اتصال WebSocket الدائم بـ Binance ويوزع تيكات الأسعار.

    اكتشاف الرموز الجديدة:
      1. Initial Load: DB query واحدة عند startup
      2. Redis Pub/Sub: يستيقظ فوراً عند توصية جديدة
      3. Safety Sweep: كل 5 دقائق من الذاكرة (بدون DB)
    """

    def __init__(self, price_queue: asyncio.Queue, repo: RecommendationRepository, *, plan_evidence=None):
        self.price_queue = price_queue
        self.repo = repo
        self.client = BinanceWSClient()
        self.card_quotes = StreamCardQuotes()
        self.plan_evidence = plan_evidence
        # Spot venue: only exists when ALERT_SPOT_FEED_ENABLED is on. Off = exactly the Futures-only behaviour.
        self.spot_enabled: bool = spot_feed_enabled()
        self.spot_client: Optional[BinanceSpotWSClient] = BinanceSpotWSClient() if self.spot_enabled else None
        self._subscribed_spot: Set[str] = set()

        # مجموعة الرموز المُشترَك بها حالياً
        self._subscribed_symbols: Set[str] = set()

        # مرجع لـ active_triggers في AlertService (يُعيَّن من الخارج)
        # يُستخدم في Safety Sweep لمعرفة الرموز النشطة بدون DB
        self.active_triggers_ref: Optional[Dict] = None

        # Per-key replay horizon: the SET OF TRIGGER IDS that existed at gap
        # start (populated by AlertService when a resync_start control arrives).
        # Replay ticks evaluate the CURRENT index entries for these ids only —
        # never stale copies — and a trigger created during a gap is outside
        # the horizon (activation horizon). Captured at routing and closed at the ordered resync_done.
        self.replay_snapshot: Dict[str, frozenset] = {}

        # Architecture phase 1 shadow event log: beside the live path,
        # never blocking it; kill switch in settings.
        self.event_log_shadow = None
        try:
            from capitalguard.config import settings as _settings
            from capitalguard.application.services.event_log_shadow import (
                EventLogShadowWriter)
            from capitalguard.infrastructure.db.uow import _session_factory

            def _shadow_enabled() -> bool:
                raw = os.environ.get("EVENT_LOG_SHADOW_ENABLED")
                if raw is None:
                    return bool(_settings.EVENT_LOG_SHADOW_ENABLED)
                return raw.strip().lower() in ("1", "true", "yes", "on")

            self.event_log_shadow = EventLogShadowWriter(
                _session_factory,
                enabled_provider=_shadow_enabled,
                max_queue=_settings.EVENT_LOG_SHADOW_MAX_QUEUE,
                batch_size=_settings.EVENT_LOG_SHADOW_BATCH_SIZE,
                flush_seconds=_settings.EVENT_LOG_SHADOW_FLUSH_SECONDS,
                max_queue_bytes=_settings.EVENT_LOG_SHADOW_MAX_QUEUE_BYTES,
                max_total_bytes=_settings.EVENT_LOG_SHADOW_MAX_TOTAL_BYTES)
        except Exception as _exc:
            log.warning("event_log_shadow unavailable: %s",
                        type(_exc).__name__)
        # Architecture phase 3: path partitioning platform x market x
        # symbol at this delivery point.  Offering never blocks the
        # venue callback; one path's backlog/crash degrades that
        # path alone.  Disabled only by explicit setting, which
        # restores the legacy awaited put.
        self.path_partitions = None
        try:
            from capitalguard.config import settings as _settings3
            if _settings3.PATH_PARTITIONS_ENABLED:
                from capitalguard.infrastructure.sched.path_partitions import (
                    PathPartitionSupervisor)
                self.path_partitions = PathPartitionSupervisor(
                    price_queue,
                    governing_platform=(
                        _settings3.PATH_PARTITIONS_GOVERNING_PLATFORM),
                    max_queue_per_path=(
                        _settings3.PATH_PARTITIONS_MAX_QUEUE_PER_PATH),
                    max_bytes_per_path=(
                        _settings3.PATH_PARTITIONS_MAX_BYTES_PER_PATH),
                    max_total_bytes=(
                        _settings3.PATH_PARTITIONS_MAX_TOTAL_BYTES),
                    crash_cap=_settings3.PATH_PARTITIONS_CRASH_CAP,
                    quarantine_seconds=(
                        _settings3.PATH_PARTITIONS_QUARANTINE_SECONDS),
                    resync_requester=self._partition_resync)
        except Exception as _exc:
            log.warning("path_partitions unavailable: %s",
                        type(_exc).__name__)
        self._pubsub_task: Optional[asyncio.Task] = None
        self._sweep_task:  Optional[asyncio.Task] = None
        self._held_plan_retry_task: Optional[asyncio.Task] = None
        self._held_plan_retry_signature = None
        self._held_plan_retry_count = 0
        self._running = False

        # ✅ FIX BUG-W2: نحفظ مرجع الـ loop لاستخدامه في stop()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def client_for_market(self, market: Optional[str]):
        """The stream client of a venue (Futures client unless the market is Spot and the Spot feed is on)."""
        if self.spot_client is not None and venue_for_market(market) == SPOT:
            return self.spot_client
        return self.client

    def feed_diagnostics(self) -> dict:
        """Read-only per-venue feed snapshot for the owner face.

        Each venue client names its own connection/subscription/backfill
        state; a client without the snapshot reads as unavailable
        (None) rather than being invented here.
        """
        clients = []
        for client in (getattr(self, "client", None),
                       getattr(self, "spot_client", None)):
            if client is None:
                continue
            snapshot = getattr(client, "diagnostics", None)
            clients.append(snapshot() if callable(snapshot) else None)
        return {
            "clients": clients,
            "subscribed_futures": sorted(
                getattr(self, "_subscribed_symbols", None) or []),
            "subscribed_spot": sorted(
                getattr(self, "_subscribed_spot", None) or []),
            "spot_enabled": bool(getattr(self, "spot_enabled", False)),
            "event_log_shadow": (
                self.event_log_shadow.report()
                if getattr(self, "event_log_shadow", None) is not None
                else None),
            "path_partitions": (
                self.path_partitions.report()
                if getattr(self, "path_partitions", None) is not None
                else None),
        }

    def _partition_resync(self, key, agg_id) -> bool:
        """Recovery request for a saturated/crashed partition path,
        through that market's own venue client.

        ``request_resync`` is the locally-dropped-tick entry point: it
        lowers the watermark to just before ``agg_id`` and covers it,
        including when ``agg_id`` equals the watermark (the dropped
        tick is the newest the transport emitted -- the common
        saturation case).  ``force_resync_from`` instead takes a
        retained tail and refuses ``agg_id >= last``, so it could
        never recover that tick."""
        if agg_id is None:
            return False
        client = self.client_for_market(key.market)
        request = getattr(client, "request_resync", None)
        if request is None:
            return False
        return request(key.symbol, agg_id) in (
            "launched", "scheduled", "running", True)

    async def _deliver(self, payload: dict, *,
                       source_market: Optional[str] = None) -> None:
        """Deliver one payload to the router queue through its path
        partition (non-blocking offer); legacy awaited put only when
        partitioning is explicitly disabled/unavailable."""
        partitions = getattr(self, "path_partitions", None)
        if partitions is None:
            await self.price_queue.put(payload)
            return
        partitions.offer(payload, source_market=source_market)

    def set_active_triggers_ref(self, triggers_dict: Dict) -> None:
        """
        يُمرِّر مرجع active_triggers من AlertService.
        يُستخدم في Safety Sweep لمعرفة الرموز النشطة بدون DB.
        يُستدعى من AlertService._bg_runner() بعد إنشاء PriceStreamer.
        """
        self.active_triggers_ref = triggers_dict

    def set_evaluated_frontier_provider(self, provider) -> None:
        """Wire the consumer's evaluated frontier into every venue
        client so recovery fetching backpressures against it."""
        for client in (getattr(self, "client", None),
                       getattr(self, "spot_client", None)):
            setter = getattr(client, "set_evaluated_frontier_provider",
                             None)
            if callable(setter):
                setter(provider)

    def set_gap_sink(self, sink) -> None:
        """Wire the selective-recovery gap recorder into every venue
        client (owner-only; evaluation only).  Unset by default:
        feed behaviour is unchanged until a caller wires it, and
        wiring it alone lifts no freeze -- evaluation additionally
        requires SELECTIVE_RECOVERY_EVALUATION_ENABLED."""
        for client in (getattr(self, "client", None),
                       getattr(self, "spot_client", None)):
            setter = getattr(client, "set_gap_sink", None)
            if callable(setter):
                setter(sink)

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """يبدأ WebSocket + Initial Load + Pub/Sub listener + Safety Sweep."""
        if self._running:
            return
        self._running = True

        # ✅ FIX BUG-W2
        if loop:
            self._loop = loop
        else:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = asyncio.get_event_loop()

        if loop:
            loop.create_task(self.client.start(partial(self._handle_price, source_market=FUTURES)))
            if self.spot_client is not None:
                loop.create_task(self.spot_client.start(partial(self._handle_price, source_market=SPOT)))
            loop.create_task(self._startup_sequence())
        else:
            asyncio.create_task(self.client.start(partial(self._handle_price, source_market=FUTURES)))
            if self.spot_client is not None:
                asyncio.create_task(self.spot_client.start(partial(self._handle_price, source_market=SPOT)))
            asyncio.create_task(self._startup_sequence())

        if getattr(self, "event_log_shadow", None) is not None:
            self.event_log_shadow.start(self._loop)
        if getattr(self, "path_partitions", None) is not None:
            self.path_partitions.attach(self._loop)
        from capitalguard.infrastructure.sched import symbol_events
        symbol_events.register(self._loop, self._handle_symbol_event)
        log.info("PriceStreamer v8 (Pub/Sub mode) started.")

    def stop(self) -> None:
        """✅ FIX BUG-W2: إيقاف آمن من أي thread."""
        self._running = False
        from capitalguard.infrastructure.sched import symbol_events
        symbol_events.unregister(self._handle_symbol_event)

        for task in (self._pubsub_task, self._sweep_task,
                     getattr(self, '_held_plan_retry_task', None)):
            if task:
                try:
                    task.cancel()
                except Exception as _exc:
                    _log_swallowed(log, "price_streamer:135", _exc, level=logging.DEBUG)

        if getattr(self, "path_partitions", None) is not None:
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(
                    self.path_partitions.stop)
            else:
                self.path_partitions.stop()
        if getattr(self, "event_log_shadow", None) is not None \
                and self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(
                    self.event_log_shadow.stop(), loop=self._loop))
        if self._loop and self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(
                        self.client.stop(), loop=self._loop,
                    )
                )
                if self.spot_client is not None:
                    self._loop.call_soon_threadsafe(
                        lambda: asyncio.ensure_future(
                            self.spot_client.stop(), loop=self._loop,
                        )
                    )
            except Exception as e:
                log.warning("PriceStreamer.stop (%s)", type(e).__name__)
        else:
            log.warning("PriceStreamer.stop: bg loop not running.")

        log.info("PriceStreamer stopped.")

    # ─────────────────────────────────────────────────────────────
    # Startup sequence
    # ─────────────────────────────────────────────────────────────

    async def _startup_sequence(self) -> None:
        """
        1. انتظر قليلاً حتى يكتمل اتصال WS
        2. جلب الرموز من DB (مرة واحدة)
        3. ابدأ الاستماع لـ Pub/Sub
        4. ابدأ Safety Sweep
        """
        await asyncio.sleep(2)  # انتظر WS يتصل

        # Restore durable watermarks BEFORE subscribing: a restart during
        # an outage resumes replay of the outage period instead of
        # seeding from the post-restart price (owner decision 2026-12-30).
        # Fail closed: unreadable evidence retries here; subscribing
        # (and thus live evaluation) does not start without it.
        while self._running:
            try:
                from capitalguard.infrastructure.observability.feed_evidence import load_evidence
                with session_scope() as _session:
                    _evidence = load_evidence(_session) or {}
                _snapshot = (_evidence.get("previous_snapshot")
                             or _evidence.get("snapshot") or {})
                for _client in (self.client, self.spot_client):
                    if _client is None:
                        continue
                    for _entry in (_snapshot.get("clients") or []):
                        if isinstance(_entry, dict) and _entry.get("market") == _client.MARKET:
                            _n = _client.restore_watermarks(
                                _entry.get("watermarks") or {},
                                _entry.get("degraded_symbols") or ())
                            if _n:
                                log.warning(
                                    "PriceStreamer: restored %d %s watermark(s) after restart; degraded symbols re-enter replay.",
                                    _n, _client.MARKET)
                break
            except Exception as _exc:
                log.error(
                    "PriceStreamer: durable feed evidence unreadable (%s); "
                    "subscriptions held until it is read.",
                    type(_exc).__name__)
                await asyncio.sleep(5)

        # Initial Load من DB
        await self._load_initial_symbols()

        # Pub/Sub listener
        self._pubsub_task = asyncio.ensure_future(
            self._listen_symbol_events()
        )

        # Safety Sweep من الذاكرة
        self._sweep_task = asyncio.ensure_future(
            self._safety_sweep_loop()
        )

    # ─────────────────────────────────────────────────────────────
    # Initial Load — DB query واحدة عند startup
    # ─────────────────────────────────────────────────────────────

    async def _sync_plan_streams(self, triggers=None) -> None:
        owner = getattr(self, 'plan_evidence', None)
        reconcile = getattr(owner, 'reconcile', None)
        if reconcile is None:
            return frozenset()
        if triggers is None:
            index = self.active_triggers_ref or {}
            triggers = [trigger for rows in list(index.values()) for trigger in rows]
        desired = reconcile(triggers, spot_feed_available=self.spot_client is not None,
                            futures_feed_available=self.client is not None)
        # desired entries are (market, symbol, interval); older owners in
        # tests may still return (symbol, interval) meaning Spot.
        by_market = {'Spot': set(), 'Futures': set()}
        for item in desired:
            if len(item) == 3:
                by_market.setdefault(item[0], set()).add((item[1], item[2]))
            else:
                by_market['Spot'].add(tuple(item))
        pressure = len(desired), len(owner.watched_symbols), owner.capped_count
        if pressure != getattr(self, '_plan_pressure', None):
            self._plan_pressure = pressure
            log.info("PLAN stream pressure: klines=%d symbols=%d deferred=%d", *pressure)
        watched_for = getattr(owner, 'watched_symbols_for', None)
        if self.spot_client is not None:
            await self.spot_client.update_plan_kline_scopes(
                by_market['Spot'], watched_symbols=watched_for('Spot') if watched_for else owner.watched_symbols)
        if getattr(self, 'client', None) is not None:
            await self.client.update_plan_kline_scopes(
                by_market['Futures'], watched_symbols=watched_for('Futures') if watched_for else frozenset())
        requests = list(getattr(owner, 'held_recovery_requests', lambda: [])())
        for request in requests:
            market, symbol, tail = request[:3]
            client = self.spot_client if market == 'Spot' else getattr(self, 'client', None)
            force = getattr(client, 'force_resync_from', None)
            if force is None:
                continue
            # Spend one bounded attempt only on an accepted resync; a
            # refusal (backfill running, budget exhausted, cursor at
            # the tail) keeps the attempt for the next retry.
            if force(symbol, tail) is True and len(request) >= 5:
                note = getattr(owner, 'note_recovery_accepted', None)
                if note is not None:
                    note(market, symbol, request[3], tail, request[4])
        self._schedule_held_plan_retry(requests)
        return owner.watched_symbols_for('Spot') if watched_for else owner.watched_symbols

    def _schedule_held_plan_retry(self, requests) -> None:
        """Prompt bounded retry while a plan hold stands, so recovery
        does not wait for the 5-minute sweep or an unrelated symbol
        event. One task at a time; an unchanged hold signature gets
        at most HELD_PLAN_RETRY_MAX prompt retries, then the sweep
        cadence owns it. A changed/cleared hold resets the count."""
        signature = tuple(sorted(
            (r[0], r[1], r[2], r[4] if len(r) >= 5 else None)
            for r in requests))
        if not signature:
            self._held_plan_retry_signature = None
            self._held_plan_retry_count = 0
            return
        if signature != getattr(self, '_held_plan_retry_signature', None):
            self._held_plan_retry_signature = signature
            self._held_plan_retry_count = 0
        task = getattr(self, '_held_plan_retry_task', None)
        if task is not None and not task.done():
            return
        if self._held_plan_retry_count >= HELD_PLAN_RETRY_MAX:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._held_plan_retry_count += 1
        self._held_plan_retry_task = loop.create_task(
            self._held_plan_retry_later())

    async def _held_plan_retry_later(self) -> None:
        await asyncio.sleep(HELD_PLAN_RETRY_SECONDS)
        if getattr(self, '_running', False):
            await self._sync_plan_streams()

    def _existing_spot_watch(self, symbol):
        rows = (self.active_triggers_ref or {}).get(f"{symbol}:{SPOT}", ())
        return any(row.get('native_order_kind') != 'PLAN' for row in rows)

    async def _load_initial_symbols(self) -> None:
        """
        يجلب كل الرموز التي لديها دورة متابعة مفتوحة من DB مرة واحدة عند startup،
        بما فيها WATCHLIST التي تنتظر سعر الدخول.
        بعد هذه اللحظة لا توجد DB queries دورية.
        """
        symbols: Set[str] = set()
        try:
            # Synchronous DB read in a worker thread: this runs on the
            # alert loop at startup, and a slow/blocked remote DB must
            # not park tick routing behind it. Only plain data crosses
            # back to the loop.
            def _read_initial():
                with session_scope() as session:
                    recs = session.query(Recommendation).filter(
                        Recommendation.status.in_([
                            RecommendationStatusEnum.ACTIVE,
                            RecommendationStatusEnum.PENDING,
                        ])
                    ).all()
                    trades = session.query(UserTrade).filter(
                        UserTrade.status.in_([
                            UserTradeStatusEnum.WATCHLIST,
                            UserTradeStatusEnum.PENDING_ACTIVATION,
                            UserTradeStatusEnum.ACTIVATED,
                        ])
                    ).all()

                    from capitalguard.application.services.native_stage_b_recovery import live_plan_trigger
                    initial_plans = [plan for row in recs if (plan := live_plan_trigger(row)) is not None]
                    ordinary_recs = [(getattr(row, 'asset', None), getattr(row, 'market', None)) for row in recs
                                     if getattr(row, 'native_order_kind', None) != 'PLAN']
                    trade_symbols = [row.asset for row in trades if row.asset and getattr(row, 'entry_plan_terms', None) is None]
                return initial_plans, ordinary_recs, trade_symbols

            initial_plans, ordinary_recs, trade_symbols = await asyncio.to_thread(_read_initial)

            # Determine capacity before issuing a new trade subscription solely for a PLAN.
            spot_symbols = set(await self._sync_plan_streams(initial_plans))
            _owner = self.plan_evidence
            if _owner is not None and hasattr(_owner, 'watched_symbols_for'):
                symbols.update(_owner.watched_symbols_for('Futures'))
            for asset, market in ordinary_recs:
                if asset:
                    if self.spot_enabled:
                        venue = venue_for_market(market)
                        if venue == SPOT:
                            spot_symbols.add(asset.upper())
                            continue
                        if venue is None:
                            continue
                    symbols.add(asset.upper())
            symbols.update(asset.upper() for asset in trade_symbols)

            if spot_symbols and self.spot_client is not None:
                await self.spot_client.update_subscriptions(list(spot_symbols))
                self._subscribed_spot = spot_symbols
                log.info("PriceStreamer: initial load: Spot venue subscribed to %d symbols.", len(spot_symbols))

            if symbols:
                await self.client.update_subscriptions(list(symbols))
                self._subscribed_symbols = symbols
                log.info(
                    "PriceStreamer: initial load — subscribed to %d symbols: %s",
                    len(symbols), symbols,
                )
            else:
                log.warning("PriceStreamer: no active symbols at startup (the stream watches nothing until a subscription arrives).")

        except Exception as e:
            log.error("PriceStreamer: initial load failed (%s)", type(e).__name__)

    # ─────────────────────────────────────────────────────────────
    # Redis Pub/Sub listener — event-driven
    # ─────────────────────────────────────────────────────────────

    async def _listen_symbol_events(self) -> None:
        """
        يستمع لـ Redis channel "cg:symbol_update".
        يستيقظ فوراً عند نشر توصية جديدة بدون أي polling.

        إذا Redis غير متاح → يُعيد المحاولة كل 30 ثانية.
        """
        log.info("PriceStreamer: Pub/Sub listener starting...")

        while self._running:
            try:
                url = os.getenv("REDIS_URL")
                if not url:
                    log.info(
                        "PriceStreamer: No REDIS_URL — "
                        "in-process symbol bus + Safety Sweep handle updates."
                    )
                    return  # Safety Sweep تكفي كشبكة أمان

                try:
                    import redis.asyncio as aioredis
                except ImportError:
                    log.warning("PriceStreamer: redis.asyncio not available.")
                    return

                client = aioredis.from_url(url, decode_responses=True,
                                           socket_connect_timeout=2.0)

                async with client.pubsub() as pubsub:
                    await pubsub.subscribe(SYMBOL_UPDATE_CHANNEL)
                    log.info(
                        "PriceStreamer: subscribed to Redis channel '%s'.",
                        SYMBOL_UPDATE_CHANNEL,
                    )

                    async for message in pubsub.listen():
                        if not self._running:
                            break

                        if message.get("type") != "message":
                            continue

                        try:
                            data = json.loads(message.get("data", "{}"))
                        except (json.JSONDecodeError, TypeError) as _exc:
                            _log_swallowed(log, "price_streamer:272", _exc, level=logging.DEBUG)
                            continue

                        await self._handle_symbol_event(
                            data.get("action"),
                            (data.get("symbol") or "").upper(),
                            data.get("market"),
                        )

            except asyncio.CancelledError:
                log.info("PriceStreamer: Pub/Sub listener cancelled.")
                break
            except Exception as e:
                log.error(
                    "PriceStreamer: Pub/Sub error (%s) — retrying in 30s.", type(e).__name__
                )
                await asyncio.sleep(30)

    async def _handle_symbol_event(self, action, symbol, market) -> bool:
        """One symbol event, from Redis Pub/Sub or the in-process bus.

        Returns True only when Binance has ACCEPTED the subscription
        on the current socket (its result reply for the request, or a
        live aggTrade tick) -- a successful send alone never returns
        True. False when acceptance is not proven (empty symbol,
        streamer not running, unknown action, socket disconnected so
        the symbol is only queued, a send failed, Binance rejected,
        or no reply within the ack bound). Membership in the desired
        set is never the result: the set is kept on failure so the
        sweep/retry resends the same union. A required in-process
        handoff awaits this result; the Redis listener ignores it
        exactly as before.

        Named bound for PLAN: a PLAN-only Spot symbol outside the
        watched kline scopes has NO aggTrade subscription by design,
        so this result never claims one for it (see _spot_event);
        a PLAN symbol inside the watched scopes proves aggTrade
        acceptance here, while its kline acceptance is verified
        separately (_plan_kline_verified) and held until then.
        """
        symbol = (symbol or "").upper()
        if not symbol or not self._running:
            return False
        if self.spot_client is not None and venue_for_market(market) == SPOT:
            await self._sync_plan_streams()
            return await self._spot_event(action, symbol)
        if action == "ADD":
            await self._sync_plan_streams()
            # Always ask the client, even for a symbol already in the
            # desired set: only its result proves the current socket
            # actually carries the subscription.
            subscribed = await self.client.update_subscriptions(
                list(self._subscribed_symbols | {symbol}), wait_ack=True
            )
            self._subscribed_symbols.add(symbol)
            if subscribed is True:
                log.info("PriceStreamer: subscribed to new symbol: %s", symbol)
                return True
            log.warning(
                "PriceStreamer: subscription not accepted for %s "
                "(queued, send failed, rejected, or unacknowledged); "
                "handoff must not claim it.", symbol)
            return False
        if action == "REMOVE":
            return await self._maybe_unsubscribe(symbol)
        return False

    async def _spot_event(self, action: str, symbol: str) -> bool:
        """Spot venue add/remove. Refcounted per (symbol, market): a Spot symbol is dropped only when no Spot
        trigger for it remains, whatever Futures triggers exist for the same name.

        ADD returns True only on Binance-accepted aggTrade
        subscription (wait_ack), EXCEPT the named PLAN bound: a
        PLAN-only symbol outside the watched kline scopes intends no
        aggTrade subscription, so True there claims only that the
        Spot socket is connected and the caller's plan-stream sync
        reconciled its scopes -- never an aggTrade or kline
        subscription, and never while the socket is disconnected
        (a disconnected PLAN handoff fails and stays shadow for the
        existing retry, exactly like any other symbol)."""
        owner = getattr(self, 'plan_evidence', None)
        watched = getattr(owner, 'watched_symbols', frozenset())
        rows = (self.active_triggers_ref or {}).get(f"{symbol}:{SPOT}", ())
        plan_only = bool(rows) and all(row.get('native_order_kind') == 'PLAN' for row in rows)
        if action == "ADD":
            # No trigger index yet: subscribe as before (rows empty,
            # not plan-only); the sweep refcounts once the index lands.
            # Already-desired symbols are revalidated with the client:
            # only its actual result proves the socket carries them.
            if not plan_only or symbol in watched:
                subscribed = await self.spot_client.update_subscriptions(
                    list(self._subscribed_spot | {symbol}), wait_ack=True)
                self._subscribed_spot.add(symbol)
                if subscribed is True:
                    log.info("PriceStreamer: [Pub/Sub] Spot venue subscribed to a new symbol.")
                    return True
                log.warning("PriceStreamer: Spot subscription not accepted "
                            "(queued, send failed, rejected, or "
                            "unacknowledged).")
                return False
            # Plan-only symbol outside the watched kline scopes: no
            # Spot aggTrade subscription is intended, so none is
            # claimed. The bounded claim is only: socket connected
            # and plan scopes reconciled by the caller's sync. On a
            # disconnected socket even that is false -- fail, never
            # report a PLAN handoff successful into a dead socket.
            if getattr(self.spot_client, "connected", False) is True:
                return True
            log.warning("PriceStreamer: PLAN-only Spot handoff for %s "
                        "refused: socket disconnected, no price flow "
                        "exists to hand off to.", symbol)
            return False
        if action == "REMOVE":
            if self.active_triggers_ref is None:
                return False
            if f"{symbol}:{SPOT}" not in self.active_triggers_ref and symbol in self._subscribed_spot:
                removed = await self.spot_client.update_subscriptions(
                    list(self._subscribed_spot - {symbol}), wait_ack=True)
                if removed is not True:
                    return False  # desired set kept; sweep retries
                self._subscribed_spot.discard(symbol)
            return True
        return False

    async def _maybe_unsubscribe(self, symbol: str) -> bool:
        """
        يُلغي الاشتراك من رمز فقط إذا لم يعد له triggers نشطة.
        يستخدم active_triggers_ref بدلاً من DB.
        Returns the client's Binance-accepted result when a removal
        was sent; True when nothing needed removing, False when the
        removal was not accepted (desired set kept for the sweep).
        """
        if self.active_triggers_ref is None:
            return False
        # فحص: هل لا يزال الرمز في active_triggers؟
        still_needed = any(
            key.startswith(f"{symbol}:") and (not self.spot_enabled or venue_of_key(key) != SPOT)
            for key in self.active_triggers_ref.keys()
        )
        if not still_needed and symbol in self._subscribed_symbols:
            remaining = self._subscribed_symbols - {symbol}
            removed = await self.client.update_subscriptions(
                list(remaining), wait_ack=True)
            if removed is not True:
                return False
            self._subscribed_symbols.discard(symbol)
            log.info(
                "PriceStreamer: [Pub/Sub] unsubscribed from %s (no active triggers).",
                symbol,
            )
        return True

    # ─────────────────────────────────────────────────────────────
    # Safety Sweep — كل 5 دقائق من الذاكرة
    # ─────────────────────────────────────────────────────────────

    async def _safety_sweep_loop(self) -> None:
        """
        يُزامن WS subscriptions مع active_triggers كل 5 دقائق.
        يقرأ من الذاكرة فقط — صفر DB queries.
        دوره: تصحيح أي تباين ناتج عن فقدان رسالة Pub/Sub.
        """
        while self._running:
            await asyncio.sleep(SAFETY_SWEEP_INTERVAL)
            try:
                if self.active_triggers_ref is None:
                    continue

                # الرموز النشطة حالياً في الذاكرة
                needed: Set[str] = set()
                needed_spot = set(await self._sync_plan_streams())
                _owner = self.plan_evidence
                if _owner is not None and hasattr(_owner, 'watched_symbols_for'):
                    needed.update(_owner.watched_symbols_for('Futures'))
                for key in list(self.active_triggers_ref.keys()):
                    symbol = key.split(":")[0]
                    if symbol:
                        if self.spot_client is not None and venue_of_key(key) == SPOT:
                            if self._existing_spot_watch(symbol):
                                needed_spot.add(symbol)
                        else:
                            needed.add(symbol)

                # Always re-ask the client, not only on a set change:
                # a queued/failed send stays pending in the client and
                # this call is what resends it (no wire send when
                # nothing is pending). Desired sets update regardless;
                # they are intent, never proof of subscription.
                if self.spot_client is not None and (needed_spot or self._subscribed_spot):
                    if needed_spot != self._subscribed_spot:
                        log.info("PriceStreamer: [Safety Sweep] syncing Spot subscriptions (%d needed, %d subscribed).",
                                 len(needed_spot), len(self._subscribed_spot))
                    await self.spot_client.update_subscriptions(list(needed_spot))
                    self._subscribed_spot = needed_spot

                if needed or self._subscribed_symbols:
                    if needed != self._subscribed_symbols:
                        log.info(
                            "PriceStreamer: [Safety Sweep] syncing subscriptions "
                            "(%d needed, %d subscribed).",
                            len(needed), len(self._subscribed_symbols),
                        )
                    await self.client.update_subscriptions(list(needed))
                    self._subscribed_symbols = needed

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error("PriceStreamer: Safety Sweep error (%s)", type(e).__name__)

    # ─────────────────────────────────────────────────────────────
    # Price handler — بدون تغيير
    # ─────────────────────────────────────────────────────────────

    async def _handle_price(self, payload: dict, *, source_market: Optional[str] = None) -> None:
        """Feed AlertService with a stream payload from BinanceWSClient.

        Tick payloads carry a point price (low == high == close) from the UM
        Futures aggTrade stream plus venue provenance fields. Control payloads
        (degraded / resync_done / unsubscribed) pass through untouched. The
        venue-labelled cache write lives only in the AlertService router — a
        single writer, never dual-written across venues.
        """
        # Only the two actual Binance client callbacks bind source_market.
        # Routing below is unchanged; the sidecar does not write the scalar cache.
        owner = getattr(self, "plan_evidence", None)
        if "plan_kline" in payload:
            candle = payload["plan_kline"]
            if (owner is not None and source_market is not None and payload.get("market") == source_market
                    and owner.observe_candle(source_market, candle)):
                await self._deliver({"control": "plan_candle_ready", "symbol": candle.symbol, "market": source_market}, source_market=source_market)
            return  # A finalized bar can never masquerade as a live scalar tick or update its cache.
        if owner is not None and source_market is not None and payload.get("market", FUTURES) == source_market:
            owner.observe_point(source_market, payload)
        if source_market is not None and payload.get("market", FUTURES) == source_market:
            self.card_quotes.observe(source_market, payload)
        if payload.get("control") == "plan_connection_lost":
            return  # PLAN-only control never changes unrelated trigger or quote state.
        if "control" in payload:
            await self._deliver(payload, source_market=source_market)
            return
        # Shadow event log: non-blocking offer beside the live path;
        # overflow/failure degrades to the owner face only.
        shadow = getattr(self, "event_log_shadow", None)
        if shadow is not None and source_market is not None:
            shadow.offer(payload, market=source_market)
        symbol = payload["symbol"]
        price = payload["price"]
        _tick = {
            "symbol":   symbol,
            "market":   payload.get("market") or "Futures",
            "low":      payload.get("low", price),     # replay WINDOW: extremes; live tick: the point
            "high":     payload.get("high", price),
            "close":    payload.get("close", price),
            "venue_ts": payload.get("venue_ts"),
            "venue_ts_end": payload.get("venue_ts_end"),
            "window":   payload.get("window"),
            "legs":     payload.get("legs"),  # ordered turning-point legs of a collapsed window
            "agg_id":   payload.get("agg_id"),
            "replay":   bool(payload.get("replay")),
            "replay_gen": payload.get("replay_gen"),
            "scalar_source_market": source_market if payload.get("market", FUTURES) == source_market else None,
            "_held_replay_ids": payload.get("_held_replay_ids"),
            "_held_replay_complete": payload.get("_held_replay_complete"),
            "enq_mono": time.monotonic(),  # diagnostic: lets the router measure its own lag
        }
        if payload.get("platform"):
            # Explicit platform only: the governing Binance payloads
            # stay byte-identical to the pre-partition delivery.
            _tick["platform"] = payload["platform"]
        await self._deliver(_tick, source_market=source_market)

#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/sched/price_streamer.py ---
