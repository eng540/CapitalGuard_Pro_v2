# ---  START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
# File: src/capitalguard/application/services/alert_service.py
# Version: v30.0-PARTITIONED
#
# ✅ THE UPGRADE — Partitioned Processing (معالجة مُقسَّمة لكل رمز):
#
# المشكلة في v29:
#   queue واحدة + معالج واحد sequential:
#   BTC يضرب SL → يستغرق 1-2 ثانية (DB + Telegram)
#   ETH/SOL/XRP تنتظر في الـ queue بلا داعٍ
#
# الهيكل الجديد — طبقتان:
#
#   الطبقة 1: price_queue (Router)
#     تستقبل كل التيكات من PriceStreamer
#     تُوجِّهها فوراً لـ queue الرمز المناسب
#     لا تقوم بأي معالجة — router فقط
#
#   الطبقة 2: _symbol_queues[key] + _symbol_workers[key]
#     queue منفصلة لكل رمز: "BTCUSDT:Futures", "ETHUSDT:Futures", ...
#     worker منفصل لكل رمز يعمل باستقلالية تامة
#     BTC يضرب SL؟ ETH وSOL لا يتأثران أبداً
#
# النتيجة:
#   قبل: 1 queue × N رمز = رمز واحد يحجب الباقين
#   بعد: N queue × N worker = كل رمز في مساره المستقل
#
# ✅ محفوظ من v29.0:
#   FIX-A, FIX-B, FIX-C (price_queue, triggers_lock, PriceStreamer)
#   كل منطق evaluation (SL/TP/ENTRY) بدون تغيير
#   PriceStreamer interface بدون تغيير
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-17

import logging
import asyncio
import contextvars
from dataclasses import replace
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from itertools import chain
import threading
import uuid
from typing import List, Dict, Any, Optional, Union
from decimal import Decimal, InvalidOperation
import os
import time
from datetime import datetime, timedelta, timezone

from capitalguard.infrastructure.db.uow import session_scope, independent_read_session
from capitalguard.application.services.scalar_target_terms import scalar_target_terms
from capitalguard.application.services.trailing_restart import (
    TrailingDBPause, TrailingPoint, TrailingRecoveryFence, TrailingRecoveryStale, read_checkpoint,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, user_trade_close_fill_ok, user_trade_market
from capitalguard.infrastructure.db.models import (
    Recommendation,
    RecommendationEvent,
    UserTrade,
    RecommendationStatusEnum,
    UserTradeStatusEnum,
    OrderTypeEnum,
)
from capitalguard.application.strategy.engine import (
    StrategyEngine,
    BaseAction,
    CloseAction,
    MoveSLAction,
    AlertAction,
)
from capitalguard.infrastructure.sched.price_streamer import PriceStreamer
from capitalguard.infrastructure.market.market_venue import (
    canonical_market, index_market, scalar_spot_cutover_utc, spot_feed_enabled,
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

if False:
    from .lifecycle_service import LifecycleService
    from .price_service import PriceService

from capitalguard.application.services.evaluation_checkpoint import (
    StaleGenerationError)
from capitalguard.application.services.worker_lease import (
    DEFAULT_LEASE_TTL_SECONDS, DEFAULT_RENEW_INTERVAL_SECONDS,
    LeaseHeldError, LeaseRenewalFailed, StaleLeaseError,
    WorkerLeaseStore)
from capitalguard.application.services.selective_recovery_service import (
    MarketGapRepository, ProvenAbsence, SelectiveRecoveryService,
    evaluation_enabled_from_env)
from capitalguard.domain.unconfirmed_watch import is_unconfirmed_watch
from capitalguard.domain.scalar_crossing import ScalarCrossing
from capitalguard.domain.crossed_level_index import CrossedLevelIndex, IndexedLevel

log = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────
# حجم الـ routing queue (الطبقة 1)
def _decimal_or_none(value: Any):
    try:
        out = Decimal(str(value)) if value is not None else None
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out is not None and out.is_finite() and out > 0 else None


def _stop_in_force(points: list, venue_ts_ms: Any):
    """The stop in force at a venue trade time, from an ordered list of
    (stamp_ms, stop) points; the first point (stamp 0) is the pre-edit stop.
    venue_ts None -> the newest (current) stop. Empty history -> None."""
    if not points:
        return None
    if venue_ts_ms is None:
        return points[-1][1]
    try:
        ts_ms = int(float(venue_ts_ms))
    except (TypeError, ValueError):
        return points[-1][1]
    eff = points[0][1]
    for stamp, stop in points:
        if stamp <= ts_ms:
            eff = stop
        else:
            break
    return eff


def _created_after_venue_ts(trigger: Dict[str, Any], venue_ts_ms: Any) -> bool:
    """True when the trigger was created AFTER the venue trade time (ms epoch):
    such a trade must never activate or affect the trigger during replay."""
    created = trigger.get("created_at")
    if created is None:
        return False
    try:
        ts_ms = int(float(venue_ts_ms))
        if isinstance(created, datetime):
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return created.timestamp() * 1000 > ts_ms
    except (TypeError, ValueError, OSError):
        return False
    return False


from capitalguard.config import settings as _deployment_settings

# Deployment-profile backpressure bounds (defaults preserve the current
# profile; larger environments raise them by configuration).
ROUTER_QUEUE_SIZE = _deployment_settings.ROUTER_QUEUE_SIZE

# حجم كل symbol queue (الطبقة 2)
# كل رمز يحصل على تيك واحد في الثانية → 10 تيكات كافية
SYMBOL_QUEUE_SIZE = _deployment_settings.SYMBOL_QUEUE_SIZE
# Parked replay/control payloads per symbol key while its worker queue
# is full. Replay evidence and controls are NEVER saturation-dropped
# (live 2026-12-30: an exact-page burst of 5000 ticks on a 1000 queue
# dropped replay ticks, the drop lowered the transport watermark
# mid-attempt, and recovery failed continuity / re-degraded after
# every success). They park in FIFO and drain as the worker frees
# slots, while the router keeps serving other symbols -- it NEVER
# waits behind one key, even beyond this bound (HOLD 19065). The
# bound limits only LIVE ticks parking behind evidence (beyond it
# they keep the saturation-drop + resync contract); evidence itself
# parks past the bound, bounded per episode by the backfill volume
# (exact pages, then collapsed windows), and crossing the bound is
# logged once per key and counted in the owner feed diagnostics.
DISPATCH_PARKED_MAX_PER_KEY = (
    _deployment_settings.DISPATCH_PARKED_MAX_PER_KEY)
PRICE_CACHE_FLUSH_INTERVAL_S = 0.25  # latest-price WebApp cache writer period
PRICE_CACHE_WRITE_TIMEOUT_S = 0.5

# Bound for every hop that waits on the background (owning) loop from a
# foreign thread/loop: re-seed, add-trigger and remove-trigger. The work
# on the owning loop is in-memory only, so a healthy loop answers in
# milliseconds; 10s is generous headroom, not a wait anyone should see.
# Without a bound, a loop that stops after the is_running() check parks
# the caller forever -- for activation that caller holds an open DB
# session and the recommendation row lock (process_activation_event
# re-seeds before commit). On timeout the hop is abandoned: cancelling
# a run_coroutine_threadsafe future does not stop its queued coroutine
# from running when the loop recovers (verified on CPython 3.12), so
# each hopped coroutine also checks an abandon flag before mutating --
# a late execution must not reset engine state after progress, nor
# resurrect a removed trigger. The failure is explicit, and an index rebuild is
# scheduled so the state is re-derived from the DB once the loop runs.
OWNER_LOOP_HOP_TIMEOUT_S = 10.0


def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    if value is None:
        return default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except (InvalidOperation, TypeError, ValueError):
        return default


# Symbol keys whose lifecycle COMMITTED during the current worker tick. Set by the worker per tick (a fresh set in that
# task's context); outside a worker tick (bot threads, other tasks) it is None and notes are ignored, so there is no
# shared flag a foreign commit could leave behind.
_TRAILING_DB_RECHECK = contextvars.ContextVar("cg_trailing_db_recheck", default=False)
_TICK_COMMITS: "contextvars.ContextVar[Optional[set]]" = contextvars.ContextVar("cg_tick_commits", default=None)
# Current tick's evaluation context for architecture phase 2: the path
# key, its agg interval, and the lifecycle transitions staged as
# individual result rows inside their own lifecycle transactions
# during this tick.  Set by the worker per tick beside _TICK_COMMITS;
# None outside a worker tick, so a foreign/manual commit stages no
# evaluation result row.
_TICK_CONTEXT: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("cg_tick_context", default=None)
_REBUILD_RETRY_DELAYS = (0, 1.0, 3.0)  # seconds before each rebuild attempt

# A healthy DB index refreshes every 600s; stale reads cannot prove coverage.
_INDEX_COVERAGE_TTL_SECONDS = 720.0


def price_condition_met(side, low_price, high_price, target_price, condition_type,
                        *, reference_price=None, order_type="LIMIT") -> bool:
    """The one touch predicate (live ticks and the M4.3 WATCH replay share it),
    delegating to the unified activation contract: an ENTRY is reached only
    when the observed range actually reaches the level from the reference
    side — a wrong-side LIMIT never fires on a tick merely beyond it.
    Without a reference, legacy callers keep the limit-side predicate; the
    pending-evaluation path below always supplies its reference/first-eval
    guard, so no live activation relies on the legacy form."""
    from capitalguard.application.services.activation_contract import entry_touched, level_touched
    cond = (condition_type or "").upper()
    if cond == "ENTRY":
        if reference_price is not None:
            return entry_touched(side, order_type, target_price, low=low_price, high=high_price,
                                 reference_price=reference_price)
        side_upper = str(getattr(side, "value", side) or "").upper()
        if side_upper == "LONG":
            return low_price <= target_price
        if side_upper == "SHORT":
            return high_price >= target_price
        return False
    return level_touched(side, target_price, low=low_price, high=high_price, kind=cond)


class _IndexSnapshot(dict):
    pending_administrative_notice_ids: frozenset = frozenset()


class _SymbolQueue(asyncio.Queue):
    """A production symbol worker owns this queue and its bounded recovery cursor."""

    def __init__(self, *, maxsize: int):
        super().__init__(maxsize=maxsize)
        self.trailing_db_pause: TrailingDBPause | None = None
        self.trailing_check_in_progress = False


class _SessionPerCallGapRepository(MarketGapRepository):
    """Durable gap store for the live sink/scheduler threads.

    ``MarketGapRepository`` works on a caller session; the gap sink
    runs on feed threads and ``run_pending`` on its own thread, so
    every operation here opens, commits and closes its own session
    -- no session is ever shared across threads, and a recorded
    gap is durable before the sink returns.
    """

    def __init__(self, session_factory):
        super().__init__(None)
        self._session_factory = session_factory
        self._lock = threading.Lock()

    def _run(self, operation):
        with self._lock:
            session = self._session_factory()
            try:
                self.session = session
                result = operation()
                session.commit()
                return result
            except Exception:
                session.rollback()
                raise
            finally:
                self.session = None
                session.close()

    def save(self, gap, proof_plan=None):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).save(gap, proof_plan))

    def get(self, gap_id):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).get(gap_id))

    def open_gaps(self, now_ms):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).open_gaps(now_ms))

    def find_open_overlapping(self, venue, market, symbol,
                              start_agg_id, end_agg_id_exclusive):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).find_open_overlapping(
                venue, market, symbol, start_agg_id,
                end_agg_id_exclusive))

    def record_evidence(self, gap, **kwargs):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).record_evidence(
                gap, **kwargs))

    def closed_gaps(self, venue, market, symbol):
        return self._run(lambda: super(
            _SessionPerCallGapRepository, self).closed_gaps(
                venue, market, symbol))


class _SelectiveRecoveryProviderUnavailable(RuntimeError):
    """A named provider boundary: held, never an invented result."""


class AlertService:
    """
    AlertService v30 — Partitioned Processing.

    Architecture:
      Binance WS → PriceStreamer → price_queue (Router)
          ↓
      _route_ticks() → symbol_queues["BTCUSDT:Futures"]
                     → symbol_queues["ETHUSDT:Futures"]
                     → symbol_queues["SOLUSDT:Futures"]
          ↓              ↓              ↓
      worker_BTC     worker_ETH     worker_SOL
      (مستقل)        (مستقل)        (مستقل)
          ↓
      lifecycle → DB + Telegram
    """

    def __init__(
        self,
        lifecycle_service: "LifecycleService",
        price_service: "PriceService",
        repo: RecommendationRepository,
        strategy_engine: StrategyEngine,
        streamer: Optional[PriceStreamer] = None,
    ):
        self.lifecycle_service = lifecycle_service
        self.price_service = price_service
        self.repo = repo
        self.strategy_engine = strategy_engine

        self._streamer_arg = streamer
        # Candidate seam: no provider is registered until provenance and fencing are proven.
        self.native_stage_b_evidence_owner = None
        self.plan_evidence_owner = None

        # ── Tier 1: Router Queue ───────────────────────────────────────────
        # تستقبل كل التيكات — PriceStreamer يكتب هنا (interface بدون تغيير)
        self.price_queue: Optional[asyncio.Queue] = None

        # ── Tier 2: Per-Symbol Queues + Workers ────────────────────────────
        # يُنشأ ديناميكياً عند أول تيك لكل رمز
        self._symbol_queues: Dict[str, asyncio.Queue] = {}
        self._symbol_workers: Dict[str, asyncio.Task] = {}
        self._stopping = False

        # ── Thread Safety ─────────────────────────────────────────────────
        self._sync_lock = threading.RLock()
        self._triggers_lock: Optional[asyncio.Lock] = None
        self._workers_lock: Optional[asyncio.Lock] = None  # لحماية _symbol_workers

        # ── Triggers Index ────────────────────────────────────────────────
        self.active_triggers: Dict[str, List[Dict[str, Any]]] = {}

        # ── Tasks ─────────────────────────────────────────────────────────
        self._routing_task: Optional[asyncio.Task] = None    # Router (Tier 1)
        self._index_sync_task: Optional[asyncio.Task] = None
        self._price_cache_pending: Dict[str, float] = {}
        self._price_cache_task: Optional[asyncio.Task] = None
        self._bg_thread: Optional[threading.Thread] = None
        self._bg_loop: Optional[asyncio.AbstractEventLoop] = None
        self.streamer: Optional[PriceStreamer] = None
        self._last_tick_at: Optional[float] = None  # time.monotonic() of last routed tick
        self._symbol_last_tick: Dict[str, float] = {}  # key -> monotonic of last tick for that symbol key
        # Symbols whose stream is degraded (gap/backfill failure/local saturation).
        # Visibility mirror for /ready/diagnostics; evaluation gating itself is
        # worker-local and ordered through the per-symbol queues (never racy).
        # A symbol leaves this set only via a consumed resync_done/unsubscribed.
        self._degraded_symbols: set = set()
        self._worker_degraded: set = set()  # keys whose worker consumed resync_start and awaits resync_done
        # Boot-degraded scopes (reviewer 20914): scope -> blockers.
        # A scope whose boot verification stopped at a named hole
        # (e.g. Futures plan ``gap``) is gated BEFORE start: no live
        # tick, ordinary replay or plan candle on it may produce a
        # result or a send over the hole, while healthy scopes run.
        # The gate lifts only on documented verified recovery
        # (clear_boot_degraded_scope with evidence, via selective
        # recovery settlement + proven live resync); a resync_done
        # alone never lifts it and the marker stays at the last
        # proven bound meanwhile.
        self._boot_gap_scopes: Dict[str, tuple] = {}
        # End of the latest routed episode, awaiting its own worker acknowledgments.
        self._pending_resync_completion: Dict[str, set] = {}
        # Resync episode generation per scope, bumped by the
        # router on every routed resync_start (HOLD 19204). A
        # deferred clear captures the generation it belongs to
        # and must never delete a newer episode's state.
        self._resync_episode_generation: Dict[str, int] = {}
        # Saturation drops not yet covered by a routed resync cycle:
        # symbol -> (key, earliest dropped agg_id, failure already logged,
        # accepted awaiting resync_start). While an entry exists the
        # symbol must not leave degraded; unaccepted entries are retried
        # on the next overflow or dispatch for the symbol.
        self._saturation_resync_pending: Dict[str, tuple] = {}
        self._trailing_startup_pending: set = set()
        # Recovery owns memory until its durable terms/anchor change or the item ends.
        # An index refresh is not evidence of either outcome.
        self._trailing_restore_active: set = set()
        self._replay_horizon_local: Dict[str, frozenset] = {}  # fallback horizon map when no streamer is attached
        # Read-only diagnostics state (written by the background loop, copied under _diag_lock by readers).
        self._diag_lock = threading.Lock()
        self._instance_id: str = uuid.uuid4().hex
        self._index_generation: int = 0
        self._index_built_at: Optional[float] = None
        self._index_counts: Dict[str, int] = {"symbols": 0, "recommendation": 0, "user_trade": 0}
        self._worker_stats: Dict[str, Dict[str, Any]] = {}
        self._trigger_loaded: Dict[Any, Any] = {}  # (item_type, id) -> (generation, via, monotonic)
        # Shared feed-blind confirmation state: market (None/Futures/Spot)
        # -> monotonic first observation of active triggers with no routed
        # tick after startup grace. /ready and the owner /ops_status face
        # observe through observe_feed_blind(), so neither surface can
        # confirm blindness on a different clock from the other.
        self._feed_blind_first_seen: Dict[Optional[str], Optional[float]] = {}
        self._feed_blind_lock = threading.Lock()
        # Stop-edit history: (item_type, id) -> ordered [(venue_stamp_ms, stop)],
        # first point (stamp 0) = stop in force before the first committed edit.
        self._stop_edits: Dict[Any, list] = {}
        # Feed watermark per symbol: highest venue_ts (ms) ever observed.
        self._symbol_last_venue_ts: Dict[str, int] = {}
        # Ordering guard for rebuilds that read the DB before a stop edit committed (all under _diag_lock):
        # _patch_seq counts committed-stop patches, _recent_patches keeps the latest per item while a rebuild is
        # reading, _inflight_reads holds the patch sequence at the start of each running rebuild.
        self._patch_seq: int = 0
        self._recent_patches: Dict[Any, Any] = {}  # (item_type, id) -> (seq, Decimal stop)
        self._inflight_reads: List[int] = []
        self._index_read_ticket = 0
        self._index_applied_read_ticket = 0
        self._index_failed_read_ticket = 0
        self._workers_started: int = 0
        self._workers_cleaned: int = 0
        # Set when a post-commit index rebuild could not be scheduled (loop not running yet or already closed).
        # The background runner honours it as its first action once the loop actually runs.
        self._rebuild_missed: bool = False
        # Post-commit rebuilds scheduled but not yet finished (all under _diag_lock). The read
        # ticket only exists once a rebuild starts reading, so this counter closes the window
        # between commit/schedule and read start for idle classification below.
        self._rebuild_pending: int = 0
        self._mutated_keys: set = set()  # symbol keys whose lifecycle changed in the current tick (inline index refresh)
        # Ordinary/user-trade evaluation now runs in worker threads (one
        # per symbol, concurrently), while index refresh and strategy
        # evaluation stay on the alert loop. Every piece of evaluation
        # state shared between those threads is guarded by this lock;
        # it is only held for set/dict operations, never across DB work.
        self._eval_state_lock = threading.Lock()
        self._first_eval_done: set = set()
        self._entry_references: Dict[Any, Any] = {}
        # Declared evidence-gap holds: (key, item_type, id) -> record.
        # Durable in the owner-only feed-evidence store (written at
        # declaration, restored at index build before the streamer
        # starts); this dict is only the in-process mirror. A held
        # trigger is never judged by a later live price and no result
        # is invented for its unproven period (owner 2026-12-30).
        self._evidence_gap_held: Dict[Any, Dict[str, Any]] = {}
        self._evidence_hold_retry_task = None
        # Ownership registry for shielded durable hold writes:
        # _await_hold_store_write shields the write task, so a
        # cancelled/timed-out caller leaves it running; stop()
        # drains every task registered here (reviewer HOLD on
        # 11a5beae -- unregistered, the loop destroyed it pending).
        self._hold_store_write_tasks: set = set()
        # Records behind each registered write, so a write that
        # fails or sticks during shutdown can be retried once and
        # then settled explicitly as outstanding debt instead of
        # being counted drained (reviewer HOLD on 51826ce3).
        self._hold_store_write_records: Dict[Any, Any] = {}
        # Bounded shutdown drain: 30s is 3x the 10s persist
        # timeout -- in-flight landing, one retry, and cleanup
        # spawned by a landing write -- after which stop()
        # settles what is stuck by name and returns; a stuck
        # writer must never make stop() hang forever.
        self._stop_drain_timeout_seconds: float = 30.0
        self._stop_unsettled_hold_writes: list = []
        self._stop_drain_errors: list = []
        # Declared stop outcome (reviewer 20342): a checkpoint
        # thread still alive past the bounded join makes the stop
        # degraded and incomplete -- never a false completion --
        # and leases are not released under it.  _stop_complete
        # is None until a stop() has actually run.
        self._stop_degraded: bool = False
        self._stop_complete: Optional[bool] = None
        self._stop_lease_release_refused: bool = False
        self._stop_checkpoint_thread_stuck: bool = False
        # Startup rebuild task and every future submitted through
        # _schedule_on_background_loop: tracked so stop() drains
        # them instead of leaving them pending on the loop
        # (reviewer HOLD on fa515e07).
        self._rebuild_task = None
        self._background_futures: set = set()
        # Fail-closed gate: start() clears this until durable holds are
        # read; no live evaluation may precede that read.
        self._holds_ready: bool = True
        self._hold_persist_blocked_symbols: set = set()
        self._held_replay_tasks: Dict[str, Any] = {}
        self._held_replay_events: Dict[Any, Any] = {}
        # Evaluated frontier per symbol key (HOLD 19065): the highest
        # CONTIGUOUS agg id whose disposition completed in this
        # process (evaluated by the worker, proven nothing-to-evaluate
        # by the router, or covered by a declared-gap control), plus
        # merged completed intervals waiting behind a gap. The durable
        # feed snapshot caps its saved watermark at this frontier:
        # ticks merely accepted into a queue or parked in memory are
        # NOT evaluated, so a crash must replay them, never skip them.
        self._evaluated_state: Dict[str, Any] = {}
        self._evaluated_lock = threading.Lock()
        # Architecture phase 2: durable evaluation checkpoints, wired
        # beside the in-memory frontier.  A coalescing background thread
        # advances the checkpoint only over phase-1 event-log batches
        # whose whole range the frontier has evaluated and whose rows
        # verify; it never blocks evaluation and never invents coverage
        # the shadow log does not prove.  Owner diagnostics name the
        # last outcome per key.
        self._evaluation_checkpoint_enabled = True
        self._evaluation_checkpoint_session_factory = None
        self._evaluation_checkpoint_generations: Dict[str, int] = {}
        # One acquisition per key per process, shared by the lifecycle
        # staging path and the checkpoint flush thread: without it
        # both could acquire (two generations) and fence each other.
        self._evaluation_checkpoint_generation_lock = threading.Lock()
        self._evaluation_checkpoint_outcomes: Dict[str, str] = {}
        self._evaluation_checkpoint_blocked: set = set()
        # Per-key result writer overrides: callable(session, start,
        # end) -> (count, fingerprint).  Production registers the
        # real writer by default (_write_evaluation_results): it
        # links the actual per-transition result rows staged inside
        # lifecycle transactions and deposits the evaluated action
        # row for intervals with no transition, all in the checkpoint
        # transaction, so the periodic flush moves the marker with no
        # test injection and metadata alone never moves it.
        self._evaluation_checkpoint_result_writers: Dict[str, Any] = {}
        self._evaluation_result_buffer: Dict[str, list] = {}
        self._evaluation_checkpoint_wake = threading.Event()
        self._evaluation_checkpoint_thread: Optional[threading.Thread] = None
        # Serializes checkpoint-thread creation against stop()
        # setting _stopping: without it two concurrent schedulers
        # can each create a thread (one overwritten, unjoinable,
        # committing leases forever) and a scheduler that passed
        # its _stopping check can create one after stop() joined
        # and returned -- its commit() then races the caller's
        # session/engine teardown close().
        self._evaluation_checkpoint_thread_lock = threading.Lock()
        # Worker lease/fencing ownership (architecture audit 4.5),
        # wired live: each symbol worker acquires its path lease
        # before evaluating, the checkpoint thread renews held
        # leases, fencing is verified inside the lifecycle result
        # transaction and before every checkpoint advance, and
        # stop() releases every lease.  The owner id is unique to
        # this process instance, so a second process can never
        # steal a live symbol and a paused old owner is fenced
        # whole.  Grants are keyed by symbol key; a lease failure
        # blocks only that symbol, never the others.
        self._worker_lease_owner_id: str = f"alert:{self._instance_id}"
        self._worker_lease_grants: Dict[str, Any] = {}
        self._worker_lease_blocked_until: Dict[str, float] = {}
        # Set only by start()'s live runner, before the streamer it
        # built starts: ownership wiring is a fact of the live
        # process, never inferred from a streamer object a caller
        # assigned by hand (unit stubs carrying a real PriceStreamer
        # must not reach for the default database or be fenced by a
        # lease another test/process holds).
        self._worker_lease_live_started: bool = False
        # Last acquisition/renewal monotonic per key: the flush
        # thread wakes per evaluated interval, but renewal is due
        # only on the renew interval -- never one lease write and
        # commit per tick.
        self._worker_lease_renewed_mono: Dict[str, float] = {}
        # Sequenced ticks dropped while another owner held the
        # lease (or this grant was revoked): key -> [earliest,
        # latest] agg interval.  Acquisition after the drop gates
        # live ticks and requests resync from the earliest dropped
        # id, so the interval is re-simulated in order instead of
        # being silently lost behind the next live price.
        self._worker_lease_dropped: Dict[str, list] = {}
        self._worker_lease_resync_pending: Dict[str, list] = {}
        # Generations whose renewal failed (CAS refusal or a
        # transient DB error): revoked at once and never adopted
        # back, so no tick evaluates or writes under a generation
        # whose renewal did not land.  Only a fresh acquisition at
        # a higher generation (after expiry/release) clears it.
        self._worker_lease_revoked_generations: Dict[str, int] = {}
        self._checkpoint_flushed_frontier: Dict[str, int] = {}
        # Architecture phase 4 live wiring: the crossed-level index
        # selects which triggers a live tick range touches; the
        # existing evaluation loop below remains the one decision
        # writer.  State is (re)built only at the existing trigger
        # index mutation points (rebuild swap, add, remove, committed
        # stop patch) -- no second registry of record.
        self._crossed_lock = threading.Lock()
        self._crossed_index = CrossedLevelIndex()
        self._crossed_always: Dict[str, set] = {}
        self._crossed_known: set = set()
        self._crossed_last: Dict[str, Any] = {}
        # Selective recovery (owner decision 2027-01-01): the gap
        # sink is wired into the streamer before it starts and
        # run_pending is scheduled single-flight with real
        # providers below.  Evaluation stays behind
        # SELECTIVE_RECOVERY_EVALUATION_ENABLED (default OFF): the
        # sink records owner-only gaps, the freeze is not lifted
        # by wiring, and run_pending fetches/evaluates nothing
        # while the flag is off.
        self._selective_recovery: Optional[SelectiveRecoveryService] = None
        self._selective_recovery_lock = threading.Lock()
        self._selective_recovery_running = False
        self._selective_recovery_dirty = False
        self._selective_recovery_last_reports: list = []

    # ── Health surface (B3 / F-11) ────────────────────────────────────────
    def is_running(self) -> bool:
        """True while the background monitoring thread is alive."""
        return self._bg_thread is not None and self._bg_thread.is_alive()

    def _on_critical_task_done(self, task: "asyncio.Task") -> None:
        """B3b: stop the bg loop when a critical task dies unexpectedly.

        Runs inside the bg loop as a task done-callback. Cancellation is
        normal shutdown; an exception means monitoring is silently dead, so
        stop the loop: the thread exits and is_running()//ready go red.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "AlertService: critical task %s died (%s).",
                task.get_name(),
                type(exc).__name__,
            )
            self._guard_stopped_at = time.monotonic()
            self._loop_heartbeat_mono = None
            loop = self._bg_loop
            if loop is not None and loop.is_running() and not hasattr(loop, "create_task"):
                loop.stop()
            elif loop is not None and loop.is_running():
                # Fatal exit drains owned tasks (heartbeat included)
                # before loop teardown, exactly like a normal stop.
                owned = [t for t in (getattr(self, "_heartbeat_task", None),
                                     getattr(self, "_price_cache_task", None),
                                     getattr(self, "_index_sync_task", None),
                                     *getattr(self, "_symbol_workers", {}).values())
                         if t is not None and t is not task]
                async def _fatal_shutdown():
                    for owned_task in owned:
                        owned_task.cancel()
                    if owned:
                        await asyncio.gather(*owned, return_exceptions=True)
                    loop.stop()
                loop.create_task(_fatal_shutdown())

    def _sample_loop_thread(self, samples: int = 40, interval_s: float = 0.025) -> str:
        """Diagnostic only (runs in the watchdog thread, about 1s, only while price_queue is backed up): where the
        alert loop thread spends its time. Returns the top innermost frames by sample count; changes no behavior."""
        thread = getattr(self, "_bg_thread", None)
        ident = getattr(thread, "ident", None)
        if ident is None:
            return ""
        import sys
        counts: Dict[str, int] = {}
        for _ in range(samples):
            frame = sys._current_frames().get(ident)
            if frame is not None:
                code = frame.f_code
                key = f"{code.co_filename.rsplit('/', 1)[-1]}:{frame.f_lineno}:{code.co_name}"
                counts[key] = counts.get(key, 0) + 1
            time.sleep(interval_s)
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:4]
        return f"loop_hot={top} "

    def _trigger_index_counts(self) -> str:
        """Diagnostic, counts only (no symbols, prices, users): shape of the trigger index vs the streamer subscriptions.
        Reads a list(keys) snapshot WITHOUT _triggers_lock (watchdog thread); logs only the exception type on failure."""
        try:
            keys = list(self.active_triggers.keys())
            per_market: Dict[str, int] = {}
            for k in keys:
                m = k.split(":", 1)[1] if ":" in k else "?"
                per_market[m] = per_market.get(m, 0) + 1
            streamer = getattr(self, "streamer", None)
            subscribed = set(getattr(streamer, "_subscribed_symbols", None) or [])
            with_fut = sum(1 for sym in subscribed if f"{sym}:Futures" in self.active_triggers)
            same_ref = getattr(streamer, "active_triggers_ref", None) is self.active_triggers
            n_trig = sum(len(v) for v in list(self.active_triggers.values()))
            return (f"TriggerIndex: keys={len(keys)} triggers={n_trig} keys_by_market={per_market} "
                    f"streamer_subscribed={len(subscribed)} subscribed_with_futures_trigger={with_fut} "
                    f"streamer_ref_is_current_index={same_ref}")
        except Exception as _exc:
            return f"TriggerIndex: unavailable ({type(_exc).__name__})"

    def _health_snapshot(self) -> str:
        """Diagnostic line: price_queue depth, router lag (now and max since last line), non-empty symbol queues."""
        lag = getattr(self, "_router_lag_s", None)
        lag_max = getattr(self, "_router_lag_max_s", 0.0)
        self._router_lag_max_s = 0.0
        sq = sorted(((k, q.qsize()) for k, q in list(self._symbol_queues.items()) if q.qsize()), key=lambda kv: -kv[1])[:5]
        pulled = getattr(self, "_router_pulled", 0)
        pulls = pulled - getattr(self, "_router_pulled_prev", 0)
        self._router_pulled_prev = pulled
        hot = self._sample_loop_thread() if (self.price_queue is not None and self.price_queue.qsize() > 1000) else ""
        idx = ""
        _now = time.monotonic()
        if _now - getattr(self, "_trigger_index_logged_at", -1e9) >= 3600:
            self._trigger_index_logged_at = _now
            idx = self._trigger_index_counts() + " | "
        return (f"AlertHealth: {idx}pulls_last_interval={pulls} {hot}price_queue={self.price_queue.qsize() if self.price_queue else None}/{ROUTER_QUEUE_SIZE} "
                f"router_lag_s={None if lag is None else round(lag, 1)} router_lag_max_s={round(lag_max, 1)} "
                f"since_last_pull_s={None if getattr(self, '_last_pull_at', None) is None else round(time.monotonic() - self._last_pull_at, 1)} "
                f"symbol_queues={dict(sq)} degraded={sorted(self._degraded_symbols)}")

    @staticmethod
    def _scope_of_key(key: str) -> str:
        """Stream-state scope of a 'SYMBOL:Market' key. Futures keeps the plain symbol (unchanged behaviour);
        any other market is scoped to the full key, so a Futures tick, gap or control never touches a Spot
        symbol of the same name (and the reverse)."""
        sym, _, market = str(key).partition(":")
        return sym if market in ("", "Futures") else f"{sym}:{market}"

    @staticmethod
    def _scope(symbol: str, market: Any) -> str:
        return symbol if market in (None, "", "Futures") else f"{symbol}:{market}"

    def active_trigger_count(self, market: Optional[str] = None) -> int:
        """Number of triggers in the in-memory index (lock-free snapshot, for /ready)."""
        if market is not None:
            return sum(len(v) for k, v in list(self.active_triggers.items()) if (k.partition(":")[2] or "Futures") == market)
        return sum(len(v) for v in list(self.active_triggers.values()))

    def _index_coverage_current_locked(self, now) -> bool:
        return (self._index_generation > 0 and self._index_built_at is not None
                and self._index_failed_read_ticket <= self._index_applied_read_ticket
                and now - self._index_built_at <= _INDEX_COVERAGE_TTL_SECONDS)

    def scalar_spot_trigger_count(self) -> int | None:
        """Count indexed scalar Spot recommendations, not plans, paper rows, or user copies."""
        with self._diag_lock:
            if not self._index_coverage_current_locked(time.monotonic()):
                return None  # retain last-known rows in the index, never count them as current readiness
            return sum(
                t.get("item_type") == "recommendation" and t.get("native_order_kind") is None
                for key, triggers in self.active_triggers.items() if key.endswith(":Spot")
                for t in triggers
            )

    @staticmethod
    def _spot_cutover_cohort(trigger):
        """Classify only the shared worker's Spot inputs, never the separate paper owner."""
        from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision

        if trigger.get('market') != 'Spot':
            return None
        if trigger.get('item_type') == 'user_trade':
            return 'WATCH' if trigger.get('tracking_kind') == 'WATCH' else 'PERSONAL_USER_TRADE'
        if (trigger.get('item_type') != 'recommendation'
                or is_native_spot_paper_revision(trigger.get('native_acceptance_revision'))):
            return None
        kind = trigger.get('native_order_kind')
        return 'SCALAR_RECOMMENDATION' if kind is None else ('PLAN' if kind == 'PLAN' else 'NATIVE_RECOMMENDATION')

    @classmethod
    def _spot_cutover_held(cls, trigger, cutoff, now):
        if cls._spot_cutover_cohort(trigger) is None:
            return False
        # A pre-cutover record may have crossed while this stream was absent.
        # Unknown/future boundaries fail closed; do not pick a new time on restart.
        if cutoff is None or cutoff > now:
            return True
        created = trigger.get('created_at')
        if not isinstance(created, datetime):
            return True
        if created.utcoffset() is None:
            created = created.replace(tzinfo=timezone.utc)  # DB UTC timestamp, SQLite drops tz metadata
        return created < cutoff

    def _spot_cutover_held_count(self, *, scalar_only):
        if not spot_feed_enabled():
            return 0
        cutoff, now = scalar_spot_cutover_utc(), datetime.now(timezone.utc)
        with self._diag_lock:
            if not self._index_coverage_current_locked(time.monotonic()):
                return None
            held = [t for key, rows in self.active_triggers.items() if key.endswith(':Spot') for t in rows
                    if self._spot_cutover_held(t, cutoff, now)
                    and (self._spot_cutover_cohort(t) == 'SCALAR_RECOMMENDATION') == scalar_only]
            if scalar_only:
                pending = getattr(self.active_triggers, 'pending_administrative_notice_ids', frozenset())
                return len(held) + len(pending.difference(t['id'] for t in held))
            return len(held)

    def scalar_spot_reconciliation_held_count(self) -> int | None:
        return self._spot_cutover_held_count(scalar_only=True)

    def other_spot_cutover_held_count(self) -> int | None:
        return self._spot_cutover_held_count(scalar_only=False)

    def other_spot_trigger_count(self) -> int | None:
        """Count separately owned Spot inputs that can use this shared stream."""
        with self._diag_lock:
            if not self._index_coverage_current_locked(time.monotonic()):
                return None
            return sum(
                cohort not in (None, 'SCALAR_RECOMMENDATION') and (cohort != 'PLAN' or bool(row.get('plan_scope')))
                for key, rows in self.active_triggers.items() if key.endswith(':Spot') for row in rows
                for cohort in [self._spot_cutover_cohort(row)]
            )

    def spot_cutover_inventory(self):
        """Private roster from a fresh index, or None when completeness can't be verified.

        Cap symbol-key work and total Spot rows before inspecting or projecting a
        single row. Sort the bounded copy after releasing the live diagnostic lock.
        """
        with self._diag_lock:
            if not self._index_coverage_current_locked(time.monotonic()):
                return None
            index = self.active_triggers
            if len(index) > 64:
                return None
            buckets = [bucket for key, bucket in index.items() if key.endswith(':Spot')]
            if sum(len(bucket) for bucket in buckets) > 256:
                return None
            generation = self._index_generation
            rows = []
            for triggers in buckets:
                for row in triggers:
                    cohort = self._spot_cutover_cohort(row)
                    if cohort is None:
                        continue
                    state = row.get('status')
                    row_kind = row.get('native_order_kind') or row.get('order_type')
                    kind = ('LIVE_PLAN' if row.get('plan_scope') else 'UNAVAILABLE_PLAN_SCOPE') if cohort == 'PLAN' else (
                        str(getattr(row_kind, 'value', row_kind)))
                    rows.append({'cohort': cohort, 'id': row['id'], 'market': 'Spot',
                                 'status': str(getattr(state, 'value', state)), 'kind': kind})
        return generation, sorted(rows, key=lambda row: (row['cohort'], row['id']))

    def monitoring_health(self) -> dict:
        """One governing health source, separate evidence, stable
        episode identity from the source: stream freshness from routed
        ticks; guard liveness from the loop's own heartbeat task —
        never thread existence, never tick silence.  No first tick is
        unknown, named as such."""
        now = time.monotonic()
        started = getattr(self, "_started_mono", None)
        uptime = (now - started) if started else None
        last_tick = getattr(self, "_last_tick_at", None)
        # Idle is a proven state, not an outage: a current index with
        # zero triggers subscribes to no symbol, so no tick can arrive
        # (clean database / every recommendation closed).  Stale or
        # unbuilt coverage never reads idle — it stays unknown below.
        # Fail closed on any unapplied index work: a pending read ticket
        # (issued, not yet applied), a scheduled-but-unfinished rebuild,
        # or a missed rebuild may all be carrying a just-committed
        # trigger the current snapshot does not show, so silence inside
        # the coverage TTL must not be classified idle until they settle.
        idle = False
        try:
            with self._diag_lock:
                idle = (self._index_coverage_current_locked(now)
                        and self._index_read_ticket <= self._index_applied_read_ticket
                        and not self._rebuild_missed
                        and self._rebuild_pending == 0
                        and not any(self.active_triggers.values()))
                generation = self._index_generation
        except Exception:
            idle, generation = False, 0
        if idle:
            stream_state, stream_age = "idle_no_symbols", None
            stream_episode = f"idle:{generation}"
        elif last_tick is None:
            stream_state, stream_age = "unknown_no_tick", uptime
            stream_episode = f"no-tick:{started}" if started else "no-tick:absent"
        else:
            stream_state, stream_age = "known", now - last_tick
            stream_episode = f"tick:{last_tick:.6f}"
        heartbeat = getattr(self, "_loop_heartbeat_mono", None)
        thread = getattr(self, "_bg_thread", None)
        if getattr(self, "_stopping", False) or (started is not None and thread is not None and not thread.is_alive()):
            stopped_at = getattr(self, "_guard_stopped_at", None)
            return {"price_stream_age_seconds": stream_age,
                    "price_stream_state": stream_state,
                    "price_stream_episode_id": stream_episode,
                    "guard_age_seconds": (now - stopped_at) if stopped_at else uptime,
                    "guard_state": "stopped",
                    "guard_episode_id": f"guard:stopped:{stopped_at or started}",
                    "uptime_seconds": uptime}
        loop = getattr(self, "_bg_loop", None)
        routing = getattr(self, "_routing_task", None)
        if started is None:
            guard_state, guard_age, guard_episode = "unknown", None, "guard:not-started"
        elif heartbeat is not None and now - heartbeat <= 30:
            guard_state, guard_age = "running", now - heartbeat
            guard_episode = f"guard:running:{started:.6f}"
        elif heartbeat is not None:
            guard_state, guard_age = "stopped", now - heartbeat
            guard_episode = f"guard:heartbeat:{heartbeat:.6f}"
        elif (thread is not None and thread.is_alive()
              and (loop is None or loop.is_running())
              and routing is not None and not routing.done()):
            # Loop up but heartbeat task has not beaten yet: unknown
            # until it does, bounded by uptime.
            guard_state, guard_age = "unknown", uptime
            guard_episode = f"guard:no-heartbeat:{started:.6f}"
        else:
            stopped_at = getattr(self, "_guard_stopped_at", None)
            guard_state = "stopped"
            guard_age = (now - stopped_at) if stopped_at else uptime
            guard_episode = f"guard:stopped:{stopped_at or started}"
        return {"price_stream_age_seconds": stream_age,
                "price_stream_state": stream_state,
                "price_stream_episode_id": stream_episode,
                "guard_age_seconds": guard_age,
                "guard_state": guard_state,
                "guard_episode_id": guard_episode,
                "uptime_seconds": uptime}

    def last_tick_age_seconds(self) -> Optional[float]:
        """Seconds since the last routed price tick; None if no tick yet."""
        if self._last_tick_at is None:
            return None
        return time.monotonic() - self._last_tick_at

    def _held_map(self) -> Dict[Any, Dict[str, Any]]:
        held = self.__dict__.get("_evidence_gap_held")
        if not isinstance(held, dict):
            # Instances built without __init__ (tests) and any legacy
            # set shape normalize to the record map.
            normalized = {}
            for entry in held or ():
                if isinstance(entry, tuple) and len(entry) == 3:
                    k, item_type, tid = entry
                    normalized[(k, item_type, tid)] = {
                        "key": k, "item_type": item_type, "id": tid}
                elif isinstance(entry, tuple) and len(entry) == 2:
                    k, tid = entry
                    normalized[(k, "recommendation", tid)] = {
                        "key": k, "item_type": "recommendation", "id": tid}
            self.__dict__["_evidence_gap_held"] = normalized
            return normalized
        return held

    def evidence_gap_held(self) -> list:
        """Triggers held after a declared evidence gap (no invented result)."""
        return sorted({f"{k}#{tid}" for k, _t, tid in self._held_map()})

    def evidence_gap_hold_records(self) -> list:
        """Owner-only hold records (reason/window), copied."""
        return [dict(r) for _k, r in sorted(self._held_map().items(),
                                            key=lambda kv: str(kv[0]))]

    def _is_evidence_held(self, key: str, trigger: Dict[str, Any]) -> bool:
        return (key, trigger.get("item_type"), trigger.get("id")) in self._held_map()

    def _hold_evidence_gap(self, records) -> list:
        """Add holds to the in-process mirror; returns changed records.

        A second gap on an already-held identity merges by union
        (reviewer HOLD 2026-12-30 10:44, blocker 1): the marker
        extends to cover both periods and the merged record is
        returned so the caller persists it -- clearing then requires
        re-simulating the union, never only the first period."""
        from capitalguard.infrastructure.observability.feed_evidence import (
            merge_hold)
        held = self._held_map()
        changed = []
        for record in records or ():
            identity = (record.get("key"), record.get("item_type"),
                        record.get("id"))
            if not (identity[0] and identity[1]
                    and type(identity[2]) is int):
                continue
            existing = held.get(identity)
            if existing is None:
                # A new hold episode for this identity: cover from a
                # previous episode's durable write no longer applies
                # (that hold was cleared and removed durably), and a
                # write still in flight from that episode is stale.
                self.__dict__.get(
                    "_hold_persist_saved", {}).pop(identity, None)
                generations = self.__dict__.setdefault(
                    "_hold_episode_generation", {})
                generations[identity] = generations.get(identity, 0) + 1
                self._bump_hold_version(identity)
                held[identity] = dict(record)
                changed.append(dict(record))
            else:
                merged = merge_hold(existing, dict(record))
                if merged != existing:
                    # An extension merges into the same episode (no
                    # generation bump), so every in-flight snapshot
                    # of this hold is versioned: a clear or cleanup
                    # that captured the narrower record must see
                    # the change after its durable operation lands
                    # (reviewer HOLD 19026).
                    self._bump_hold_version(identity)
                    held[identity] = merged
                    changed.append(dict(merged))
        return changed

    @staticmethod
    def _persist_holds_sync(records) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            add_holds, clear_hold_write_debt)
        with session_scope() as session:
            add_holds(session, records)
            # A landed hold settles its shutdown debt in the same
            # transaction: debt and hold never disagree on crash.
            clear_hold_write_debt(session, [
                AlertService._hold_identity(r) for r in records or ()])

    @staticmethod
    def _remove_holds_sync(identities) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            clear_hold_write_debt, remove_holds)
        with session_scope() as session:
            remove_holds(session, identities)
            clear_hold_write_debt(session, identities)

    @staticmethod
    def _replace_holds_sync(records) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            clear_hold_write_debt, replace_holds)
        with session_scope() as session:
            replace_holds(session, records)
            clear_hold_write_debt(session, [
                AlertService._hold_identity(r) for r in records or ()])

    @staticmethod
    def _persist_hold_debt_sync(entry) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            record_hold_write_debt)
        with session_scope() as session:
            record_hold_write_debt(session, [entry])

    def _hold_debt_persist_params(self):
        """Validated (per-attempt timeout, attempts) for the
        settlement-debt write, shared by the write itself and by
        stop()'s join reserve so the two can never drift apart."""
        try:
            timeout = float(self.__dict__.get(
                "_hold_debt_persist_timeout_seconds", 2.0))
        except (TypeError, ValueError):
            timeout = 2.0
        if not timeout > 0:
            timeout = 2.0
        attempts = self.__dict__.get(
            "_hold_debt_persist_attempts", 3)
        attempts = attempts if type(attempts) is int \
            and attempts > 0 else 3
        return timeout, attempts

    def _hold_debt_persist_budget_seconds(self) -> float:
        """Declared deadline of one settlement-debt write: the
        per-attempt wait slices, the retry sleeps between
        confirmed failures, plus one final per-attempt window.
        A single pending worker is tracked to this deadline with
        no duplicate spawned beside it; still active there, its
        state is unknown, not a confirmed failure.
        Defaults: 3x2s + 0.25s + 0.5s + 2s = 8.75s."""
        timeout, attempts = self._hold_debt_persist_params()
        sleeps = sum(0.25 * attempt
                     for attempt in range(1, attempts))
        return attempts * timeout + sleeps + timeout

    def _stop_join_timeout_seconds(self, drain_budget,
                                   settlements=1) -> float:
        """Outer join reserve for stop(): the drain budget, then
        the full debt-write limit per settlement that may still
        run after the drain expires, the 1s cancel grace, and
        5s for the loop thread to exit. Joining for only
        drain+5 returned before a 6.75s+ debt rewrite starting
        at drain expiry could land."""
        try:
            count = max(1, int(settlements))
        except (TypeError, ValueError):
            count = 1
        return (float(drain_budget)
                + count * self._hold_debt_persist_budget_seconds()
                + 1.0 + 5.0)

    async def _add_holds_durable(self, records) -> None:
        store = self.__dict__.get("_evidence_hold_store")
        if store is not None:
            await store(records)
        else:
            await asyncio.to_thread(self._persist_holds_sync, records)

    async def _remove_holds_durable(self, identities) -> None:
        store = self.__dict__.get("_evidence_hold_remove_store")
        if store is not None:
            await store(identities)
        else:
            await asyncio.to_thread(
                self._remove_holds_sync, identities)

    async def _replace_holds_durable(self, records) -> None:
        store = self.__dict__.get("_evidence_hold_replace_store")
        if store is not None:
            await store(records)
        else:
            await asyncio.to_thread(self._replace_holds_sync, records)

    @staticmethod
    def _hold_identity(record):
        return (record.get("key"), record.get("item_type"),
                record.get("id"))

    def _hold_generation(self, identity) -> int:
        return self.__dict__.get(
            "_hold_episode_generation", {}).get(identity, 0)

    def _hold_version(self, identity) -> int:
        return self.__dict__.get("_hold_versions", {}).get(identity, 0)

    def _bump_hold_version(self, identity) -> None:
        versions = self.__dict__.setdefault("_hold_versions", {})
        versions[identity] = versions.get(identity, 0) + 1

    @staticmethod
    def _hold_extends_beyond(snapshot, current) -> bool:
        """True when ``current`` declares a period bound outside
        ``snapshot`` (earlier start or later end, incl. a bound
        the snapshot lacks). Declared-at metadata is not a period
        bound and never blocks a clear by itself."""
        if snapshot is None or current is None:
            return current is not None
        for field in ("watermark_agg_id", "window_start_ms",
                      "replay_from_ms"):
            value = current.get(field)
            if type(value) is int and (
                    type(snapshot.get(field)) is not int
                    or value < snapshot[field]):
                return True
        for field in ("observed_head_agg_id", "window_end_ms",
                      "cancel_stamp_ms"):
            value = current.get(field)
            if type(value) is int and (
                    type(snapshot.get(field)) is not int
                    or value > snapshot[field]):
                return True
        return False

    @classmethod
    def _hold_record_covers(cls, cover, record) -> bool:
        """True when ``cover`` covers every bound of ``record`` for
        the same hold identity (earliest start, latest end)."""
        if cover is None or cls._hold_identity(cover) != \
                cls._hold_identity(record):
            return False
        for field in ("watermark_agg_id", "window_start_ms",
                      "declared_at_ms", "replay_from_ms"):
            value = record.get(field)
            if type(value) is int and (
                    type(cover.get(field)) is not int
                    or value < cover[field]):
                return False
        for field in ("observed_head_agg_id", "window_end_ms",
                      "cancel_stamp_ms"):
            value = record.get(field)
            if type(value) is int and (
                    type(cover.get(field)) is not int
                    or value > cover[field]):
                return False
        return True

    def _hold_covered_by_saved(self, record) -> bool:
        """True when a durable write already landed covering every
        bound of ``record`` for its identity. A persist that started
        before that write and fails after it is stale: it must not
        re-queue a retry or re-block the symbol for a hold that is
        already durable (CI 2026-12-30 12:49 duplicates)."""
        saved = self.__dict__.get("_hold_persist_saved", {}).get(
            self._hold_identity(record))
        return self._hold_record_covers(saved, record)

    def _drop_covered_hold_pending(self, cover_records=()) -> list:
        """Drop queued retries only where a landed write (or a
        cleared hold snapshot) actually covers the queued bounds.

        Reviewer HOLD 19022: identity alone is not coverage -- a
        queued extension (10,20] must survive the success of an
        earlier write for (10,12] and stay queued until it is
        itself durably saved. Returns the remaining queue."""
        pending = self.__dict__.get("_hold_persist_pending") or []
        remaining = [
            queued for queued in pending
            if not self._hold_covered_by_saved(queued)
            and not any(self._hold_record_covers(cover, queued)
                        for cover in cover_records or ())]
        self.__dict__["_hold_persist_pending"] = remaining
        return remaining

    def _hold_persist_debt(self, scope) -> list:
        """Queued hold writes on ``scope`` not yet covered durably."""
        return [queued for queued in
                self.__dict__.get("_hold_persist_pending") or ()
                if queued.get("key")
                and self._scope_of_key(queued["key"]) == scope
                and not self._hold_covered_by_saved(queued)]

    def _hold_cleanup_debt(self, scope) -> bool:
        """Stale-write cleanup still owed on ``scope``: a durable
        row a pre-clear write resurrected (or widened) has not yet
        been removed/replaced, so the scope stays blocked."""
        return any(self._scope_of_key(identity[0]) == scope
                   for identity in
                   self.__dict__.get("_hold_cleanup_pending") or ())

    def _reconcile_hold_persist_blocked(self, scope) -> bool:
        """Make the blocked-scope set match queued write debt.

        A scope with uncovered queued debt (or stale-write cleanup
        still owed) stays blocked (degraded + worker gate); a
        blocked scope with no debt left is an orphan of a queue
        entry already removed and must not refuse the gate lift
        forever (CI 19023: queue empty, hold cleared, worker
        still degraded). Returns True on debt."""
        self._drop_covered_hold_pending()
        blocked = self.__dict__.setdefault(
            "_hold_persist_blocked_symbols", set())
        if self._hold_persist_debt(scope) \
                or self._hold_cleanup_debt(scope):
            blocked.add(scope)
            self._degraded_symbols.add(scope)
            for worker_key in list(self._symbol_queues):
                if self._scope_of_key(worker_key) == scope:
                    self._worker_degraded.add(worker_key)
            return True
        blocked.discard(scope)
        return False

    def _note_holds_saved(self, records) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            merge_hold)
        saved = self.__dict__.setdefault("_hold_persist_saved", {})
        for record in records or ():
            identity = self._hold_identity(record)
            prior = saved.get(identity)
            saved[identity] = merge_hold(prior, dict(record)) \
                if prior is not None else dict(record)

    def _hold_generations(self, records) -> dict:
        return {self._hold_identity(r): self._hold_generation(
            self._hold_identity(r)) for r in records or ()}

    def _partition_hold_write(self, records, generations):
        """Split a landed write into current vs stale records.

        The episode generation is the marker: clearing bumps it
        and a successor declaration bumps it again, so a write
        whose generation still matches belongs to the standing
        episode (or to a direct persist never merged into the
        mirror, whose failure must still block). A generation
        mismatch means the episode ended while the write was in
        flight -- its durable merge already committed, so it
        needs cleanup, not queue/gate movement for the standing
        episode."""
        current, stale = [], []
        for record in records or ():
            identity = self._hold_identity(record)
            if self._hold_generation(identity) \
                    == generations.get(identity):
                current.append(record)
            else:
                stale.append(record)
        return current, stale

    def _start_hold_store_write(self, records):
        """Start a tracked durable hold write.

        In-flight identities are visible from write start, not
        only from failure: held replay must never clear a hold
        whose write outcome is not yet known (CI 19027 -- replay
        scheduled while the write was in flight cleared the hold
        before the failure block landed)."""
        records = [dict(r) for r in records or ()]
        inflight = self.__dict__.setdefault(
            "_hold_persist_inflight", {})
        identities = [self._hold_identity(r) for r in records]
        for identity in identities:
            inflight[identity] = inflight.get(identity, 0) + 1
        task = asyncio.ensure_future(self._add_holds_durable(records))
        # Registered from start until it lands: the awaiting
        # caller shields this task, so caller cancellation or
        # timeout must not orphan it outside stop()'s drain.
        registry = self.__dict__.setdefault(
            "_hold_store_write_tasks", set())
        registry.add(task)
        self.__dict__.setdefault(
            "_hold_store_write_records", {})[task] = records

        def _done(_task, _identities=identities):
            self.__dict__.get(
                "_hold_store_write_tasks", set()).discard(_task)
            self.__dict__.get(
                "_hold_store_write_records", {}).pop(_task, None)
            counts = self.__dict__.get("_hold_persist_inflight", {})
            for identity in _identities:
                if counts.get(identity, 0) <= 1:
                    counts.pop(identity, None)
                else:
                    counts[identity] -= 1
        task.add_done_callback(_done)
        return task

    def _hold_write_inflight_for_key(self, key) -> bool:
        return any(identity[0] == key for identity in
                   self.__dict__.get("_hold_persist_inflight") or ())

    async def _await_hold_store_write(self, task, records,
                                      generations) -> None:
        """Await a tracked write with the persist timeout.

        A timed-out (or caller-cancelled) write may still commit
        in its thread: its late landing is reconciled by callback
        instead of being forgotten, so it can neither resurrect a
        cleared hold's row nor leave a standing hold's gate shut
        after it actually saved."""
        timeout = self.__dict__.get(
            "_hold_persist_timeout_seconds", 10.0)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            def _late(done_task):
                if done_task.cancelled() \
                        or done_task.exception() is not None:
                    return
                late = asyncio.ensure_future(
                    self._reconcile_late_hold_write(
                        records, generations))
                pending = self.__dict__.setdefault(
                    "_hold_late_write_tasks", set())
                pending.add(late)
                late.add_done_callback(pending.discard)
            task.add_done_callback(_late)
            raise

    async def _reconcile_late_hold_write(self, records,
                                         generations) -> None:
        current, stale = self._partition_hold_write(
            records, generations)
        if stale:
            await self._cleanup_stale_hold_writes(stale)
        if current:
            try:
                await self._apply_hold_write_success(current)
            except Exception as _exc:
                _log_swallowed(log, "alert_service:late_hold_write",
                               _exc, level=logging.WARNING)
                saved = self.__dict__.get("_hold_persist_saved", {})
                for record in current:
                    saved.pop(self._hold_identity(record), None)
                self._block_hold_symbols(current)
                self._schedule_hold_persist_retry(current)

    async def _apply_hold_write_success(self, current) -> None:
        """Queue/gate movement for a landed current write: drop
        queued retries only where covered (reviewer HOLD 19022),
        then unblock and schedule ordered replay."""
        self._note_holds_saved(current)
        # A landed gap hold is the durable disposition the frontier
        # was waiting for (HOLD 19073): settle its connected bounds
        # now, including when this write is the retry of a failed
        # first attempt whose control the workers already consumed.
        for record in current or ():
            if record.get("reason") in ("EVIDENCE_MISSING",
                                        "LEGACY_EVIDENCE_GAP") \
                    and record.get("key"):
                self._note_gap_declared(
                    record["key"],
                    record.get("observed_head_agg_id"),
                    record.get("watermark_agg_id"), persisted=True)
        self._drop_covered_hold_pending(current)
        # Landed records leave the in-memory settlement debt too
        # (the durable row was cleared in the write's transaction).
        landed = {self._hold_identity(r) for r in current or ()}
        if landed and self.__dict__.get("_stop_unsettled_hold_writes"):
            kept = []
            for entry in self.__dict__["_stop_unsettled_hold_writes"]:
                records = [r for r in entry.get("records") or ()
                           if self._hold_identity(r) not in landed]
                if records:
                    kept.append({**entry, "records": records,
                                 "identities": [
                                     self._hold_identity(r)
                                     for r in records]})
            self.__dict__["_stop_unsettled_hold_writes"] = kept
        for scope in {self._scope_of_key(r["key"])
                      for r in current if r.get("key")}:
            self._reconcile_hold_persist_blocked(scope)
        await self._unblock_hold_symbols(current)
        self._schedule_held_replay(current)

    def _request_hold_cleanup(self, identity):
        """Register stale-write cleanup owed for one identity and
        return its single owner task (created if needed)."""
        pending = self.__dict__.setdefault(
            "_hold_cleanup_pending", set())
        pending.add(identity)
        seqs = self.__dict__.setdefault("_hold_cleanup_seq", {})
        seqs[identity] = seqs.get(identity, 0) + 1
        # Block the scope at once: cleanup debt is gate debt.
        self._reconcile_hold_persist_blocked(
            self._scope_of_key(identity[0]))
        tasks = self.__dict__.setdefault("_hold_cleanup_tasks", {})
        task = tasks.get(identity)
        if task is None or task.done():
            task = asyncio.ensure_future(
                self._hold_cleanup_owner(identity))
            tasks[identity] = task
        return task

    async def _cleanup_stale_hold_writes(self, stale_records) -> None:
        """Compensate stale writes that already committed.

        The generation check after commit cannot unwrite the row
        (reviewer HOLD 19026): a cleared identity's row is
        removed, a successor episode's row is replaced with the
        standing hold exactly. One owner per identity retries
        until the durable state is stable; the caller waits only
        up to the persist timeout, after which the owner keeps
        owning the cleanup with the scope blocked."""
        identities = []
        for record in stale_records or ():
            identity = self._hold_identity(record)
            if identity[0] and identity not in identities:
                identities.append(identity)
        if not identities:
            return
        owners = [self._request_hold_cleanup(i) for i in identities]
        timeout = self.__dict__.get(
            "_hold_persist_timeout_seconds", 10.0)
        try:
            # Shielded: the caller's timeout must never cancel the
            # cleanup owners themselves.
            await asyncio.wait_for(
                asyncio.shield(asyncio.gather(
                    *owners, return_exceptions=True)),
                timeout)
        except asyncio.TimeoutError:
            log.warning(
                "AlertService: stale hold cleanup still owed; "
                "scope stays blocked until it lands.")

    async def _hold_cleanup_owner(self, identity) -> None:
        delay = self.__dict__.get("_hold_persist_retry_seconds", 5.0)
        try:
            while not getattr(self, "_stopping", False):
                seq = self.__dict__.get(
                    "_hold_cleanup_seq", {}).get(identity, 0)
                try:
                    while True:
                        if getattr(self, "_stopping", False):
                            return
                        # Recapture per pass (HOLD 19030): a
                        # cleanup request arriving during the
                        # awaited remove/replace bumps the
                        # sequence; comparing against the value
                        # captured before the inner loop could
                        # never match again, so the owner spun
                        # rewriting forever with the scope blocked.
                        # Captured at pass start, the second
                        # request is owned by exactly one more
                        # pass, then this finishes.
                        seq = self.__dict__.get(
                            "_hold_cleanup_seq", {}).get(identity, 0)
                        held = self._held_map()
                        current = held.get(identity)
                        state = (self._hold_generation(identity),
                                 self._hold_version(identity),
                                 dict(current)
                                 if current is not None else None)
                        if current is None:
                            await self._remove_holds_durable(
                                [identity])
                            self.__dict__.get(
                                "_hold_persist_saved", {}).pop(
                                    identity, None)
                        else:
                            await self._replace_holds_durable(
                                [dict(current)])
                            # Durable row is now exactly the
                            # standing snapshot: cover is exact,
                            # never a stale wider union.
                            saved = self.__dict__.setdefault(
                                "_hold_persist_saved", {})
                            saved[identity] = dict(current)
                            self._drop_covered_hold_pending(
                                [dict(current)])
                        now = self._held_map().get(identity)
                        if state == (self._hold_generation(identity),
                                     self._hold_version(identity),
                                     dict(now)
                                     if now is not None else None) \
                                and seq == self.__dict__.get(
                                    "_hold_cleanup_seq", {}).get(
                                        identity, 0):
                            break
                    # Stable: release cleanup debt, then unblock.
                    # A cleanup request arriving during the unblock
                    # bumps the sequence and is owned by the next
                    # pass of this same owner, never dropped.
                    self.__dict__.get(
                        "_hold_cleanup_pending", set()).discard(
                            identity)
                    current = self._held_map().get(identity)
                    record = dict(current) if current is not None else {
                        "key": identity[0], "item_type": identity[1],
                        "id": identity[2]}
                    await self._unblock_hold_symbols([record])
                    self._maybe_lift_symbol_gate(
                        self._scope_of_key(identity[0]))
                    if seq == self.__dict__.get(
                            "_hold_cleanup_seq", {}).get(identity, 0) \
                            and identity not in self.__dict__.get(
                                "_hold_cleanup_pending", ()):
                        return
                except asyncio.CancelledError:
                    raise
                except Exception as _exc:
                    _log_swallowed(log, "alert_service:hold_cleanup",
                                   _exc, level=logging.WARNING)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 300.0)
        finally:
            tasks = self.__dict__.get("_hold_cleanup_tasks", {})
            if tasks.get(identity) is asyncio.current_task():
                tasks.pop(identity, None)

    async def _persist_evidence_holds(self, records) -> bool:
        """Durably save holds before live evaluation resumes.

        Fail closed (blocker 3): on failure/timeout/capacity the whole
        symbol is held (worker gate) until the write succeeds, and
        the retry never gives up. Never raises."""
        if not records:
            return True
        records = [dict(r) for r in records]
        generations = self._hold_generations(records)
        wrote = False
        current = []
        try:
            task = self._start_hold_store_write(records)
            await self._await_hold_store_write(
                task, records, generations)
            wrote = True
            current, stale = self._partition_hold_write(
                records, generations)
            if stale:
                # The write committed after its episode ended:
                # remove/replace the row it left behind.
                await self._cleanup_stale_hold_writes(stale)
            if current:
                await self._apply_hold_write_success(current)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as _exc:
            # A failure that lands after a concurrent durable write
            # already covered these bounds -- or after the hold
            # episode ended -- is stale, not a new unpersisted
            # hold: never resurrect its retry or gate.
            if wrote:
                # The write landed but unblock/scheduling failed:
                # keep the old recovery (retry re-persists
                # idempotently, then unblocks) instead of claiming
                # success with the gate still shut.
                uncovered = current
                saved = self.__dict__.get("_hold_persist_saved", {})
                for record in uncovered:
                    saved.pop(self._hold_identity(record), None)
                if not uncovered:
                    return True
            else:
                landed, _stale = self._partition_hold_write(
                    records, generations)
                uncovered = [r for r in landed
                             if not self._hold_covered_by_saved(r)]
                if not uncovered:
                    return True
            log.error(
                "AlertService: evidence-gap hold persist failed (%s); "
                "symbol held until the durable write succeeds.",
                type(_exc).__name__)
            self._block_hold_symbols(uncovered)
            self._schedule_hold_persist_retry(uncovered)
            return False

    def _block_hold_symbols(self, records) -> None:
        blocked = self.__dict__.setdefault(
            "_hold_persist_blocked_symbols", set())
        for record in records or ():
            key = record.get("key")
            if not key:
                continue
            scope = self._scope_of_key(key)
            blocked.add(scope)
            self._degraded_symbols.add(scope)
            for worker_key in list(self._symbol_queues):
                if self._scope_of_key(worker_key) == scope:
                    self._worker_degraded.add(worker_key)

    async def _unblock_hold_symbols(self, records) -> None:
        blocked = self.__dict__.setdefault(
            "_hold_persist_blocked_symbols", set())
        for record in records or ():
            key = record.get("key")
            if not key:
                continue
            scope = self._scope_of_key(key)
            if self._reconcile_hold_persist_blocked(scope):
                # Uncovered queued debt remains on this scope (a
                # wider extension than the write that just landed):
                # the gate stays shut and dropped-tick recovery
                # waits for the write that covers the debt.
                continue
            if scope not in blocked:
                continue
            blocked.discard(scope)
            dropped = self.__dict__.setdefault(
                "_hold_blocked_dropped", {}).pop(scope, None)
            if dropped is not None:
                # Live ticks were dropped while held: hold every
                # active trigger on the symbol over that range and
                # re-simulate it in order before live resumes for them.
                extra = []
                for worker_key, triggers in list(
                        self.active_triggers.items()):
                    if self._scope_of_key(worker_key) != scope:
                        continue
                    for trigger in triggers:
                        extra.append({
                            "key": worker_key,
                            "item_type": trigger.get("item_type")
                            or "recommendation",
                            "id": trigger.get("id"),
                            "symbol": worker_key.partition(":")[0],
                            "market": worker_key.partition(":")[2]
                            or "Futures",
                            "reason": "HOLD_PERSIST_BLOCKED",
                            "watermark_agg_id": dropped[0] - 1,
                            "observed_head_agg_id": dropped[1],
                            "declared_at_ms": int(time.time() * 1000)})
                new_holds = self._hold_evidence_gap(extra)
                if new_holds:
                    await self._persist_evidence_holds(new_holds)
            # The symbol gate itself lifts only when the ordered
            # replay of the held period completes (blocker 3), via
            # _maybe_lift_symbol_gate -- not on the write alone.
            self._maybe_lift_symbol_gate(scope)

    def _maybe_lift_symbol_gate(self, scope) -> None:
        """Lift a symbol's live gate once nothing holds it: no
        unpersisted hold write, no legacy migration pending, no
        saturation drop, and no held trigger left on the scope."""
        if self._reconcile_hold_persist_blocked(scope):
            # Uncovered queued hold-write debt: never open early,
            # before the durable write lands. With no debt the
            # reconcile above already dropped any orphaned blocked
            # scope, so the lift cannot be refused forever by a
            # queue entry that no longer exists (CI 19023).
            return
        if scope in self.__dict__.get("_legacy_gap_scopes", {}):
            return
        if scope in self.__dict__.get("_boot_gap_scopes", {}):
            # Boot hole unverified: only documented verified
            # recovery lifts it (reviewer 20914).
            return
        if scope in self._saturation_pending():
            return
        if self._eval_failure_outstanding_scope(scope):
            # HOLD 19080: an unevaluated interval keeps the gate
            # shut (and degraded visible) until its re-simulation
            # covers it.
            return
        if any(self._scope_of_key(k) == scope
               for k, _t, _i in self._held_map()):
            return
        self._degraded_symbols.discard(scope)
        for worker_key in list(self._worker_degraded):
            if self._scope_of_key(worker_key) == scope:
                self._worker_degraded.discard(worker_key)

    def _queue_hold_persist_retry(self, records) -> None:
        """Queue uncovered hold records as persist debt (no task)."""
        from capitalguard.infrastructure.observability.feed_evidence import (
            merge_hold)
        pending = self.__dict__.setdefault("_hold_persist_pending", [])
        for record in records or ():
            if self._hold_covered_by_saved(record):
                continue
            identity = self._hold_identity(record)
            for index, queued in enumerate(pending):
                if self._hold_identity(queued) == identity:
                    # One queued retry per hold identity, in union
                    # form: the same hold re-declared with extra
                    # descriptive fields (router symbol/market) is
                    # the same retry, never a duplicate entry.
                    pending[index] = merge_hold(queued, dict(record))
                    break
            else:
                pending.append(dict(record))
        for scope in {self._scope_of_key(r["key"])
                      for r in records or () if r.get("key")}:
            self._reconcile_hold_persist_blocked(scope)

    async def _settle_unlanded_hold_write(self, records, reason,
                                          error=None) -> None:
        """Explicit settlement for a hold write that did not land
        during shutdown (reviewer HOLD on 51826ce3): the records
        stay queued as persist debt with their scopes blocked and
        degraded, the settlement is named in
        ``_stop_unsettled_hold_writes``/``_stop_drain_errors`` and
        logged at error level -- never counted drained and never
        swallowed. The settlement itself is persisted durably
        (bounded retry) so the next start recovers the debt instead
        of forgetting it with this process. A hard storage outage
        is named only when every started debt-write attempt has
        completed with an exception; a worker still active at the
        declared deadline is pending/unknown, never that exception.
        Records already covered durably need none."""
        uncovered = [dict(r) for r in records or ()
                     if not self._hold_covered_by_saved(r)]
        if not uncovered:
            return
        identities = [self._hold_identity(r) for r in uncovered]
        settlements = self.__dict__.setdefault(
            "_stop_unsettled_hold_writes", [])
        entry = next((s for s in settlements
                      if s.get("reason") == reason
                      and s.get("identities") == identities), None)
        if entry is None:
            from datetime import datetime, timezone
            entry = {
                "reason": reason,
                "identities": identities,
                "records": uncovered,
                "error": error,
                "settled_at": datetime.now(timezone.utc).isoformat(),
                "durable": False,
                "persist_state": "pending",
            }
            settlements.append(entry)
        errors = self.__dict__.setdefault("_stop_drain_errors", [])
        for identity in identities:
            named = "%s:%s:%s:%s" % (
                reason, identity[0], identity[1], identity[2])
            if error:
                named = "%s:%s" % (named, error)
            if named not in errors:
                errors.append(named)
        log.error(
            "AlertService: %s -- hold write did not land during "
            "shutdown (%s); records kept as persist debt with "
            "scopes blocked, not counted drained.",
            reason, error or "no error reported")
        self._block_hold_symbols(uncovered)
        self._queue_hold_persist_retry(uncovered)
        if not entry.get("durable"):
            # Bounded retry of the debt write itself (reviewer HOLD
            # 19535): a transient storage failure must not lose the
            # settlement. Retry only on a confirmed failure. A
            # worker still active at the declared deadline is
            # pending/unknown, never a confirmed hard outage
            # (reviewer HOLD on 11246df1: per-attempt timeouts named
            # TimeoutError a hard outage and stop() returned before
            # the slow sync workers landed, then they completed
            # their writes after the return). No duplicate worker
            # is spawned beside a pending one; the single worker is
            # tracked until the declared deadline, and its late
            # landing updates the owner state even after loop.stop()
            # because the sync wrapper itself marks the entry.
            # The hard-outage exception is named only when every
            # started attempt has completed with an exception: then
            # no durable record exists, durable stays False, the
            # failure is named owner-side, and restart recovery is
            # explicitly not claimed.
            store = self.__dict__.get("_evidence_hold_debt_store")
            timeout, attempts = self._hold_debt_persist_params()
            budget = self._hold_debt_persist_budget_seconds()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + budget
            last_exc = None
            attempts_started = 0
            in_flight = self.__dict__.setdefault(
                "_hold_debt_write_tasks", set())
            entry_tasks = entry.setdefault("_persist_tasks", [])
            entry["persist_state"] = "pending"

            def _mark_durable(_entry=entry):
                _entry["durable"] = True
                _entry["persist_state"] = "durable"
                for key in ("persist_failed_named",
                            "persist_unknown_named"):
                    named = _entry.pop(key, None)
                    if named and named in errors:
                        errors.remove(named)

            def _name_unknown():
                entry["persist_state"] = "unknown"
                named = ("hold_write_debt_persist_unknown:%s:"
                         "pending_worker" % reason)
                entry["persist_unknown_named"] = named
                if named not in errors:
                    errors.append(named)
                log.error(
                    "AlertService: %s -- settlement debt write "
                    "worker still active at the declared %.2fs "
                    "deadline; state is pending/unknown, not a "
                    "confirmed hard storage outage. The worker may "
                    "still land late and will then mark the debt "
                    "durable owner-side; until that confirmation "
                    "restart recovery is neither claimed nor "
                    "denied.", named, budget)

            def _landed(task, _entry=entry):
                in_flight.discard(task)
                if task.cancelled():
                    return
                if task.exception() is None:
                    _mark_durable()

            def _sync_run(snapshot):
                # Runs on the to_thread worker: marking here, not
                # only in the loop callback, keeps the owner state
                # truthful when the landing happens after
                # loop.stop() and no callback can run.
                self._persist_hold_debt_sync(snapshot)
                _mark_durable()

            pending_task = next(
                (t for t in entry_tasks if not t.done()), None)
            while not entry.get("durable"):
                if pending_task is None:
                    if attempts_started >= attempts:
                        break
                    if loop.time() >= deadline:
                        break
                    attempts_started += 1
                    entry["persist_attempts"] = attempts_started
                    entry["persist_state"] = "pending"
                    snapshot = {
                        k: v for k, v in entry.items()
                        if not k.startswith("_")}
                    if store is not None:
                        coro = store(snapshot)
                    else:
                        coro = asyncio.to_thread(_sync_run, snapshot)
                    pending_task = asyncio.ensure_future(coro)
                    in_flight.add(pending_task)
                    entry_tasks.append(pending_task)
                    pending_task.add_done_callback(_landed)
                # Track this one worker until it completes or the
                # declared deadline expires, in per-attempt wait
                # slices. A slice timeout is not a failure and
                # spawns no duplicate beside the pending worker.
                while not pending_task.done():
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(pending_task),
                            min(timeout, remaining))
                    except asyncio.TimeoutError:
                        # Slice expired; the worker itself is
                        # shielded and may still be active. Loop
                        # re-checks completion and the deadline --
                        # this timeout alone confirms nothing.
                        entry["persist_state"] = "pending"
                        continue
                    except asyncio.CancelledError:
                        if not pending_task.done():
                            _name_unknown()
                        raise
                    except Exception as _exc:
                        # Confirmed failure of this attempt; handled
                        # below from the completed task.
                        last_exc = _exc
                        break
                if not pending_task.done():
                    _name_unknown()
                    break
                if pending_task.cancelled():
                    # Cancelling the wrapper does not stop a
                    # to_thread worker; its outcome is unconfirmed.
                    _name_unknown()
                    break
                exc = pending_task.exception()
                pending_task = None
                if exc is None:
                    _mark_durable()
                    break
                last_exc = exc
                if attempts_started < attempts:
                    remaining = deadline - loop.time()
                    if remaining > 0:
                        await asyncio.sleep(min(
                            0.25 * attempts_started, remaining))
            if entry.get("durable"):
                entry["persist_state"] = "durable"
            elif entry.get("persist_state") != "unknown":
                # Every started attempt completed with an exception
                # and no worker is pending: the one confirmed
                # hard-outage exception.
                entry["persist_state"] = "failed"
                named = "hold_write_debt_persist_failed:%s:%s" % (
                    reason, type(last_exc).__name__)
                entry["persist_failed_named"] = named
                if named not in errors:
                    errors.append(named)
                log.error(
                    "AlertService: %s -- settlement debt could not "
                    "be persisted after %s confirmed failed "
                    "attempt(s) (hard storage outage exception); "
                    "it stays named in memory, owner diagnostics "
                    "and the owner face, is not counted durable, "
                    "and restart recovery is not claimed for it.",
                    named, attempts_started)

    def _kick_hold_persist_retry_if_pending(self) -> None:
        """Start the persist-retry owner when queued debt stands
        (e.g. recovered at startup, where the restore itself may
        run off-loop and cannot schedule it)."""
        if self.__dict__.get("_hold_persist_pending"):
            self._schedule_hold_persist_retry([])

    def _schedule_hold_persist_retry(self, records) -> None:
        from capitalguard.infrastructure.observability.feed_evidence import (
            merge_hold)
        self._queue_hold_persist_retry(records)
        task = self.__dict__.get("_evidence_hold_retry_task")
        if task is not None and not task.done():
            return
        base_delay = self.__dict__.get(
            "_hold_persist_retry_seconds", 5.0)
        async def _retry():
            delay = base_delay
            while not getattr(self, "_stopping", False):
                await asyncio.sleep(delay)
                if getattr(self, "_stopping", False):
                    return
                batch = list(self.__dict__.get("_hold_persist_pending") or [])
                if not batch:
                    return
                # Only holds still standing may be (re-)persisted:
                # a stale batch must never resurrect a hold cleared
                # after replay. The write is the union of the
                # standing hold and the queued entry, so queued
                # debt wider than the standing record is writable
                # and cannot loop forever writing the narrower form.
                held = self._held_map()
                current, gone = [], []
                for queued in batch:
                    identity = self._hold_identity(queued)
                    standing = held.get(identity)
                    if standing is None:
                        gone.append(queued)
                    else:
                        current.append(merge_hold(
                            dict(standing), dict(queued)))
                if gone:
                    stale = {self._hold_identity(r) for r in gone}
                    self.__dict__["_hold_persist_pending"] = [
                        r for r in
                        self.__dict__.get("_hold_persist_pending") or ()
                        if self._hold_identity(r) not in stale]
                    saved = self.__dict__.get(
                        "_hold_persist_saved", {})
                    for queued in gone:
                        saved.pop(self._hold_identity(queued), None)
                    await self._unblock_hold_symbols(gone)
                    self._schedule_held_replay(gone)
                if not current:
                    if not self.__dict__.get("_hold_persist_pending"):
                        return
                    delay = base_delay
                    continue
                batch = current
                generations = self._hold_generations(batch)
                try:
                    task = self._start_hold_store_write(batch)
                    await self._await_hold_store_write(
                        task, batch, generations)
                except asyncio.CancelledError:
                    raise
                except Exception as _exc:
                    _log_swallowed(log, "alert_service:hold_persist_retry",
                                   _exc, level=logging.WARNING)
                    if all(self._hold_generation(
                            self._hold_identity(r))
                            != generations.get(self._hold_identity(r))
                           for r in batch):
                        # The episode ended during the write; the
                        # next pass re-reads whatever debt stands.
                        delay = base_delay
                    else:
                        delay = min(delay * 2, 300.0)
                    continue
                # Drop queued retries by coverage only: an
                # extension queued while this write was in flight
                # is wider than the batch and stays queued for
                # the next pass (reviewer HOLD 19022). A batch
                # whose episode ended during the write committed
                # stale bounds: clean its row up instead of moving
                # the standing episode's gate (HOLD 19026).
                current, stale = self._partition_hold_write(
                    batch, generations)
                if stale:
                    await self._cleanup_stale_hold_writes(stale)
                if current:
                    log.warning(
                        "AlertService: evidence-gap holds persisted "
                        "on retry.")
                    await self._apply_hold_write_success(current)
                if not self.__dict__.get("_hold_persist_pending"):
                    return
                delay = base_delay
        try:
            self.__dict__["_evidence_hold_retry_task"] = \
                asyncio.ensure_future(_retry())
        except RuntimeError as _exc:
            _log_swallowed(log, "alert_service:hold_persist_retry_schedule",
                           _exc, level=logging.WARNING)

    def _stop_history_snapshot(self) -> dict:
        return {f"{it}#{iid}": [[int(st), str(stop)] for st, stop in pts
                                 if stop is not None]
                for (it, iid), pts in list(
                    (getattr(self, "_stop_edits", None) or {}).items())}

    def _restore_held_and_history(self) -> bool:
        """Restore durable holds/history before any live evaluation.

        Fail closed (reviewer HOLD 2026-12-30, blocker 3): on any read
        failure ``_holds_ready`` stays False and the caller must not
        start evaluation; corruption is never read as "no holds".
        Legacy d2e holds were memory-only and its snapshot never
        wrote them (blocker 5, 10:44): when the snapshot proves a
        declared gap but the durable store was never written, the
        gap scopes stay gated here and every active trigger on them
        is held and re-simulated from its recorded history once the
        index is built -- fail closed, never a guessed identity."""
        try:
            from capitalguard.infrastructure.observability.feed_evidence import (
                add_holds, holds_store_exists, legacy_gap_scopes,
                load_evidence, load_hold_write_debt, load_holds,
                stop_history_from_evidence)
            with session_scope() as session:
                data = load_evidence(session) or {}
                records = load_holds(session)
                # Settlement debt from a previous shutdown: holds
                # whose write never landed there. Read in the same
                # fail-closed pass -- corrupt debt closes live
                # evaluation exactly like corrupt holds.
                debt_entries = load_hold_write_debt(session)
                if not holds_store_exists(session):
                    scopes, legacy = legacy_gap_scopes(data)
                    if legacy:
                        records = add_holds(session, legacy)
                    if scopes:
                        pending = self.__dict__.setdefault(
                            "_legacy_gap_scopes", {})
                        for scope in scopes:
                            name = self._scope(scope["symbol"],
                                               scope["market"])
                            pending[name] = scope
                            self._degraded_symbols.add(name)
                        log.warning(
                            "AlertService: pre-durable declared gap on "
                            "%s with no durable holds; scope gated "
                            "until active triggers are held and "
                            "re-simulated from recorded history.",
                            sorted(pending))
                    elif legacy:
                        log.warning(
                            "AlertService: migrated %d legacy "
                            "evidence-gap hold(s) into the durable "
                            "store.", len(records))
                stop_points = self._stop_history_from_events(session)
            self._hold_evidence_gap(records)
            if debt_entries:
                # Recover the debt: re-hold its records (union with
                # any durable hold), keep scopes blocked/degraded,
                # queue the persist retry that lands them and
                # clears the debt, and name every entry owner-side.
                settlements = self.__dict__.setdefault(
                    "_stop_unsettled_hold_writes", [])
                debt_records = []
                for entry in debt_entries:
                    entry_records = [dict(r) for r in
                                     entry.get("records") or ()]
                    debt_records.extend(entry_records)
                    identities = [self._hold_identity(r)
                                  for r in entry_records]
                    if not any(s.get("reason") == entry.get("reason")
                               and s.get("identities") == identities
                               for s in settlements):
                        settlements.append({
                            "reason": entry.get("reason"),
                            "identities": identities,
                            "records": entry_records,
                            "error": entry.get("error"),
                            "settled_at": entry.get("settled_at"),
                            "durable": True,
                            "persist_state": "durable",
                        })
                self._hold_evidence_gap(debt_records)
                self._block_hold_symbols(debt_records)
                self._queue_hold_persist_retry(debt_records)
                log.error(
                    "AlertService: recovered %d hold-write "
                    "settlement debt entr%s from the previous "
                    "shutdown; holds re-held and persist retry "
                    "queued until they land.",
                    len(debt_entries),
                    "y" if len(debt_entries) == 1 else "ies")
            held = self._held_map()
            for entry, pts in stop_history_from_evidence(data).items():
                item_type, _, tid = str(entry).rpartition("#")
                if not item_type or not tid.isdigit():
                    continue
                parsed = []
                for pt in pts or []:
                    try:
                        parsed.append((int(pt[0]), Decimal(str(pt[1]))))
                    except Exception as _exc:
                        _log_swallowed(
                            log, "alert_service:restore_stop_point", _exc,
                            level=logging.WARNING)
                        continue
                if parsed:
                    self.__dict__.setdefault("_stop_edits", {})[
                        (item_type, int(tid))] = parsed
            # Durable SL_UPDATED events (actual edit times, same
            # transaction as the edit) are the authority; snapshot
            # points only supply the pre-first-edit stop.
            edits = self.__dict__.setdefault("_stop_edits", {})
            for identity, pts in stop_points.items():
                existing = edits.get(identity) or []
                # Event origin (first edit's replaced stop) governs;
                # a snapshot initial only fills an unknown origin.
                if pts and pts[0][0] == 0 and pts[0][1] is None:
                    snap_initial = [pt for pt in existing
                                    if pt[0] == 0 and pt[1] is not None]
                    if snap_initial:
                        pts = snap_initial + pts[1:]
                edits[identity] = pts
            if held:
                log.warning(
                    "AlertService: restored %d evidence-gap hold(s) after restart; held recommendations stay held.",
                    len(held))
            self._holds_ready = True
            return True
        except Exception as _exc:
            self._holds_ready = False
            log.error(
                "AlertService: durable evidence-gap holds unreadable (%s); "
                "live evaluation stays closed until they are read.",
                type(_exc).__name__)
            return False

    def _schedule_legacy_migration(self) -> None:
        if not self.__dict__.get("_legacy_gap_scopes"):
            return
        task = self.__dict__.get("_legacy_migration_task")
        if task is not None and not task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.__dict__["_legacy_migration_task"] = asyncio.ensure_future(
            self._migrate_legacy_gaps())

    async def _migrate_legacy_gaps(self) -> None:
        """Blocker 5: hold every active trigger on a pre-durable
        declared-gap scope and re-simulate it from recorded history.
        The scope stays gated until the holds are durable; writing
        the store (even empty) marks the migration done."""
        while getattr(self, "_index_built_at", None) is None \
                and not getattr(self, "_stopping", False):
            await asyncio.sleep(0.05)
        scopes = dict(self.__dict__.get("_legacy_gap_scopes") or {})
        if not scopes:
            return
        records = []
        for scope_name, scope in scopes.items():
            dropped = self.__dict__.get(
                "_hold_blocked_dropped", {}).get(scope_name)
            for key, triggers in list(self.active_triggers.items()):
                if self._scope_of_key(key) != scope_name:
                    continue
                for trigger in triggers:
                    record = {
                        "key": key,
                        "item_type": trigger.get("item_type")
                        or "recommendation",
                        "id": trigger.get("id"),
                        "symbol": scope["symbol"],
                        "market": scope["market"],
                        "reason": "LEGACY_EVIDENCE_GAP",
                        "declared_at_ms": int(time.time() * 1000)}
                    if type(scope.get("watermark_agg_id")) is int \
                            and type(scope.get(
                                "observed_head_agg_id")) is int:
                        record["watermark_agg_id"] = \
                            scope["watermark_agg_id"]
                        record["observed_head_agg_id"] = \
                            scope["observed_head_agg_id"]
                    if dropped is not None:
                        # Union with live ticks dropped while gated.
                        record["watermark_agg_id"] = min(
                            record.get("watermark_agg_id",
                                       dropped[0] - 1), dropped[0] - 1)
                        record["observed_head_agg_id"] = max(
                            record.get("observed_head_agg_id",
                                       dropped[1]), dropped[1])
                    records.append(record)
        changed = self._hold_evidence_gap(records)
        # Persist even when nothing is active: the store's existence
        # is the one-time migration marker. On failure the scope
        # stays gated and the persist retry owns recovery.
        persisted = await self._persist_evidence_holds(changed or records)
        if persisted and not records:
            try:
                await asyncio.to_thread(self._persist_holds_sync, [])
            except Exception as _exc:
                _log_swallowed(log, "alert_service:legacy_marker",
                               _exc, level=logging.WARNING)
                persisted = False
        if persisted:
            for scope_name in scopes:
                self.__dict__.get("_legacy_gap_scopes", {}).pop(
                    scope_name, None)
                self._maybe_lift_symbol_gate(scope_name)
            log.warning(
                "AlertService: legacy declared-gap migration held %d "
                "active trigger(s) for ordered re-simulation.",
                len(records))
        else:
            # Keep scopes gated; retry the migration shortly.
            await asyncio.sleep(5)
            self.__dict__.pop("_legacy_migration_task", None)
            self._schedule_legacy_migration()

    @staticmethod
    def _stop_history_from_events(session) -> dict:
        """Stop-edit points from durable SL_UPDATED events.

        Each event commits in the same transaction as its edit and
        carries the actual edit time and the stop it replaced
        (``old``), so no separate history write is needed on the
        trailing-move path (that write was the extra
        telegram_persistence DML/commits in CI). The first event's
        ``old`` is the origin point (blocker 4, 10:44): without it
        the pre-edit stop is unknown -- recorded as (0, None) so
        replay holds instead of judging the past with the new stop.
        Only items that can still be evaluated are read."""
        from capitalguard.infrastructure.db.models import (
            Recommendation, RecommendationEvent, UserTrade,
            UserTradeEvent)
        out: dict = {}
        active_rec = [r[0] for r in session.query(Recommendation.id).filter(
            Recommendation.status.in_(
                (RecommendationStatusEnum.PENDING,
                 RecommendationStatusEnum.ACTIVE))).all()]
        if active_rec:
            rows = (session.query(RecommendationEvent)
                    .filter(RecommendationEvent.recommendation_id.in_(active_rec),
                            RecommendationEvent.event_type == "SL_UPDATED")
                    .order_by(RecommendationEvent.id).all())
            for row in rows:
                data = row.event_data if isinstance(row.event_data, dict) else {}
                stamp = row.event_timestamp
                if stamp is None or data.get("new") is None \
                        or data.get("mode") in ("TRAILING", "BREAK_EVEN"):
                    continue
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                try:
                    stop = Decimal(str(data["new"]))
                except (InvalidOperation, ValueError, TypeError) as _exc:
                    _log_swallowed(log, "alert_service:stop_history_event",
                                   _exc, level=logging.WARNING)
                    continue
                points = out.setdefault(
                    ("recommendation", row.recommendation_id), [])
                if not points:
                    points.append((0, _decimal_or_none(data.get("old"))))
                points.append((int(stamp.timestamp() * 1000), stop))
        active_ut = [r[0] for r in session.query(UserTrade.id).filter(
            UserTrade.status.in_((UserTradeStatusEnum.WATCHLIST,
                                  UserTradeStatusEnum.PENDING_ACTIVATION,
                                  UserTradeStatusEnum.ACTIVATED))).all()]
        if active_ut:
            rows = (session.query(UserTradeEvent)
                    .filter(UserTradeEvent.user_trade_id.in_(active_ut),
                            UserTradeEvent.event_type == "SOURCE_SL_UPDATED")
                    .order_by(UserTradeEvent.id).all())
            for row in rows:
                data = row.event_data if isinstance(row.event_data, dict) else {}
                stamp = row.event_timestamp
                if stamp is None or data.get("stop_loss") is None \
                        or data.get("mode") in ("TRAILING", "BREAK_EVEN"):
                    continue
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                try:
                    stop = Decimal(str(data["stop_loss"]))
                except (InvalidOperation, ValueError, TypeError) as _exc:
                    _log_swallowed(log, "alert_service:stop_history_event",
                                   _exc, level=logging.WARNING)
                    continue
                points = out.setdefault(
                    ("user_trade", row.user_trade_id), [])
                if not points:
                    points.append((0, _decimal_or_none(data.get("old"))))
                points.append((int(stamp.timestamp() * 1000), stop))
        return out

    # ── Held replay consumer (reviewer HOLD 2026-12-30, blocker 1) ──
    # A declared hold is not a dead end: the durable pre-gap cursor
    # (or, for legacy/window holds, timed aggTrades) is re-pulled and
    # every held active trigger is re-simulated in true event order
    # before any live price may judge it. Only a complete, contiguous
    # replay clears the hold; an unresolved tail stays held.

    def _held_client(self, market):
        streamer = getattr(self, "streamer", None)
        pick = getattr(streamer, "client_for_market", None)
        if callable(pick):
            return pick(market)
        return getattr(streamer, "client", None)

    # -- Selective recovery live wiring ------------------------------
    # Gap sink -> durable owner-only gap -> scheduled run_pending
    # (capture oldest first, final TRADE candles exclude only,
    # aggTrades for ambiguous periods only through the existing
    # budget-admitted client, verify, then the existing tick
    # evaluation engine alone, in true agg_id order).  No parallel
    # engine and no lifecycle rule lives here; every provider
    # below is an existing path, and every unproven input is held
    # named by the service instead of invented.

    def _selective_recovery_service(self) -> SelectiveRecoveryService:
        service = self.__dict__.get("_selective_recovery")
        if service is None:
            service = SelectiveRecoveryService(
                repository=_SessionPerCallGapRepository(
                    self._checkpoint_session_factory()))
            self._selective_recovery = service
        return service

    def _selective_recovery_scheduler_loop(self) -> None:
        """Schedule run_pending at start and on a slow cadence.

        The sink itself only records the durable owner-only gap;
        this loop is what runs capture/verify/evaluate over
        pending gaps (including gaps recorded before a restart).
        While SELECTIVE_RECOVERY_EVALUATION_ENABLED is off each
        run refuses named with zero fetches -- the freeze stands.
        Cadence is slow on purpose: retention is measured in
        hours, and the aggTrades budget is shared with live
        recovery."""
        while not getattr(self, "_stopping", False):
            self._schedule_selective_recovery()
            for _ in range(60):
                if getattr(self, "_stopping", False):
                    return
                time.sleep(1)

    def _schedule_selective_recovery(self) -> None:
        lock = self.__dict__.setdefault(
            "_selective_recovery_lock", threading.Lock())
        with lock:
            if self.__dict__.get("_selective_recovery_running"):
                self._selective_recovery_dirty = True
                return
            self._selective_recovery_running = True
        threading.Thread(
            target=self._run_selective_recovery_pending,
            name="selective-recovery", daemon=True).start()

    def _boot_degraded_gap_records(self) -> list:
        """Proven hole intervals per boot-degraded scope, from DB.

        The gate in memory names only blockers; the intervals come
        from the durable progress snapshot (received/persisted
        holes) plus the evaluation plan gap (marker behind the
        next verified batch head), merged where they overlap.
        Time bounds are the neighbouring event-log rows' event
        times -- the missing prints lie between them in agg order
        -- or None when a neighbour is absent (held named, never
        invented).  A scope with no derivable interval is returned
        with ``intervals=[]`` so its gate stands named, not seeded
        on a guess."""
        from capitalguard.application.services.evaluation_checkpoint import (
            CheckpointKey)
        from capitalguard.application.services.progress_checkpoints import (
            ProgressCheckpointStore, ProgressPoint)
        from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
            EvaluationCheckpoint)
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead, MarketEventLog)
        records = []
        gated = dict(self.__dict__.get("_boot_gap_scopes") or {})
        if not gated:
            return records
        session = self._checkpoint_session_factory()()
        try:
            store = ProgressCheckpointStore()
            for scope in sorted(gated):
                symbol, _, market = scope.partition(":")
                market = market or "Futures"
                key = CheckpointKey(
                    "binance", market, symbol).normalized()
                intervals = []
                snapshot = store.snapshot(session, key)
                for point in (ProgressPoint.RECEIVED,
                              ProgressPoint.PERSISTED):
                    for hole in snapshot.points[point].holes:
                        intervals.append((hole.start, hole.end))
                marker = (session.query(EvaluationCheckpoint)
                          .filter_by(venue=key.venue,
                                     market=key.market,
                                     symbol=key.symbol).first())
                if (marker is not None
                        and type(marker.last_evaluated_agg_id) is int):
                    next_head = (
                        session.query(MarketEventBatchHead)
                        .filter_by(venue=key.venue,
                                   market=key.market,
                                   symbol=key.symbol)
                        .filter(MarketEventBatchHead.batch_seq
                                > (marker.batch_seq or 0))
                        .order_by(MarketEventBatchHead.batch_seq)
                        .first())
                    if (next_head is not None
                            and next_head.id_min
                            > marker.last_evaluated_agg_id + 1):
                        intervals.append((
                            marker.last_evaluated_agg_id + 1,
                            next_head.id_min - 1))
                merged = []
                for start, end in sorted(intervals):
                    if merged and start <= merged[-1][1] + 1:
                        merged[-1] = (merged[-1][0],
                                      max(merged[-1][1], end))
                    else:
                        merged.append((start, end))
                proven = []
                for start, end in merged:
                    prev_row = (
                        session.query(MarketEventLog.event_time_ms)
                        .filter_by(venue=key.venue,
                                   market=key.market,
                                   symbol=key.symbol)
                        .filter(MarketEventLog.agg_id < start)
                        .order_by(MarketEventLog.agg_id.desc())
                        .first())
                    next_row = (
                        session.query(MarketEventLog.event_time_ms)
                        .filter_by(venue=key.venue,
                                   market=key.market,
                                   symbol=key.symbol)
                        .filter(MarketEventLog.agg_id > end)
                        .order_by(MarketEventLog.agg_id)
                        .first())
                    start_ms = prev_row[0] if prev_row else None
                    end_ms = next_row[0] + 1 if next_row else None
                    if (type(start_ms) is not int
                            or type(end_ms) is not int
                            or end_ms <= start_ms):
                        start_ms = end_ms = None
                    proven.append((start, end + 1, start_ms, end_ms))
                records.append({
                    "venue": key.venue, "market": key.market,
                    "symbol": key.symbol, "scope": scope,
                    "intervals": proven})
            return records
        finally:
            session.close()

    def _seed_boot_degraded_scopes(self, service) -> None:
        """Seed boot holes; lift gates already covered closed.

        Runs only behind the evaluation flag (the caller checks):
        seeding writes durable MarketGap rows.  A scope whose
        every proven interval is covered by a gap closed on
        verified evidence lifts only with proven live resync --
        the same documented-recovery rule as settlement, applied
        after a restart re-named the hole."""
        records = self._boot_degraded_gap_records()
        for record in records:
            if not record["intervals"]:
                signature = ("boot_no_interval", record["scope"])
                if signature != self.__dict__.get(
                        "_boot_seed_log_signature"):
                    self._boot_seed_log_signature = signature
                    log.warning(
                        "AlertService: boot-degraded scope %s has "
                        "no proven hole interval in the progress "
                        "snapshot; gate stands owner-only, "
                        "nothing seeded on a guess.",
                        record["scope"])
        for result in service.seed_boot_degraded(records):
            if result["uncovered"] or not result["covered"]:
                continue
            symbol = result["symbol"]
            market = ("Spot" if result["market"] == "spot"
                      else "Futures")
            scope = self._scope(symbol, market)
            if scope not in self.__dict__.get(
                    "_boot_gap_scopes", {}):
                continue
            if not self._live_resync_proven(symbol, market):
                log.warning(
                    "AlertService: boot-degraded scope %s covered "
                    "by closed selective-recovery gap(s) %s but "
                    "live resync unproven; gate stands owner-only.",
                    scope,
                    [gap_id for _i, gap_id in result["covered"]])
                continue
            self.clear_boot_degraded_scope(
                scope,
                evidence=(
                    "selective_recovery_closed_covering:"
                    + ",".join(
                        str(gap_id)
                        for _i, gap_id in result["covered"])
                    + "+live_resync_proven"))

    def _run_selective_recovery_pending(self) -> None:
        try:
            while True:
                service: SelectiveRecoveryService = \
                    self._selective_recovery_service()
                # Legacy holds predate the gap sink: seed their
                # durable gaps (proven bounds only) so BTC 1228 /
                # ETH item-26 are visible to run_pending at all.
                # The flag gate is literal (reviewer 20503): with
                # evaluation disabled there is NO durable state
                # change at all -- seeding writes MarketGap rows,
                # so it runs only behind the same env flag.
                try:
                    if evaluation_enabled_from_env():
                        service.seed_legacy_holds(
                            self.evidence_gap_hold_records())
                        # Boot-degraded scopes are gated in memory
                        # only: seed their proven holes as durable
                        # gaps or run_pending never sees them and
                        # the gate can never lift (live
                        # 2027-01-02).  Same literal flag gate.
                        self._seed_boot_degraded_scopes(service)
                    elif self.__dict__.get("_boot_gap_scopes"):
                        # Named once, not silent: gated scopes with
                        # evaluation disabled cannot lift, and with
                        # no seeded gaps run_pending reports nothing.
                        signature = tuple(sorted(
                            self.__dict__["_boot_gap_scopes"]))
                        if signature != self.__dict__.get(
                                "_boot_gate_disabled_signature"):
                            self._boot_gate_disabled_signature = \
                                signature
                            log.warning(
                                "AlertService: %d boot-degraded "
                                "scope(s) gated but selective "
                                "recovery evaluation is disabled "
                                "(SELECTIVE_RECOVERY_EVALUATION_"
                                "ENABLED off); gates stand "
                                "owner-only until activation: %s",
                                len(signature), list(signature))
                except Exception as exc:
                    log.warning(
                        "AlertService: gap seeding failed "
                        "(%s); holds stand.", type(exc).__name__)
                reports = service.run_pending(
                    fetch_candles=self._selective_fetch_candles,
                    snapshots_for=self._selective_snapshots_for,
                    fetch_agg=self._selective_fetch_agg,
                    engine_evaluate=self._selective_engine_evaluate,
                    now_ms=int(time.time() * 1000))
                self._selective_recovery_last_reports = reports
                self._settle_selective_recovery_reports(reports)
                signature = tuple(
                    (report["gap"].get("gap_id"),
                     report.get("status"), report.get("reason"))
                    for report in reports)
                if signature != self.__dict__.get(
                        "_selective_recovery_log_signature"):
                    self._selective_recovery_log_signature = signature
                    for report in reports:
                        if report.get("status") != "closed":
                            log.warning(
                                "AlertService: selective recovery "
                                "gap %s:%s %s held: %s",
                                report["gap"].get("market"),
                                report["gap"].get("symbol"),
                                report["gap"].get("state"),
                                report.get("reason"))
                with self._selective_recovery_lock:
                    if self.__dict__.get(
                            "_selective_recovery_dirty"):
                        self._selective_recovery_dirty = False
                        continue
                    self._selective_recovery_running = False
                    return
        except Exception as exc:
            with self._selective_recovery_lock:
                self._selective_recovery_running = False
                self._selective_recovery_dirty = False
            log.error(
                "AlertService: selective recovery run failed (%s); "
                "gaps stand owner-only, nothing invented.",
                type(exc).__name__)

    def _maybe_clear_boot_gate(self, report, symbol, market) -> None:
        """Lift a boot-degraded gate on documented verified
        recovery only: the selective-recovery gap CLOSED on
        verified evidence AND live resync proven.  UNPROVABLE
        never lifts it (no result invented, gate stands named);
        an unproven live resync keeps it too."""
        scope = self._scope(symbol, market)
        if scope not in self.__dict__.get("_boot_gap_scopes", {}):
            return
        if report.get("status") != "closed":
            return
        if not self._live_resync_proven(symbol, market):
            log.warning(
                "AlertService: selective recovery closed %s:%s "
                "but live resync unproven; boot gate stands "
                "owner-only.", market, symbol)
            return
        gap = report.get("gap") or {}
        self.clear_boot_degraded_scope(
            scope,
            evidence=(
                f"selective_recovery_closed:"
                f"{gap.get('gap_id') or symbol}:"
                f"{report.get('disposition') or 'verified'}"
                f"+live_resync_proven"))

    def _settle_selective_recovery_reports(self, reports) -> None:
        """Settle holds/degradation/card after a recovery run.

        A closed or UNPROVABLE gap settles its symbol's held
        records only when the recommendation's own state is
        terminal in DB (closed) or the gap is named UNPROVABLE
        (no result invented; the hold ends because proof is
        exhausted, not because a result was assumed).  Degradation
        lifts only after that settlement AND a proven live resync
        (feed client not degraded for the symbol with a fresh
        tick); otherwise the symbol stays degraded owner-only.
        The channel card face is refreshed through the existing
        outbox UPDATE so an old face (BTC 1228) is replaced by
        the current governing face.
        """
        for report in reports or ():
            if report.get("status") not in ("closed", "unprovable"):
                continue
            gap = report.get("gap") or {}
            symbol = str(gap.get("symbol") or "").upper()
            market = "Spot" if gap.get("market") == "spot" \
                else "Futures"
            key = f"{symbol}:{market}"
            # Scope is the gap's own proven window, never the
            # symbol alone (reviewer 20590): a hold settles only
            # when its recorded window is contained in this gap's
            # window.  A separate non-overlapping (or wider, or
            # unbounded) hold for the same symbol keeps its
            # protection -- one gap must not silently drop it.
            gap_start = gap.get("start_time_ms")
            gap_end = gap.get("end_time_ms_exclusive")
            if type(gap_start) is not int or type(gap_end) is not int:
                if not any(k == key for k, _t, _i in self._held_map()):
                    self._maybe_clear_boot_gate(
                        report, symbol, market)
                continue
            held = []
            for (k, _t, _i), r in self._held_map().items():
                if k != key:
                    continue
                rec_start = r.get("window_start_ms")
                rec_end = r.get("window_end_ms")
                if type(rec_start) is not int \
                        or type(rec_end) is not int:
                    continue
                if gap_start <= rec_start and rec_end <= gap_end:
                    held.append(dict(r))
            if not held:
                self._maybe_clear_boot_gate(report, symbol, market)
                continue
            settle = []
            for record in held:
                if report.get("status") == "unprovable":
                    settle.append(record)
                    continue
                # Closed gap: settle only records whose DB state
                # is terminal or which left the trigger index.
                trigger_ids = {t.get("id") for t in
                               self.active_triggers.get(key, ())}
                if record.get("id") not in trigger_ids:
                    settle.append(record)
                    continue
                try:
                    with session_scope() as session:
                        model = (Recommendation
                                 if record.get("item_type")
                                 == "recommendation" else UserTrade)
                        row = session.get(model, record.get("id"))
                        status = str(getattr(
                            getattr(row, "status", None), "value",
                            getattr(row, "status", "")) or "").upper()
                    if status in ("CLOSED", "CANCELLED", "EXPIRED",
                                  "INVALIDATED"):
                        settle.append(record)
                except Exception as exc:
                    # Never silent (CI 20511): the record stays
                    # held and the failure is named owner-only.
                    log.warning(
                        "AlertService: selective settlement state "
                        "read failed for %s (%s); hold stands.",
                        record.get("id"), type(exc).__name__)
                    continue
            if not settle:
                continue
            loop = getattr(self, "_bg_loop", None)
            if loop is not None and loop.is_running():
                future = asyncio.run_coroutine_threadsafe(
                    self._clear_holds(settle), loop)
                try:
                    future.result(timeout=120)
                except Exception as exc:
                    log.warning(
                        "AlertService: selective settlement clear "
                        "failed for %s (%s); holds stand.",
                        key, type(exc).__name__)
                    continue
            # Card face refresh for settled recommendations.
            for record in settle:
                if record.get("item_type") == "recommendation":
                    self._refresh_card_face(record.get("id"))
            # Degradation lifts only with proven live resync.
            if self._live_resync_proven(symbol, market):
                self._maybe_clear_boot_gate(report, symbol, market)
                self._maybe_lift_symbol_gate(
                    self._scope_of_key(key))
            else:
                log.warning(
                    "AlertService: selective recovery settled %s "
                    "but live resync unproven; degradation stands "
                    "owner-only.", key)

    def _live_resync_proven(self, symbol, market) -> bool:
        client = self._held_client(market)
        if client is None:
            return False
        is_degraded = getattr(client, "is_degraded", None)
        if callable(is_degraded) and is_degraded(symbol):
            return False
        last_tick = getattr(client, "_last_tick_ts", {}).get(symbol)
        if type(last_tick) is not int:
            return False
        return int(time.time() * 1000) - last_tick < 120_000

    def _refresh_card_face(self, rec_id) -> None:
        """Enqueue the existing outbox UPDATE for one card face."""
        if type(rec_id) is not int:
            return
        try:
            outbox = getattr(self.lifecycle_service,
                             "outbox_service", None)
            if outbox is None:
                return
            with session_scope() as session:
                msgs = self.lifecycle_service.repo.\
                    get_published_messages(session, rec_id)
                channel_ids = [m.telegram_channel_id for m in msgs]
                if not channel_ids:
                    return
                outbox.enqueue_operation(
                    session, rec_id, channel_ids, "UPDATE",
                    f"selective-recovery-face:{rec_id}:"
                    f"{int(time.time())}")
                session.commit()
        except Exception as exc:
            log.warning(
                "AlertService: card face refresh failed for %s "
                "(%s).", rec_id, type(exc).__name__)

    def _selective_fetch_candles(self, gap):
        """Final 1m TRADE candles covering the gap, existing client.

        Klines are last-trade (TRADE) candles; a candle is final
        only when its close time is already past at fetch time --
        the still-forming candle is returned non-final so the
        proof plan treats it ambiguous, never excluded on trust.
        Paged at the client's kline limit; a short page ends it.
        """
        from capitalguard.domain.selective_recovery import Candle
        from capitalguard.infrastructure.market.binance_client import (
            BinanceClient)
        client = self.__dict__.get("_selective_candle_client")
        if client is None:
            client = self._selective_candle_client = BinanceClient()
        start_ms = gap.start_time_ms - gap.start_time_ms % 60_000
        end_ms = gap.end_time_ms_exclusive
        now_ms = int(time.time() * 1000)
        candles = []
        cursor = start_ms
        while cursor < end_ms:
            rows = client.get_historical_ohlcv(
                symbol=gap.symbol, interval="1m",
                start=datetime.fromtimestamp(cursor / 1000,
                                             tz=timezone.utc),
                end=datetime.fromtimestamp((end_ms - 1) / 1000,
                                           tz=timezone.utc),
                market=gap.market.upper(), limit=1000)
            if not rows:
                break
            for row in rows:
                open_ms = int(row.open_time.timestamp() * 1000)
                close_ms = row.close_time_ms \
                    if type(row.close_time_ms) is int \
                    else open_ms + 59_999
                candles.append(Candle(
                    venue=gap.venue, market=gap.market,
                    symbol=gap.symbol, start_ms=open_ms,
                    end_ms_exclusive=open_ms + 60_000,
                    open=row.open, high=row.high, low=row.low,
                    close=row.close, volume=row.volume,
                    is_final=close_ms < now_ms, price_type="TRADE"))
            last_open = int(rows[-1].open_time.timestamp() * 1000)
            if len(rows) < 1000 or last_open + 60_000 <= cursor:
                break
            cursor = last_open + 60_000
        return candles

    def _selective_snapshots_for(self, gap):
        """Influencing recommendations, proven from DB or not at all.

        Start state / conditions / external events are proven only
        when the durable row and its event ledger prove them:
        row matches the index trigger (asset/side/market), status
        and activation are consistent with the gap start, every
        target already hit before the gap is accounted from
        events, unfilled plan legs are named influencers, and NO
        lifecycle event exists at/after the gap start (an edit,
        manual close or any later effect would mean today's
        written levels are not proven to be the gap's levels).
        Anything unproven keeps every flag False: no candle is
        excluded on trust and the period stays ambiguous.
        """
        from capitalguard.domain.selective_recovery import (
            Influencer, InfluencerKind, PathKind,
            RecommendationSnapshot)
        if getattr(self, "_index_built_at", None) is None:
            raise _SelectiveRecoveryProviderUnavailable(
                "trigger_index_not_built")
        market = "Spot" if gap.market == "spot" else "Futures"
        key = f"{gap.symbol}:{market}"
        triggers = list(self.active_triggers.get(key, ()))
        snapshots = []
        for trigger in triggers:
            snapshots.append(self._selective_snapshot_for_trigger(
                gap, trigger, market))
        return snapshots

    def _selective_snapshot_for_trigger(self, gap, trigger, market):
        from capitalguard.domain.selective_recovery import (
            Influencer, InfluencerKind, PathKind,
            RecommendationSnapshot)
        rec_id = str(trigger.get("id"))
        side = str(trigger.get("side") or "LONG").upper()
        if side not in ("LONG", "SHORT"):
            side = "LONG"

        def unproven(influencers=()):
            return RecommendationSnapshot(
                recommendation_id=rec_id, path=PathKind.SCALAR,
                influencers=tuple(influencers),
                start_state_proven=False,
                conditions_versioned_throughout=False,
                external_events_resolved=False)

        item_type = trigger.get("item_type") or "recommendation"
        if type(trigger.get("id")) is not int:
            return unproven()
        try:
            with session_scope() as session:
                model = (Recommendation if item_type == "recommendation"
                         else UserTrade)
                row = session.get(model, trigger["id"])
                if row is None:
                    return unproven()
                # Materialize everything inside the session.
                asset = str(getattr(row, "asset", "") or "").upper()
                row_side = str(getattr(row, "side", "") or "").upper()
                status = getattr(getattr(row, "status", None),
                                 "value", getattr(row, "status", None))
                status = str(status or "").upper()
                activated_at = getattr(row, "activated_at", None)
                created_at = getattr(row, "created_at", None)
                valid_until = getattr(row, "valid_until", None)
                entry = _decimal_or_none(getattr(row, "entry", None))
                stop = _decimal_or_none(
                    getattr(row, "stop_loss", None))
                targets = list(getattr(row, "targets", None) or ())
                order_type = str(getattr(
                    getattr(row, "order_type", None), "value",
                    getattr(row, "order_type", "LIMIT")) or "LIMIT")
                native_kind = getattr(row, "native_order_kind", None)
                plan_terms = getattr(row, "entry_plan_terms", None)
                profit_mode = str(getattr(
                    row, "profit_stop_mode", "NONE") or "NONE")
                break_even = getattr(
                    row, "break_even_after_profit_pct", None)
                events = []
                for event in sorted(
                        getattr(row, "events", None) or (),
                        key=lambda e: (e.id or 0)):
                    stamp = getattr(event, "event_timestamp", None)
                    if stamp is not None and stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    events.append((
                        str(getattr(event, "event_type", "") or ""),
                        int(stamp.timestamp() * 1000)
                        if stamp is not None else None,
                        getattr(event, "event_data", None) or {}))
        except Exception as exc:
            log.warning(
                "AlertService: selective snapshot DB proof failed "
                "for %s (%s); flags stay unproven.",
                rec_id, type(exc).__name__)
            return unproven()

        def _ms(value):
            if value is None:
                return None
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return int(value.timestamp() * 1000)

        gap_start, gap_end = gap.start_time_ms, gap.end_time_ms_exclusive
        if asset != gap.symbol or row_side != side:
            return unproven()
        if profit_mode != "NONE" or break_even is not None:
            # Trailing/break-even state at gap start is not proven
            # by this snapshot; never exclude on it.
            return unproven()
        if status in ("CLOSED", "CANCELLED", "EXPIRED", "INVALIDATED"):
            return unproven()
        # No lifecycle event at/after the gap start: conditions and
        # external events are then proven unchanged throughout.
        # (Evidence-held markers are tracking metadata, not effects.)
        for event_type, stamp_ms, _data in events:
            if stamp_ms is not None and stamp_ms >= gap_start and \
                    event_type not in ("PLAN_EVIDENCE_HELD",):
                return unproven()
        activated_ms = _ms(activated_at)
        created_ms = _ms(created_at)
        if created_ms is not None and created_ms > gap_start:
            return unproven()
        influencers = []
        path = PathKind.SCALAR
        if native_kind == "PLAN" or isinstance(plan_terms, dict):
            path = PathKind.PLAN
            try:
                from capitalguard.domain.entry_plan import EntryPlan
                plan = EntryPlan.from_terms(
                    plan_terms["legs"], plan_terms["close_interval_ms"],
                    plan_terms["close_inclusive"])
            except Exception:
                return unproven()
            if plan.close_interval_ms is not None:
                # Candle-close stop semantics need the final-candle
                # effect path, not a range influencer.
                return unproven()
            filled = set()
            for event_type, stamp_ms, data in events:
                if stamp_ms is not None and stamp_ms >= gap_start:
                    continue
                detail = data.get("plan_effect") if isinstance(
                    data, dict) else None
                if isinstance(detail, dict) and \
                        detail.get("kind") == "FILL" and \
                        type(detail.get("leg")) is int:
                    filled.add(detail["leg"])
                elif event_type == "ENTRY_LEG_FILLED" and isinstance(
                        data, dict) and type(data.get("leg")) is int:
                    filled.add(data["leg"])
            if activated_ms is not None and activated_ms <= gap_start \
                    and not filled and len(plan.legs) == 1:
                # A single-leg zone activated before the gap: the
                # leg filled at activation (100% zone order).
                filled = {0}
            for index, leg in enumerate(plan.legs):
                if index in filled:
                    continue
                kind = (InfluencerKind.ZONE_EDGE
                        if leg.price_to is not None
                        else InfluencerKind.WEIGHTED_LEG)
                influencers.append(Influencer(
                    kind, rec_id, leg.price, direction=side))
                if leg.price_to is not None:
                    influencers.append(Influencer(
                        kind, rec_id, leg.price_to, direction=side))
            if not filled:
                # Nothing filled yet: stop/target do not govern
                # before entry; invalidation/target-before-entry do.
                if stop is not None:
                    influencers.append(Influencer(
                        InfluencerKind.INVALIDATION, rec_id, stop,
                        direction=side))
                for target in targets:
                    price = _decimal_or_none(
                        target.get("price") if isinstance(
                            target, dict) else None)
                    if price is not None:
                        influencers.append(Influencer(
                            InfluencerKind.TARGET_BEFORE_ENTRY,
                            rec_id, price, direction=side))
                return RecommendationSnapshot(
                    recommendation_id=rec_id, path=path,
                    influencers=tuple(influencers),
                    start_state_proven=True,
                    conditions_versioned_throughout=True,
                    external_events_resolved=True)
        elif activated_ms is None or activated_ms > gap_start:
            # Pending at gap start (activation inside/after the gap
            # is itself an event the candle must prove or refuse).
            if status not in ("PENDING", "WATCHLIST"):
                return unproven()
            if entry is None:
                return unproven()
            kind = (InfluencerKind.ENTRY_STOP_MARKET
                    if order_type.upper() == "STOP_MARKET"
                    else InfluencerKind.ENTRY_LIMIT)
            influencers.append(Influencer(
                kind, rec_id, entry, direction=side,
                price_outcome_matters=(
                    kind is InfluencerKind.ENTRY_STOP_MARKET)))
            if stop is not None:
                influencers.append(Influencer(
                    InfluencerKind.INVALIDATION, rec_id, stop,
                    direction=side))
            for target in targets:
                price = _decimal_or_none(
                    target.get("price") if isinstance(
                        target, dict) else None)
                if price is not None:
                    influencers.append(Influencer(
                        InfluencerKind.TARGET_BEFORE_ENTRY,
                        rec_id, price, direction=side))
            valid_ms = _ms(valid_until)
            if valid_ms is not None:
                influencers.append(Influencer(
                    InfluencerKind.EXPIRY, rec_id, None,
                    direction=side, at_time_ms=valid_ms))
            return RecommendationSnapshot(
                recommendation_id=rec_id, path=path,
                influencers=tuple(influencers),
                start_state_proven=True,
                conditions_versioned_throughout=True,
                external_events_resolved=True)
        # Active at gap start: written stop + targets not yet hit
        # before the gap (from the event ledger, never assumed).
        if status not in ("ACTIVE", "OPEN"):
            return unproven()
        hit_targets = set()
        for event_type, stamp_ms, _data in events:
            if stamp_ms is not None and stamp_ms < gap_start and \
                    event_type.startswith("TP") and \
                    event_type.endswith("_HIT"):
                digits = event_type[2:-4]
                if digits.isdigit():
                    hit_targets.add(int(digits))
        if stop is None:
            return unproven()
        influencers.append(Influencer(
            InfluencerKind.STOP, rec_id, stop, direction=side))
        for index, target in enumerate(targets, 1):
            if index in hit_targets:
                continue
            price = _decimal_or_none(
                target.get("price") if isinstance(target, dict)
                else None)
            if price is None:
                return unproven()
            influencers.append(Influencer(
                InfluencerKind.TARGET, rec_id, price,
                direction=side))
        valid_ms = _ms(valid_until)
        if valid_ms is not None and valid_ms <= gap_end:
            influencers.append(Influencer(
                InfluencerKind.EXPIRY, rec_id, None,
                direction=side, at_time_ms=valid_ms))
        return RecommendationSnapshot(
            recommendation_id=rec_id, path=path,
            influencers=tuple(influencers),
            start_state_proven=True,
            conditions_versioned_throughout=True,
            external_events_resolved=True)

    def _selective_fetch_agg_archive(self, task, gap):
        """Retention-expired agg window from the Vision archive.

        Uses the existing BinanceClient archive source in its
        checked, bracketed form: interior prints plus the one
        predecessor/successor context print, so the service's
        coverage/sequence/fingerprint gates judge archive
        evidence exactly as live evidence.  A checked-absent
        archive raises ProvenAbsence (the only path to
        UNPROVABLE here); transport/malformed failures raise a
        named provider boundary and hold the gap instead.
        """
        from capitalguard.domain.selective_recovery import (
            AbsenceEvidence, AggPrint, UnprovableReason)
        from capitalguard.infrastructure.market.binance_client import (
            BinanceClient, VisionArchiveAbsent,
            VisionArchiveUnavailable)
        client = self.__dict__.get("_selective_candle_client")
        if client is None:
            client = self._selective_candle_client = BinanceClient()
        # Capture day by day (reviewer 20589): merged ambiguous
        # windows can span UTC days, and one day's absent archive
        # file proves only that day.  Present days are captured
        # and judged by the same sequence gates -- a bracketed
        # consecutive id sequence across the absent day proves
        # completeness arithmetically, a discontinuity holds the
        # gap named.  ProvenAbsence (UNPROVABLE) requires the
        # checked absence to cover the WHOLE required window:
        # every day segment absent.
        rows_by_id: dict = {}
        absent_segments = []
        present_segments = 0
        segment_start = task.start_ms
        while segment_start < task.end_ms_exclusive:
            day_start = segment_start - segment_start % 86_400_000
            segment_end = min(task.end_ms_exclusive,
                              day_start + 86_400_000)
            try:
                segment_rows = \
                    client.fetch_vision_agg_trades_bracketed(
                        symbol=gap.symbol, start_ms=segment_start,
                        end_ms_exclusive=segment_end,
                        market=gap.market.upper())
            except VisionArchiveAbsent as absent:
                absent_segments.append(
                    (segment_start, segment_end, str(absent)))
            except VisionArchiveUnavailable as unavailable:
                raise _SelectiveRecoveryProviderUnavailable(
                    f"vision_archive_unavailable:{unavailable}"
                ) from unavailable
            else:
                present_segments += 1
                for row in segment_rows:
                    rows_by_id[row.get("trade_id")] = row
            segment_start = segment_end
        if absent_segments and not present_segments:
            log.warning(
                "AlertService: selective recovery archive checked "
                "absent for %s:%s window %s (all %d day segments).",
                gap.market, gap.symbol, task.start_ms,
                len(absent_segments))
            raise ProvenAbsence(AbsenceEvidence(
                reason=UnprovableReason.RETENTION_EXPIRED_NO_ARCHIVE,
                retention_expired=True,
                self_archive_available=False,
                lawful_source_available=False))
        if absent_segments:
            log.warning(
                "AlertService: selective recovery archive partial "
                "for %s:%s window %s: %d day segment(s) absent, "
                "%d present; sequence verification decides.",
                gap.market, gap.symbol, task.start_ms,
                len(absent_segments), present_segments)
        rows = [rows_by_id[k] for k in sorted(
            rows_by_id, key=lambda v: (v is None, v))]
        prints = []
        for row in rows:
            price = _decimal_or_none(row.get("price"))
            stamp = row.get("timestamp")
            stamp_ms = int(stamp.timestamp() * 1000) \
                if stamp is not None else None
            if price is None or type(row.get("trade_id")) is not int \
                    or stamp_ms is None:
                raise _SelectiveRecoveryProviderUnavailable(
                    "archive_agg_row_malformed")
            prints.append(AggPrint(row["trade_id"], price, stamp_ms))
        if len(prints) > 200_002:
            raise _SelectiveRecoveryProviderUnavailable(
                "agg_window_too_large_for_one_capture")
        return prints

    def _selective_fetch_agg(self, task, gap):
        """Ambiguous-window aggTrades plus bracketing context.

        Interior prints page through the existing budget-admitted
        timed client (the one aggTrades budget of the venue, via
        the recovery lane); the predecessor/successor context
        prints are then read by agg id through the same client,
        so continuity is proven arithmetically by verification --
        never assumed from timestamps.  Runs on the recovery
        thread; the client coroutines run on the alert loop.
        """
        from capitalguard.domain.selective_recovery import AggPrint
        # Retention-expired windows go through the existing
        # Binance Vision archive source (reviewer 20501), never
        # declared archive-less unexamined.  The archive prints
        # pass the same coverage/sequence/fingerprint gates in
        # the service; only a proven-absent archive (checked,
        # 404 for a required day) may close UNPROVABLE, and a
        # transport failure holds named instead.
        if int(time.time() * 1000) - task.start_ms > 48 * 60 * 60 * 1000:
            return self._selective_fetch_agg_archive(task, gap)
        market = "Spot" if gap.market == "spot" else "Futures"
        client = self._held_client(market)
        loop = getattr(self, "_bg_loop", None)
        if client is None or loop is None or not loop.is_running():
            raise _SelectiveRecoveryProviderUnavailable(
                "agg_client_unavailable")

        async def fetch_all():
            rows = []
            window_start = task.start_ms
            while window_start < task.end_ms_exclusive:
                window_end = min(task.end_ms_exclusive - 1,
                                 window_start + 3_599_998)
                page_start = window_start
                while True:
                    page = await client.fetch_timed_agg_trades(
                        gap.symbol, page_start, window_end, 1000)
                    if not page:
                        break
                    for row in page:
                        agg_id, stamp = row.get("a"), row.get("T")
                        if type(agg_id) is not int \
                                or type(stamp) is not int:
                            raise _SelectiveRecoveryProviderUnavailable(
                                "agg_row_malformed")
                        if task.start_ms <= stamp \
                                < task.end_ms_exclusive and (
                                    not rows
                                    or agg_id > rows[-1]["a"]):
                            rows.append(row)
                    if len(rows) > 200_000:
                        raise _SelectiveRecoveryProviderUnavailable(
                            "agg_window_too_large_for_one_capture")
                    if len(page) < 1000:
                        break
                    last_ts = page[-1].get("T")
                    if type(last_ts) is not int \
                            or last_ts <= page_start:
                        break
                    page_start = last_ts
                window_start = window_end + 1
            context = []
            if rows:
                first_id, last_id = rows[0]["a"], rows[-1]["a"]
                if first_id > 0:
                    before = await client.fetch_agg_trades_from(
                        gap.symbol, first_id - 1, 1)
                    context.extend(
                        r for r in before if r.get("a") == first_id - 1)
                after = await client.fetch_agg_trades_from(
                    gap.symbol, last_id + 1, 1)
                context.extend(
                    r for r in after if r.get("a") == last_id + 1)
            else:
                # No interior print: bracket by the first print at
                # or after the window end and its predecessor.
                after = await client.fetch_timed_agg_trades(
                    gap.symbol, task.end_ms_exclusive,
                    min(task.end_ms_exclusive + 3_599_998,
                        int(time.time() * 1000)), 1)
                if after and type(after[0].get("a")) is int:
                    context.append(after[0])
                    if after[0]["a"] > 0:
                        before = await client.fetch_agg_trades_from(
                            gap.symbol, after[0]["a"] - 1, 1)
                        context.extend(
                            r for r in before
                            if r.get("a") == after[0]["a"] - 1)
            return context + rows

        future = asyncio.run_coroutine_threadsafe(fetch_all(), loop)
        raw = future.result(timeout=600)
        prints = []
        for row in raw:
            price = _decimal_or_none(row.get("p"))
            if price is None or type(row.get("a")) is not int \
                    or type(row.get("T")) is not int:
                raise _SelectiveRecoveryProviderUnavailable(
                    "agg_row_malformed")
            prints.append(AggPrint(row["a"], price, row["T"]))
        return prints

    def _selective_engine_evaluate(self, gap, plan, evidence):
        """Evaluate verified evidence through the existing engine.

        Agg prints enter the one tick router/worker path as replay
        payloads in true agg_id order.  A period proven by candle
        alone (CANDLE_PROVEN) enters as its single proven event at
        the written level -- the candle range proved the crossing
        and the written stop/target governs the price -- in period
        order interleaved with the agg periods.  STATE_FOLD (a
        proven trailing peak with no exit in any order) is applied
        as the folded peak point so the existing trailing engine
        ratchets from proven state, never from an invented print.
        Plan recommendations are staged through the existing
        ordered entry-plan writer (EntryPlanEffect STOP/TARGET),
        never the scalar path.  Returns the disposition only when
        every period's disposition completed; otherwise None
        (held, nothing invented).
        """
        from capitalguard.domain.selective_recovery import PeriodClass
        market = "Spot" if gap.market == "spot" else "Futures"
        key = f"{gap.symbol}:{market}"
        triggers = list(self.active_triggers.get(key, ()))
        by_id = {str(t.get("id")): t for t in triggers}
        # Ordered proven points: (period_start, seq, row, period)
        points = []
        seq = 0
        for item in evidence:
            for print_ in item.prints:
                points.append((print_.event_time_ms, seq, {
                    "a": print_.agg_id, "p": str(print_.price),
                    "T": print_.event_time_ms}, None))
                seq += 1
        for period in plan.periods:
            if period.classification is PeriodClass.CANDLE_PROVEN:
                if period.proven_price is None or \
                        not period.recommendation_id:
                    return None
                points.append((period.end_ms_exclusive - 1, seq, {
                    "a": None, "p": str(period.proven_price),
                    "T": period.end_ms_exclusive - 1}, period))
                seq += 1
            elif period.classification is PeriodClass.STATE_FOLD:
                if period.folded_peak is None:
                    return None
                points.append((period.end_ms_exclusive - 1, seq, {
                    "a": None, "p": str(period.folded_peak),
                    "T": period.end_ms_exclusive - 1}, period))
                seq += 1
        points.sort(key=lambda item: (item[0], item[1]))
        if not points:
            return "no_prints_in_verified_window"
        if not triggers:
            # The influencing recommendations are gone from the
            # index; claiming evaluation would invent it.
            return None
        # Pure temporal interleave (reviewer 20499): points are
        # already in true time order, and each point takes its
        # own path AT ITS OWN TIME.  A plan candle-proven effect
        # is staged through the ordered plan writer only after
        # every earlier agg/scalar point has been emitted AND
        # its disposition awaited (_emit_held_points waits for
        # the page-end disposition), so the ordered writer never
        # sees a later plan effect before an earlier agg effect
        # carrying a target/fill.  A plan trigger must never
        # receive a scalar tick judgement; agg prints for a
        # symbol whose only triggers are plans still enter the
        # router (the plan evidence owner consumes replay points
        # there; scalar judgement is fenced inside
        # _evaluate_core_triggers for native records).
        def is_plan_period(period) -> bool:
            return period is not None \
                and period.classification is PeriodClass.CANDLE_PROVEN \
                and (by_id.get(period.recommendation_id) or {}).get(
                    "native_order_kind") == "PLAN"

        records = [{"id": trigger.get("id")} for trigger in triggers]
        # Refuse before staging anything when scalar points exist
        # but cannot be emitted: a partial interleave must not
        # commit a plan effect whose neighbours never ran.
        if any(not is_plan_period(period)
               for _t, _s, _row, period in points):
            loop = getattr(self, "_bg_loop", None)
            if loop is None or not loop.is_running() \
                    or getattr(self, "price_queue", None) is None:
                return None
        pending_rows: list = []

        def flush_rows() -> bool:
            """Emit accumulated earlier points; wait their fate."""
            if not pending_rows:
                return True
            loop = getattr(self, "_bg_loop", None)
            if loop is None or not loop.is_running() \
                    or getattr(self, "price_queue", None) is None:
                return False
            rows = list(pending_rows)
            pending_rows.clear()

            async def emit_all():
                for offset in range(0, len(rows), 1000):
                    await self._emit_held_points(
                        key, records, rows[offset:offset + 1000])

            future = asyncio.run_coroutine_threadsafe(
                emit_all(), loop)
            future.result(timeout=600)
            return True

        for _t, _s, row, period in points:
            if is_plan_period(period):
                if not flush_rows():
                    return None
                if not self._stage_selective_plan_period(gap, period):
                    log.warning(
                        "AlertService: selective recovery %s:%s held: "
                        "plan_period_staging_refused:%s",
                        gap.market, gap.symbol, period.touched)
                    return None
            else:
                pending_rows.append(row)
        if not flush_rows():
            return None
        return "evaluated_by_existing_engine_true_order"

    def _stage_selective_plan_period(self, gap, period) -> bool:
        """Stage one candle-proven plan STOP/TARGET via the writer.

        Position continues the committed plan-effect ledger;
        evidence_id binds the gap + candle fingerprint so a retry
        is the exact same effect (idempotent in the reducer).
        """
        from capitalguard.domain.entry_plan import EntryPlanEffect
        touched = period.touched[0] if period.touched else ""
        if touched not in ("stop", "target"):
            return False
        try:
            rec_id = int(period.recommendation_id)
        except (TypeError, ValueError):
            return False
        with session_scope() as session:
            row = session.get(Recommendation, rec_id)
            if row is None:
                return False
            evidence_id = (
                f"selective-recovery:{gap.gap_id or gap.symbol}:"
                f"{period.candle_fingerprint or period.start_ms}:"
                f"{touched}:{period.proven_price}")
            prior_positions = []
            hit_targets = set()
            for event in sorted(row.events or (),
                                key=lambda e: e.id or 0):
                data = event.event_data or {}
                detail = data.get("plan_effect") if isinstance(
                    data, dict) else None
                if isinstance(detail, dict) and \
                        detail.get("id") == evidence_id:
                    # Exact retry of an already-committed effect
                    # (a later interleaved point failed last run):
                    # already in the ledger at its true position.
                    return True
                if isinstance(detail, dict) and type(
                        detail.get("position")) is int:
                    prior_positions.append(detail["position"])
                if event.event_type.startswith("TP") and \
                        event.event_type.endswith("_HIT"):
                    digits = event.event_type[2:-4]
                    if digits.isdigit():
                        hit_targets.add(int(digits))
            targets = list(row.targets or ())
            target_index = None
            close_share = None
            if touched == "target":
                for index, target in enumerate(targets, 1):
                    if index in hit_targets:
                        continue
                    price = _decimal_or_none(
                        target.get("price") if isinstance(
                            target, dict) else None)
                    if price is not None and \
                            price == period.proven_price:
                        target_index = index
                        close_share = _decimal_or_none(
                            target.get("close_percent"))
                        break
                if target_index is None or close_share is None:
                    return False
            effect = EntryPlanEffect(
                evidence_id=evidence_id,
                position=(max(prior_positions) + 1
                          if prior_positions else 0),
                kind="STOP" if touched == "stop" else "TARGET",
                price=period.proven_price,
                target=target_index, close_share=close_share)
            staged = self.lifecycle_service.\
                stage_selective_recovery_plan_effects(
                    session, rec_id, (effect,))
            if staged:
                session.commit()
            else:
                session.rollback()
            return bool(staged)

    def _schedule_held_replay(self, records=None) -> None:
        records = list(records) if records is not None else \
            list(self._held_map().values())
        by_key: Dict[str, list] = {}
        for record in records:
            if record.get("key"):
                by_key.setdefault(record["key"], []).append(record)
        tasks = self.__dict__.setdefault("_held_replay_tasks", {})
        for key, group in by_key.items():
            task = tasks.get(key)
            if task is not None and not task.done():
                # A gap declared/extended while replay runs: the
                # running group re-reads the merged holds and loops
                # over the union instead of clearing on stale bounds.
                self.__dict__.setdefault(
                    "_held_replay_dirty", set()).add(key)
                continue
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                loop = getattr(self, "_bg_loop", None)
                if loop is not None and loop.is_running():
                    tasks[key] = asyncio.run_coroutine_threadsafe(
                        self._replay_held_group(key, group), loop)
                    continue
                log.warning(
                    "AlertService: held replay for %s deferred until "
                    "the alert loop runs.", key)
                continue
            tasks[key] = asyncio.ensure_future(
                self._replay_held_group(key, group))

    async def _iter_held_pages(self, key, records):
        """Ordered aggTrade rows covering the UNION of held periods.

        Reviewer HOLD 2026-12-30 10:44, blocker 1: cursor holds,
        window-only holds and legacy holds in one group are all
        re-simulated -- none is dropped because another kind exists.
        Each segment enforces its own contiguity; segments merge by
        agg id (true event order) with duplicates emitted once.
        Futures aggTrades retention is 48h (Binance developer
        changelog 2026-08-11, effective 2026-08-13: lookback
        extended 24h -> 48h); timed windows stay <1h. Older than
        retention raises and the hold stands -- never invented."""
        symbol = key.partition(":")[0]
        market = key.partition(":")[2] or "Futures"
        segments = []
        cursors = [r["watermark_agg_id"] for r in records
                   if type(r.get("watermark_agg_id")) is int]
        heads = [r["observed_head_agg_id"] for r in records
                 if type(r.get("observed_head_agg_id")) is int]
        if cursors and heads and max(heads) > min(cursors):
            segments.append(self._held_cursor_rows(
                symbol, market, min(cursors), max(heads)))
        windows = sorted(
            (r["window_start_ms"], r["window_end_ms"]) for r in records
            if type(r.get("window_start_ms")) is int
            and type(r.get("window_end_ms")) is int
            and r["window_end_ms"] >= r["window_start_ms"])
        merged_windows = []
        for start_ms, end_ms in windows:
            if merged_windows and start_ms <= merged_windows[-1][1] + 1:
                merged_windows[-1][1] = max(merged_windows[-1][1], end_ms)
            else:
                merged_windows.append([start_ms, end_ms])
        for start_ms, end_ms in merged_windows:
            segments.append(self._held_timed_rows(
                symbol, market, start_ms, end_ms))
        legacy = [r for r in records
                  if type(r.get("watermark_agg_id")) is not int
                  and type(r.get("window_start_ms")) is not int]
        if legacy:
            start_ms = await asyncio.to_thread(
                self._held_replay_start_ms, legacy)
            segments.append(self._held_timed_rows(
                symbol, market, start_ms, int(time.time() * 1000)))
        if not segments:
            raise RuntimeError("held replay evidence missing")
        # K-way merge by agg id, page-bounded.
        iterators = [segment.__aiter__() for segment in segments]
        heads_rows = []
        for iterator in iterators:
            try:
                heads_rows.append(await iterator.__anext__())
            except StopAsyncIteration:
                heads_rows.append(None)
        page = []
        last_emitted = None
        while any(row is not None for row in heads_rows):
            next_id = min(row["a"] for row in heads_rows if row is not None)
            chosen = None
            for index, row in enumerate(heads_rows):
                if row is not None and row["a"] == next_id:
                    if chosen is None:
                        chosen = row
                    try:
                        heads_rows[index] = \
                            await iterators[index].__anext__()
                    except StopAsyncIteration:
                        heads_rows[index] = None
            if last_emitted is not None and next_id <= last_emitted:
                continue
            last_emitted = next_id
            page.append(chosen)
            if len(page) >= 1000:
                yield page
                page = []
        if page:
            yield page
        if last_emitted is None:
            raise RuntimeError("held replay evidence missing")

    async def _held_cursor_rows(self, symbol, market, cursor, head):
        """Exact agg-id rows (cursor, head], contiguous or raise."""
        client = self._held_client(market)
        fetcher = self.__dict__.get("_held_replay_rest")
        expected = cursor + 1
        while expected <= head:
            if fetcher is not None:
                page = await fetcher(symbol, expected, 1000)
            elif client is not None:
                page = await client.fetch_agg_trades_from(
                    symbol, expected, 1000)
            else:
                raise RuntimeError("held replay client unavailable")
            if not page:
                raise RuntimeError("held replay evidence missing")
            for row in page:
                agg_id = row.get("a") if isinstance(row, dict) else None
                if type(agg_id) is not int or agg_id != expected:
                    raise RuntimeError("held replay evidence missing")
                yield row
                expected += 1
                if expected > head:
                    break

    async def _held_timed_rows(self, symbol, market, start_ms, end_ms):
        """Timed aggTrade rows in <1h windows, contiguous or raise."""
        client = self._held_client(market)
        timed = self.__dict__.get("_held_replay_timed_rest")
        if market == "Futures":
            retention_floor = int(time.time() * 1000) - 48 * 3600 * 1000
            if start_ms < retention_floor:
                raise RuntimeError(
                    "held replay beyond Futures aggTrades retention")
        expected = None
        yielded = False
        window_start = start_ms
        while window_start <= end_ms:
            window_end = min(end_ms, window_start + 3_599_999)
            page_start = window_start
            while True:
                if timed is not None:
                    page = await timed(symbol, page_start, window_end, 1000)
                elif client is not None:
                    page = await client.fetch_timed_agg_trades(
                        symbol, page_start, window_end, 1000)
                else:
                    raise RuntimeError("held replay client unavailable")
                if not page:
                    break
                for row in page:
                    agg_id = row.get("a") if isinstance(row, dict) else None
                    if type(agg_id) is not int:
                        raise RuntimeError("held replay evidence missing")
                    if expected is not None and agg_id != expected:
                        if agg_id < expected:
                            continue
                        raise RuntimeError("held replay evidence missing")
                    yielded = True
                    yield row
                    expected = agg_id + 1
                if len(page) < 1000:
                    break
                last_ts = page[-1].get("T")
                if type(last_ts) is not int or last_ts <= page_start:
                    raise RuntimeError("held replay evidence missing")
                page_start = last_ts
            window_start = window_end + 1
        if not yielded:
            raise RuntimeError("held replay evidence missing")

    def _held_replay_start_ms(self, records) -> int:
        """Earliest creation time of held items (legacy timed replay)."""
        from capitalguard.infrastructure.db.models import (
            RecommendationEvent, UserTradeEvent)
        starts = []
        with session_scope() as session:
            for record in records:
                model = Recommendation if record.get("item_type") == \
                    "recommendation" else UserTrade
                row = session.get(model, record.get("id"))
                created = getattr(row, "created_at", None)
                if isinstance(created, datetime):
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    starts.append(int(created.timestamp() * 1000))
                # Points before the last recorded event were already
                # judged; replay only needs to cover what followed it.
                event_model = RecommendationEvent if record.get(
                    "item_type") == "recommendation" else UserTradeEvent
                fk = "recommendation_id" if record.get(
                    "item_type") == "recommendation" else "user_trade_id"
                last = (session.query(event_model.event_timestamp)
                        .filter(getattr(event_model, fk) == record.get("id"))
                        .order_by(event_model.id.desc()).first())
                if last and isinstance(last[0], datetime):
                    stamp = last[0]
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    starts[-1:] = [max(starts[-1],
                                       int(stamp.timestamp() * 1000))] \
                        if starts else [int(stamp.timestamp() * 1000)]
        if not starts:
            raise RuntimeError("held replay start unknown")
        return min(starts)

    async def _replay_held_group(self, key, records) -> None:
        while not getattr(self, "_stopping", False):
            # Never clear a hold whose durable write has not landed
            # (blocker 3): a crash between clear and write would
            # lose the hold entirely. The block alone is not the
            # signal -- it is only set when a write fails, so a
            # replay pass starting while the write is still in
            # flight (CI 19027: router-start schedule reading a
            # just-declared hold) cleared the hold before the
            # failure landed. Wait on the write itself, queued
            # debt, and stale-write cleanup alike; reconcile each
            # pass so an orphaned block with no debt cannot stall
            # replay forever, and re-own queued debt if the retry
            # task is gone.
            scope = self._scope_of_key(key)
            while not getattr(self, "_stopping", False):
                debt = self._reconcile_hold_persist_blocked(scope)
                if debt and self._hold_persist_debt(scope):
                    retry = self.__dict__.get(
                        "_evidence_hold_retry_task")
                    if retry is None or retry.done():
                        self._schedule_hold_persist_retry([])
                if debt and self._hold_cleanup_debt(scope):
                    owners = self.__dict__.get(
                        "_hold_cleanup_tasks", {})
                    for identity in list(self.__dict__.get(
                            "_hold_cleanup_pending") or ()):
                        if self._scope_of_key(identity[0]) != scope:
                            continue
                        owner = owners.get(identity)
                        if owner is None or owner.done():
                            self._request_hold_cleanup(identity)
                if not debt \
                        and not self._hold_write_inflight_for_key(key):
                    break
                await asyncio.sleep(0.05)
            if getattr(self, "_stopping", False):
                return
            try:
                # Wait for the trigger index: absence before the first
                # build proves nothing.
                while getattr(self, "_index_built_at", None) is None \
                        and not getattr(self, "_stopping", False):
                    await asyncio.sleep(0.05)
                # Fresh merged records every pass: a second gap may
                # have extended a hold while the previous pass ran.
                self.__dict__.setdefault(
                    "_held_replay_dirty", set()).discard(key)
                held = [dict(r) for (k, _t, _i), r
                        in self._held_map().items() if k == key]
                if not held:
                    self._maybe_lift_symbol_gate(
                        self._scope_of_key(key))
                    return
                triggers = {t.get("id"): t for t in
                            self.active_triggers.get(key, ())}
                active = [r for r in held if r.get("id") in triggers]
                ended = [r for r in held if r.get("id") not in triggers]
                if ended:
                    await self._clear_holds(ended)
                if not active:
                    if any(k == key for k, _t, _i
                           in self._held_map()):
                        # An ended hold extended (or a successor
                        # began) during its clear and still stands:
                        # this task remains its replay owner.
                        continue
                    self._maybe_lift_symbol_gate(
                        self._scope_of_key(key))
                    return
                head = await self._stream_held_replay(key, active)
                if await self._held_replay_proven(key, active, head):
                    cleared = await self._clear_holds(active)
                    if cleared == len(active) and key not in \
                            self.__dict__.get("_held_replay_dirty", ()):
                        log.warning(
                            "AlertService: held replay complete for %s; "
                            "%d hold(s) cleared after ordered "
                            "re-simulation.", key, len(active))
                        self._maybe_lift_symbol_gate(
                            self._scope_of_key(key))
                        return
                    log.warning(
                        "AlertService: held replay for %s extended "
                        "during replay; re-simulating the union.", key)
                    continue
                log.warning(
                    "AlertService: held replay for %s not yet proven "
                    "applied; holds stand.", key)
            except asyncio.CancelledError:
                raise
            except Exception as _exc:
                log.warning(
                    "AlertService: held replay for %s unresolved (%s); "
                    "holds stand, retrying.", key, type(_exc).__name__)
            await asyncio.sleep(
                self.__dict__.get("_held_replay_retry_seconds", 30.0))

    async def _stream_held_replay(self, key, records):
        """Fetch and emit page by page (bounded memory/queues);
        returns the replay head agg id."""
        market = key.partition(":")[2] or "Futures"
        symbol = key.partition(":")[0]
        streamer = getattr(self, "streamer", None)
        owner = getattr(streamer, "plan_evidence", None)
        if owner is not None:
            owner.observe_point(market, {
                "control": "resync_start", "symbol": symbol,
                "market": market})
        head = None
        async for page in self._iter_held_pages(key, records):
            # Never start another page after cancellation was
            # requested, even if a page-boundary wait suppressed
            # it (Python 3.11 wait_for).
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            head = page[-1].get("a")
            await self._emit_held_points(key, records, page)
        if owner is not None and head is not None:
            owner.observe_point(market, {
                "control": "resync_done", "symbol": symbol,
                "market": market, "plan_resync_through": head})
        return head

    async def _emit_held_points(self, key, records, rows) -> None:
        symbol = key.partition(":")[0]
        market = key.partition(":")[2] or "Futures"
        ids = frozenset(r["id"] for r in records)
        streamer = getattr(self, "streamer", None)
        owner = getattr(streamer, "plan_evidence", None)
        event = asyncio.Event()
        token = (key, ids, rows[-1].get("a") if rows else None)
        self.__dict__.setdefault("_held_replay_events", {})[token] = event
        try:
            for index, row in enumerate(rows):
                price = row.get("p")
                payload = {
                    "symbol": symbol, "market": market,
                    "low": price, "high": price, "close": price,
                    "venue_ts": row.get("T"), "agg_id": row.get("a"),
                    "replay": True, "scalar_source_market": market,
                    "_held_replay_ids": ids,
                    "_routed_replay_horizon": ids,
                }
                if index == len(rows) - 1:
                    payload["_held_replay_complete"] = token
                if owner is not None and type(row.get("f")) is int \
                        and type(row.get("l")) is int:
                    owner.observe_point(market, {
                        "symbol": symbol, "market": market,
                        "price": price, "venue_ts": row.get("T"),
                        "agg_id": row.get("a"), "replay": True,
                        "plan_price": str(price),
                        "plan_first_trade_id": row.get("f"),
                        "plan_last_trade_id": row.get("l"),
                        "plan_exact_replay": True})
                await self.price_queue.put(payload)
            await asyncio.wait_for(event.wait(), timeout=120)
            # A cancellation landing as the page completes can be
            # suppressed by wait_for (Python 3.11): without this
            # check the emitter fetched and emitted the next page
            # into a stopping router/worker and parked in the
            # next 120s page wait -- shutdown/teardown gathered
            # ~120s and recovery resurrected after its cancel
            # (CI pass-after-120s, 2026-12-31). Stop at the page
            # boundary whenever cancellation was requested.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if token in self.__dict__.get(
                    "_held_replay_failed", ()):
                # The page-end disposition failed or was dropped
                # unevaluated: abort promptly so the hold stands
                # and the group retries, instead of sitting out
                # the full 120s page wait per attempt.
                raise RuntimeError(
                    "held replay page not evaluated")
        finally:
            self.__dict__.get("_held_replay_events", {}).pop(token, None)
            self.__dict__.get(
                "_held_replay_failed", set()).discard(token)

    async def _held_replay_proven(self, key, records, head) -> bool:
        """Scalar holds: ordered emission evaluated = proven. Plan
        holds: the durable plan checkpoint must cover the replay
        head (or the plan closed); otherwise the hold stands."""
        triggers = {t.get("id"): t for t in
                    self.active_triggers.get(key, ())}
        for record in records:
            trigger = triggers.get(record.get("id"))
            if trigger is None:
                continue  # ended during replay
            if trigger.get("native_order_kind") != "PLAN":
                continue
            # Prompt once more past the plan write throttle, then
            # check the durable checkpoint.
            await asyncio.sleep(1.05)
            proven = await asyncio.to_thread(
                self._plan_checkpoint_covers, record.get("id"), head)
            if not proven:
                return False
        return True

    @staticmethod
    def _plan_checkpoint_covers(rec_id, head) -> bool:
        if type(head) is not int:
            return False
        with session_scope() as session:
            row = session.get(Recommendation, rec_id)
            if row is None or row.status == RecommendationStatusEnum.CLOSED:
                return True
            marker = row.native_entry_progress
            checkpoint = marker.get("checkpoint") if isinstance(
                marker, dict) else None
            sequence = checkpoint.get("sequence") if isinstance(
                checkpoint, dict) else None
            return type(sequence) is int and sequence >= head

    async def _clear_holds(self, records) -> int:
        """Clear holds durably first, then in memory.

        A hold extended by a newer gap since the replay snapshot is
        NOT cleared (blocker 1): its union period is not yet proven.
        The extension check runs again after the durable remove
        lands (reviewer HOLD 19026): an extension merging into the
        same episode while the remove was in flight must not be
        deleted with the narrower snapshot -- it stands, is
        re-persisted before this returns (the remove may have
        deleted its row), and only a clear of the union removes
        it. A successor episode begun during the remove is
        likewise never touched. Returns how many were actually
        cleared."""
        held = self._held_map()
        clearable = []
        snapshots = {}
        generations = {}
        for record in records:
            identity = (record["key"], record["item_type"],
                        record["id"])
            current = held.get(identity)
            if current is None or identity in snapshots:
                continue
            if not self._hold_extends_beyond(record, current):
                clearable.append(identity)
                snapshots[identity] = dict(current)
                generations[identity] = self._hold_generation(identity)
        if not clearable:
            return 0
        await self._remove_holds_durable(clearable)
        cleared, standing = [], []
        for identity in clearable:
            current = held.get(identity)
            if current is None:
                cleared.append(identity)
            elif self._hold_generation(identity) \
                    == generations[identity] \
                    and not self._hold_extends_beyond(
                        snapshots[identity], current):
                held.pop(identity, None)
                cleared.append(identity)
            else:
                standing.append(dict(current))
        # Drop queued retries by coverage only (reviewer HOLD
        # 19022): a queued entry wider than the cleared snapshot
        # is an unproven extension -- it stays queued, the hold
        # stands again in its wider form, and the scope stays
        # blocked until that write lands and replay proves it.
        # Queued debt for a standing extension is left for its
        # re-persist below to cover or keep blocked.
        remaining = self._drop_covered_hold_pending(
            [snapshots[identity] for identity in cleared])
        cleared_set = set(cleared)
        reheld = [queued for queued in remaining
                  if self._hold_identity(queued) in cleared_set]
        reheld_ids = {self._hold_identity(r) for r in reheld}
        saved = self.__dict__.get("_hold_persist_saved", {})
        episode_generations = self.__dict__.setdefault(
            "_hold_episode_generation", {})
        fully_cleared = 0
        for identity in cleared:
            if identity in reheld_ids:
                continue
            fully_cleared += 1
            saved.pop(identity, None)
            # End the episode: a write still in flight from it
            # lands stale and is cleaned up, never re-blocking or
            # re-queueing the gate for a successor.
            episode_generations[identity] = \
                episode_generations.get(identity, 0) + 1
            self._bump_hold_version(identity)
        if reheld:
            from capitalguard.infrastructure.observability.feed_evidence import (
                merge_hold)
            for queued in reheld:
                identity = self._hold_identity(queued)
                prior = held.get(identity)
                held[identity] = merge_hold(prior, dict(queued)) \
                    if prior is not None else dict(queued)
                self._bump_hold_version(identity)
            self._schedule_hold_persist_retry(reheld)
            self._schedule_held_replay(reheld)
        if standing:
            # The remove may have deleted the standing hold's
            # durable row (its own write landed before the remove
            # committed): cover from before the remove no longer
            # proves durability, so re-persist synchronously --
            # failure blocks and queues by the usual path, success
            # schedules replay of the union.
            for record in standing:
                saved.pop(self._hold_identity(record), None)
            await self._persist_evidence_holds(standing)
        # Lift each cleared scope's live gate in the same
        # synchronous step that empties its holds: gate state must
        # never depend on the replay task being rescheduled after
        # the clear (dirty-flag pass, task starvation under load)
        # while the hold is already gone. _maybe_lift_symbol_gate
        # reconciles blocked scope against queued/cleanup debt
        # first, so an orphaned blocked scope cannot refuse the
        # lift, and still refuses while uncovered debt, a legacy
        # migration, a saturation drop, or another hold stands --
        # no early opening before the durable write.
        for scope in {self._scope_of_key(identity[0])
                      for identity in clearable}:
            self._maybe_lift_symbol_gate(scope)
        return fully_cleared

    def _note_held_replay_complete(self, payload,
                                   failed: bool = False) -> None:
        """Wake the held-replay page emitter on page-end
        disposition. Every disposition must note -- evaluated,
        failed, dropped, gated, paused, or cancelled -- or the
        emitter sits out its 120s page wait and the whole
        interval retries only after that stall. A failed note
        is sticky: a later success note for the same page never
        clears it, so a hold can never clear on a page whose
        end was not evaluated."""
        if isinstance(payload, dict):
            token = payload.get("_held_replay_complete")
            if token is not None:
                event = self.__dict__.get(
                    "_held_replay_events", {}).get(token)
                if failed and event is not None:
                    # Only a live page can fail: a stale note for
                    # an already-finished page must not poison
                    # the retry that reuses its token.
                    self.__dict__.setdefault(
                        "_held_replay_failed", set()).add(token)
                if event is not None:
                    event.set()

    def unverified_windows(self) -> int:
        """Count of collapsed replay windows whose stop judgment was skipped."""
        return int(getattr(self, "_unverified_windows", 0))

    def degraded_symbols(self) -> List[str]:
        """Symbols whose price stream is degraded (evaluation suspended)."""
        paused = {self._scope_of_key(key) for key, queue in list(self._symbol_queues.items())
                  if isinstance(queue, _SymbolQueue) and queue.trailing_db_pause is not None}
        return sorted(self._degraded_symbols | paused
                      | set(self.__dict__.get("_boot_gap_scopes") or ()))

    # ── Boot-degraded scope gate (reviewer 20914) ──────────────────
    @staticmethod
    def _boot_scope_name(scope) -> Optional[str]:
        """Alert scope for a boot scope: (venue, market, symbol)
        tuple or 'venue:market:symbol' string -> symbol (Futures)
        or 'symbol:Market'.  Unparseable -> None (never guessed)."""
        if isinstance(scope, (tuple, list)) and len(scope) == 3:
            _venue, market, symbol = (str(part) for part in scope)
        elif isinstance(scope, str):
            parts = scope.split(":")
            if len(parts) != 3:
                return None
            _venue, market, symbol = parts
        else:
            return None
        symbol = symbol.strip().upper()
        market = market.strip()
        if not symbol or not market:
            return None
        return AlertService._scope(symbol, market)

    def apply_boot_degraded_scopes(self, degraded) -> List[str]:
        """Gate every boot-degraded scope BEFORE start().

        ``degraded`` is the boot report's degraded mapping
        ({scope: blockers}).  Each scope enters _boot_gap_scopes
        and _degraded_symbols, so its worker drops live/ordinary
        replay ticks and plan candles unevaluated (no result, no
        send over the hole) while healthy scopes evaluate.
        Returns the gated alert scopes, sorted."""
        gated = self.__dict__.setdefault("_boot_gap_scopes", {})
        applied = []
        for scope, blockers in dict(degraded or {}).items():
            name = self._boot_scope_name(scope)
            if name is None:
                log.error(
                    "AlertService: unparseable boot degraded scope "
                    "%r; not gated by guess.", scope)
                continue
            gated[name] = tuple(str(b) for b in (blockers or ()))
            self._degraded_symbols.add(name)
            applied.append(name)
        if applied:
            log.warning(
                "AlertService: boot-degraded scope gate applied "
                "before start: %s (evaluation suspended per scope "
                "until documented verified recovery).",
                sorted(applied))
        return sorted(applied)

    def boot_gap_scopes(self) -> Dict[str, tuple]:
        return dict(self.__dict__.get("_boot_gap_scopes") or {})

    def clear_boot_degraded_scope(self, scope, *, evidence) -> bool:
        """Lift one boot gate ONLY on documented verified recovery.

        ``evidence`` must name the verified recovery (e.g. the
        closed selective-recovery gap id + proven live resync);
        an empty evidence refuses and the gate stands.  Lifting
        the gate never by itself clears other degradation: the
        shared lift still checks every other gate debt."""
        if not str(evidence or "").strip():
            log.error(
                "AlertService: boot gate lift for %s refused: no "
                "verified-recovery evidence named.", scope)
            return False
        gated = self.__dict__.setdefault("_boot_gap_scopes", {})
        if scope not in gated:
            return False
        blockers = gated.pop(scope)
        log.warning(
            "AlertService: boot-degraded gate lifted for %s "
            "(was %s) on verified recovery: %s",
            scope, "; ".join(blockers), evidence)
        self._maybe_lift_symbol_gate(scope)
        return True

    def symbol_tick_ages(self) -> Dict[str, float]:
        """Per-symbol-key seconds since the last routed tick (monotonic clock)."""
        now = time.monotonic()
        return {key: round(now - ts, 1) for key, ts in self._symbol_last_tick.items()}

    def _mark_tick_finished(self, key: str) -> None:
        with self._diag_lock:
            st = self._worker_stats.get(key)
            if st is not None:
                st["tick_finished"] = time.monotonic()
                st["processed"] = st.get("processed", 0) + 1

    def observed_card_quote(self, symbol, market):
        streamer = getattr(self, 'streamer', None)
        return streamer.card_quotes.get(symbol, market) if streamer is not None else None

    def latest_stream_quote(self):
        """Newest retained stream tick (any age) for owner liveness proof."""
        streamer = getattr(self, 'streamer', None)
        latest = getattr(getattr(streamer, 'card_quotes', None), 'latest', None)
        return latest() if callable(latest) else None

    # Mirrors the /ready feed-blind bounds (interfaces.api.main
    # FEED_BLIND_GRACE_SECONDS / FEED_BLIND_CONFIRM_SECONDS); a test
    # pins the two definitions together so they cannot drift silently.
    _FEED_BLIND_GRACE_SECONDS = 180.0
    _FEED_BLIND_CONFIRM_SECONDS = 60.0
    # A routed tick older than this (newest tick of the judged
    # market, with active triggers) is a stale feed, not a healthy
    # one: aggTrade ticks on a live socket arrive continuously for
    # any symbol that trades at all, and a half-dead socket that
    # ping has not killed yet must not read green forever. The 60s
    # confirmation runs from when the tick crossed this bound, so
    # blindness confirms at 180s of proven silence. Mirrors
    # interfaces.api.main FEED_STALE_TICK_SECONDS (pinned by test).
    _FEED_STALE_TICK_SECONDS = 120.0

    def _oldest_active_trigger_stamp(self) -> Optional[float]:
        """Monotonic load stamp of the oldest ACTIVE trigger, or None.

        Informational age only (a rebuild preserves original stamps
        and an edit never restamps). It is deliberately NOT the
        feed-blind confirmation reference: /ready confirms from the
        first shared observation of the condition, so the owner face
        must use that same observation clock (observe_feed_blind),
        never the trigger's age.
        """
        triggers = getattr(self, "active_triggers", None) or {}
        loaded = getattr(self, "_trigger_loaded", None) or {}
        stamps = []
        for rows in list(triggers.values()):
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                stamp = loaded.get((row.get("item_type"), row.get("id")))
                if (isinstance(stamp, (tuple, list)) and len(stamp) >= 3
                        and isinstance(stamp[2], (int, float))
                        and not isinstance(stamp[2], bool)
                        and float("-inf") < stamp[2] < float("inf")):
                    stamps.append(float(stamp[2]))
        return min(stamps) if stamps else None

    @staticmethod
    def _valid_mono(value: Any) -> Optional[float]:
        if (isinstance(value, (int, float))
                and not isinstance(value, bool)
                and float("-inf") < value < float("inf")):
            return float(value)
        return None

    def _feed_disconnected(
            self, market: Optional[str]) -> tuple[bool, Optional[float]]:
        """(socket down, disconnect-episode start mono or None).

        Reads the venue client of the judged market (the aggregate
        view judges the Futures client, exactly as the aggregate
        tick ages do when the Spot feed is off). An absent streamer
        or client is unknown, never a claimed disconnect: the
        no-tick/stale-tick evidence below still judges on its own.
        A client that reports disconnected without an episode stamp
        (a stand-in) is down with an unproven duration, so its
        confirmation runs from first observation like no-tick."""
        streamer = getattr(self, "streamer", None)
        if streamer is None:
            return False, None
        try:
            client = getattr(
                streamer,
                "spot_client" if market == "Spot" else "client", None)
            if client is None \
                    or getattr(client, "connected", None) is not False:
                return False, None
            return True, self._valid_mono(
                getattr(client, "disconnected_since_mono", None))
        except Exception:
            # A broken streamer read is unknown, never a claimed
            # disconnect and never a crashed observation: the
            # tick-age evidence still judges on its own.
            return False, None

    def observe_feed_blind(
            self, market: Optional[str], symbol_ages: Dict[str, Any], *,
            fallback_started_mono: Optional[float] = None,
            now: Optional[float] = None) -> Dict[str, Any]:
        """Observe the feed-blind condition on the shared clock.

        This is the single confirmation state behind both /ready
        (interfaces.api.main._alert_feed_blind delegates here for a
        real AlertService) and the owner /ops_status face
        (feed_diagnostics below). With active triggers, blindness
        has three proven shapes, each confirmed after 60s so a
        transient drop never turns /ready red:

        - ``disconnected``: the market's WS socket is down. The
          confirmation runs from the disconnect episode's own
          stamp, so an outage nobody observed for 24 minutes (live
          2026-12-27: Futures down, /ready green) confirms at the
          first observation after it, while a drop that recovers
          inside 60s never confirms.
        - ``stale_tick``: the newest routed tick of the market is
          older than _FEED_STALE_TICK_SECONDS. Confirmation runs
          from when that tick crossed the bound (180s of proven
          silence in total); a fresh tick clears it.
        - ``no_tick``: no routed tick ever for the market. As
          before, after the startup grace the first observation --
          on EITHER surface -- starts the 60s window; trigger age
          never back-dates it, and both faces confirm together.

        A live socket with a fresh tick, an empty trigger index, or
        re-entering the grace clears the window. Recovery to green
        additionally still passes through the existing degraded-
        symbol/resync gate in /ready: reconnect alone does not
        clear a symbol whose resync has not completed.

        ``market`` is None for the aggregate view (Spot feed off),
        or "Futures"/"Spot" for the per-market views /ready uses
        when the Spot feed is on. Returns plain data: ``blind``
        (True only when confirmed), ``state`` (confirmed /
        early_warning / undecided / no), ``reason`` (the shape
        above, or None), ``first_seen`` and
        ``confirm_remaining_seconds``.
        """
        observed_at = time.monotonic() if now is None else float(now)
        lock = getattr(self, "_feed_blind_lock", None)
        if lock is None:  # instances built without __init__ (tests)
            lock = self._feed_blind_lock = threading.Lock()
        with lock:
            first_seen_by_market = getattr(
                self, "_feed_blind_first_seen", None)
            if not isinstance(first_seen_by_market, dict):
                first_seen_by_market = self._feed_blind_first_seen = {}
            first_seen = self._valid_mono(
                first_seen_by_market.get(market))

            def verdict(state: str, seen: Optional[float],
                        remaining: Optional[float] = None,
                        reason: Optional[str] = None
                        ) -> Dict[str, Any]:
                first_seen_by_market[market] = seen
                return {
                    "blind": state == "confirmed",
                    "state": state,
                    "reason": reason,
                    "first_seen": seen,
                    "confirm_remaining_seconds": remaining,
                }

            if self.active_trigger_count(market) <= 0:
                return verdict("no", None)
            ages = [float(age) for age in (symbol_ages or {}).values()
                    if isinstance(age, (int, float))
                    and not isinstance(age, bool)
                    and float("-inf") < age < float("inf")]
            newest_age = min(ages) if ages else None
            disconnected, disconnected_since = \
                self._feed_disconnected(market)
            # proven_start: when the condition provably began, for
            # shapes that carry their own duration evidence. None
            # means the shared first-observation clock governs.
            # Earliest proven start across both duration evidences:
            # a disconnect without an episode stamp must not mask a
            # stale tick whose silence is already proven, and a
            # stale feed that then disconnects keeps its clock.
            proven_candidates = []
            if disconnected and disconnected_since is not None:
                proven_candidates.append(disconnected_since)
            if newest_age is not None \
                    and newest_age > self._FEED_STALE_TICK_SECONDS:
                proven_candidates.append(
                    observed_at - newest_age
                    + self._FEED_STALE_TICK_SECONDS)
            proven_start = (min(proven_candidates)
                            if proven_candidates else None)
            if disconnected:
                reason = "disconnected"
            elif newest_age is None:
                reason = "no_tick"
            elif newest_age > self._FEED_STALE_TICK_SECONDS:
                reason = "stale_tick"
            else:
                # Live socket (or unknown) and a fresh tick: healthy
                # whatever tick history the process carries.
                return verdict("no", None)
            if proven_start is not None:
                # The episode/silence start is evidence, not an
                # observation: keep the earliest proven start across
                # observations (a stale feed that then disconnects
                # keeps its original clock), never a later one.
                first_seen = (proven_start if first_seen is None
                              else min(first_seen, proven_start))
            base = self._valid_mono(getattr(self, "_started_mono", None))
            if base is None:
                base = self._valid_mono(fallback_started_mono)
            if base is not None:
                grace_end = base + self._FEED_BLIND_GRACE_SECONDS
                if observed_at < grace_end:
                    return verdict("undecided", None)
                if first_seen is not None and first_seen < grace_end:
                    # Never confirm before grace+confirm, whatever
                    # state was carried into this process.
                    first_seen = grace_end
            elif first_seen is None:
                # No start stamp and no window running: blindness
                # cannot be judged yet. An already-running window
                # (started by /ready with its boot fallback) is
                # still honoured below so the faces cannot split.
                return verdict("undecided", None)
            if first_seen is None:
                first_seen = observed_at
            remaining = (first_seen + self._FEED_BLIND_CONFIRM_SECONDS
                         - observed_at)
            if remaining <= 0:
                return verdict("confirmed", first_seen, reason=reason)
            return verdict("early_warning", first_seen,
                           round(remaining, 1), reason=reason)

    def feed_diagnostics(self) -> Dict[str, Any]:
        """Owner-only feed diagnosis snapshot (plain copied data).

        Names the watched trigger keys, degraded symbols, whether the
        feed is blind, the age of the last routed tick, and each venue
        client's connection / subscription-proof / backfill state.
        Anything whose source is absent is None (declared unavailable
        by the renderer), never invented. The only state it records
        is the shared feed-blind first observation (below); it
        mutates no trigger, feed or record.

        Blindness is judged on the SAME clock as /ready
        (observe_feed_blind): with active triggers, a disconnected
        socket, a stale newest tick, or no routed tick ever each
        confirm after 60s (from the proven episode/silence start
        where one exists, else from the first shared observation
        after the startup grace). A ten-minute-old tickless process
        whose trigger has been present since startup is therefore
        an early warning at its first observation -- never
        confirmed from trigger age alone -- and this face and
        /ready confirm together once the shared window completes.
        ``feed_blind_reasons`` names each blind/pending market's
        shape. With the Spot feed on, the
        per-market views /ready uses are observed and combined
        (any confirmed market confirms; otherwise any pending
        window is the early warning); with it off, the aggregate
        view /ready uses is observed. ``feed_blind`` is True only
        for confirmed blindness; ``feed_blind_state`` names
        confirmed / early_warning / undecided / no.
        ``feed_blind_markets`` / ``feed_blind_pending_markets`` name
        the confirmed / early-warning markets (Futures / Spot), so
        the owner face never reports one market's blindness as a
        bare "no tick at all" above the other market's live tick;
        ``last_tick_age_seconds_by_market`` carries each judged
        market's newest routed-tick age (None: no tick routed for
        that market in this process).
        """
        now = time.monotonic()
        started = self._valid_mono(getattr(self, "_started_mono", None))
        uptime = (now - started) if started is not None else None
        triggers = getattr(self, "active_triggers", None) or {}
        watched_keys = sorted(k for k, v in list(triggers.items()) if v)
        trigger_count = sum(len(v) for v in list(triggers.values()) if v)
        symbol_ages = self.symbol_tick_ages()
        oldest_stamp = self._oldest_active_trigger_stamp()
        oldest_trigger_age = (
            now - oldest_stamp) if oldest_stamp is not None else None
        if spot_feed_enabled():
            views = [
                ("Futures", {k: v for k, v in symbol_ages.items()
                             if k.endswith(":Futures")}),
                ("Spot", {k: v for k, v in symbol_ages.items()
                          if k.endswith(":Spot")}),
            ]
        else:
            views = [(None, symbol_ages)]
        observations = [
            self.observe_feed_blind(market, ages, now=now)
            for market, ages in views
        ]
        # Name the markets behind the combined verdict. The
        # aggregate view (Spot feed off) judges every watched
        # market together, so a confirmed aggregate names each
        # market that actually carries triggers -- never a market
        # with nothing watched, and never an unnamed blindness the
        # face could read as "no tick anywhere".
        watched_markets = [
            name for name in ("Futures", "Spot")
            if any((key.partition(":")[2] or "Futures") == name
                   for key in watched_keys)
        ]
        blind_markets: List[str] = []
        pending_markets: List[str] = []
        # Why each named market is blind/pending (disconnected /
        # stale_tick / no_tick), so the owner face never describes a
        # dropped socket or an old tick as "no tick ever".
        blind_reasons: Dict[str, str] = {}
        tick_age_by_market: Dict[str, Optional[float]] = {}
        for (market, _ages), observation in zip(views, observations):
            names = [market] if market is not None else watched_markets
            if observation["state"] == "confirmed":
                blind_markets.extend(
                    name for name in names if name not in blind_markets)
            elif observation["state"] == "early_warning":
                pending_markets.extend(
                    name for name in names
                    if name not in pending_markets)
            if observation["state"] in ("confirmed", "early_warning") \
                    and observation.get("reason"):
                for name in names:
                    blind_reasons.setdefault(
                        name, observation["reason"])
            for name in names:
                market_ages = [
                    age for key, age in symbol_ages.items()
                    if (key.partition(":")[2] or "Futures") == name
                    and isinstance(age, (int, float))
                    and not isinstance(age, bool)]
                tick_age_by_market[name] = (
                    round(min(market_ages), 1) if market_ages else None)
        confirm_remaining: Optional[float] = None
        if any(o["state"] == "confirmed" for o in observations):
            blind: Optional[bool] = True
            blind_state = "confirmed"
        elif any(o["state"] == "early_warning" for o in observations):
            blind = None
            blind_state = "early_warning"
            confirm_remaining = min(
                o["confirm_remaining_seconds"] for o in observations
                if o["state"] == "early_warning"
                and o["confirm_remaining_seconds"] is not None)
        elif any(o["state"] == "undecided" for o in observations):
            blind = None
            blind_state = "undecided"
        else:
            blind = False
            blind_state = "no"
        streamer = getattr(self, "streamer", None)
        snapshot = getattr(streamer, "feed_diagnostics", None)
        streamer_snapshot = snapshot() if callable(snapshot) else None
        if isinstance(streamer_snapshot, dict):
            # Durable watermark cap (HOLD 19065): the transport mark
            # advances on queue acceptance, but the SAVED mark (this
            # snapshot is persisted every minute and restored after a
            # crash) must never exceed what was evaluated. Cap each
            # client's watermarks at the evaluated frontier (or the
            # restored seed before anything evaluated this process,
            # and below any emit still in flight); the transport mark
            # travels separately for the owner recovery-distance face
            # and is never persisted (feed_evidence names its fields).
            streamer_snapshot = dict(streamer_snapshot)
            clients = []
            for client in streamer_snapshot.get("clients") or []:
                if not isinstance(client, dict):
                    clients.append(client)
                    continue
                client = dict(client)
                transport = client.get("watermarks")
                if isinstance(transport, dict) and transport:
                    market = client.get("market") or "Futures"
                    restored = client.get("restored_watermarks") or {}
                    seeds = client.get("seed_watermarks") or {}
                    inflight = client.get("emit_inflight") or {}
                    capped = {}
                    for sym, mark in transport.items():
                        if type(mark) is not int:
                            continue
                        cap = self._evaluated_frontier(f"{sym}:{market}")
                        if cap is None and type(restored.get(sym)) is int:
                            cap = restored[sym]
                        if cap is None and type(seeds.get(sym)) is int:
                            # First tick accepted but not yet routed
                            # (HOLD 19073): the minimal seed (first
                            # id - 1) is the durable recovery point;
                            # omitting the symbol would leave a crash
                            # with nothing to replay from.
                            cap = seeds[sym]
                        flying = inflight.get(sym)
                        if type(flying) is int:
                            cap = flying - 1 if cap is None else min(
                                cap, flying - 1)
                        if cap is not None:
                            capped[sym] = min(mark, cap)
                    client["transport_watermarks"] = dict(transport)
                    client["watermarks"] = capped
                clients.append(client)
            streamer_snapshot["clients"] = clients
        return {
            "watched_keys": watched_keys,
            "active_trigger_count": trigger_count,
            "degraded_symbols": self.degraded_symbols(),
            "evidence_gap_held": self.evidence_gap_held(),
            "evidence_hold_persist_blocked": sorted(
                self.__dict__.get("_hold_persist_blocked_symbols", ())),
            # Owner-only: hold-write settlement debt -- writes that
            # did not land at shutdown, persisted durably and
            # recovered at startup until the hold lands and clears
            # them. Never on a user surface (gaps are owner-only).
            "hold_write_debt": [
                {"reason": entry.get("reason"),
                 "error": entry.get("error"),
                 "identities": [list(i) for i in
                                entry.get("identities") or ()],
                 "records": len(entry.get("records") or ()),
                 "settled_at": entry.get("settled_at"),
                 "durable": bool(entry.get("durable")),
                 "persist_state": (
                     "durable" if entry.get("durable")
                     else entry.get("persist_state") or "unknown"),
                 "persist_attempts": entry.get("persist_attempts")}
                for entry in self.__dict__.get(
                    "_stop_unsettled_hold_writes", ())],
            "stop_drain_errors": list(
                self.__dict__.get("_stop_drain_errors", ())),
            # Owner-only declared stop outcome (reviewer 20342):
            # a checkpoint thread alive past the bounded join is
            # degraded/incomplete with lease release refused, so
            # no face can read the stop as cleanly complete.
            "stop_degraded": bool(
                self.__dict__.get("_stop_degraded", False)),
            "stop_complete": self.__dict__.get("_stop_complete"),
            "stop_lease_release_refused": bool(self.__dict__.get(
                "_stop_lease_release_refused", False)),
            "checkpoint_thread_alive": bool(
                (self.__dict__.get(
                    "_evaluation_checkpoint_thread") is not None)
                and self.__dict__[
                    "_evaluation_checkpoint_thread"].is_alive()),
            # Owner-only: True while a stop() checkpoint-thread join
            # timed out and the thread may still commit -- stop was
            # declared incomplete and leases were not released.
            "stop_checkpoint_thread_stuck": bool(self.__dict__.get(
                "_stop_checkpoint_thread_stuck")),
            # Owner-only: intervals whose evaluation failed and whose
            # re-simulation has not covered them yet (HOLD 19080).
            "eval_failure_pending": sorted(
                f"{k}:{start}-{end}"
                + ("+unsequenced" if k in self.__dict__.get(
                    "_eval_failure_unsequenced", ()) else "")
                for k, (start, end) in
                self.__dict__.get("_eval_failure_pending", {}).items()),
            # Owner-only: resync requests refused by the stream
            # and still owed a retry (HOLD 19089).
            "resync_request_debt": sorted(
                sym for sym, p in self._saturation_pending().items()
                if not (len(p) > 3 and p[3])),
            # Owner-only: evaluated frontier per key -- the mark the
            # durable snapshot saves, readable while catch-up runs
            # so its advance is proven from the saved value itself,
            # not only from the in-memory transport distance
            # (reviewer 19131).
            "evaluated_frontiers": {
                k: entry[0] for k, entry in sorted(
                    self.__dict__.get("_evaluated_state", {}).items())
                if entry and type(entry[0]) is int},
            # Owner-only: durable checkpoint outcome per key (phase 2).
            "evaluation_checkpoints": dict(sorted(
                self.__dict__.get(
                    "_evaluation_checkpoint_outcomes", {}).items())),
            # Owner-only: live lease ownership per symbol key --
            # which generation this process holds, and which keys
            # are lease-blocked (held by another live owner, renewal
            # failed, or fenced stale) awaiting their retry.
            "worker_leases": {
                k: {"owner": grant.owner_id,
                    "generation": grant.generation,
                    "shard": grant.shard_key}
                for k, grant in sorted(self.__dict__.get(
                    "_worker_lease_grants", {}).items())},
            "worker_lease_blocked": sorted(self.__dict__.get(
                "_evaluation_checkpoint_blocked", ())),
            # Sequenced intervals dropped lease-blocked and owed
            # re-simulation, and those whose post-takeover resync
            # still owes frontier proof (owner-only, as above).
            "worker_lease_dropped": {
                k: list(v) for k, v in sorted(self.__dict__.get(
                    "_worker_lease_dropped", {}).items())},
            "worker_lease_resync_pending": {
                k: list(v) for k, v in sorted(self.__dict__.get(
                    "_worker_lease_resync_pending", {}).items())},
            "stop_edit_history": self._stop_history_snapshot(),
            "feed_blind": blind,
            "feed_blind_state": blind_state,
            "feed_blind_markets": blind_markets,
            "feed_blind_pending_markets": pending_markets,
            "feed_blind_reasons": blind_reasons,
            "last_tick_age_seconds_by_market": tick_age_by_market,
            "oldest_trigger_age_seconds": (
                round(oldest_trigger_age, 1)
                if oldest_trigger_age is not None else None),
            "feed_blind_confirm_remaining_seconds": confirm_remaining,
            "uptime_seconds": (round(uptime, 1) if uptime is not None else None),
            "last_tick_age_seconds": self.last_tick_age_seconds(),
            "symbol_tick_age_seconds": symbol_ages,
            "alert_thread_alive": self.is_running(),
            # Parked evidence per key (owner-only): the router never
            # waits behind it, so its depth is the visible bound.
            "dispatch_parked": {
                k: len(v) for k, v in sorted(
                    self.__dict__.get("_dispatch_pending", {}).items())
                if v},
            "streamer": streamer_snapshot,
        }

    def diagnostics(self, rec_id: Optional[int] = None) -> Dict[str, Any]:
        """Read-only monitoring snapshot for the authenticated internal diagnostics route.

        Never mutates loop/thread state: it copies plain dicts under a short lock. Aggregates carry no symbol or
        item value. When rec_id is given, only that recommendation's cached trigger and its symbol worker are
        described (cached stop/entry/targets as the evaluator holds them), so the caller can compare them with the DB.
        """
        now = time.monotonic()
        with self._diag_lock:
            index = {k: list(v) for k, v in self.active_triggers.items()}
            stats = {k: dict(v) for k, v in self._worker_stats.items()}
            loaded = dict(self._trigger_loaded)
            started, cleaned = self._workers_started, self._workers_cleaned
            generation, built_at, counts = self._index_generation, self._index_built_at, dict(self._index_counts)
            current_index_coverage = self._index_coverage_current_locked(now)
        workers = dict(self._symbol_workers)

        def age(t):
            return None if not t else round(now - t, 1)

        trigger_keys = [k for k, v in index.items() if v]
        ticked = [stats[k] for k in trigger_keys if stats.get(k, {}).get("processed")]
        never_ticked = sum(1 for k in trigger_keys if not stats.get(k, {}).get("processed"))
        out: Dict[str, Any] = {
            "instance_id": self._instance_id,
            "index_generation": generation,
            "index_age_seconds": age(built_at),
            "index_coverage_current": current_index_coverage,
            "index_symbols": counts["symbols"],
            "index_recommendation_triggers": counts["recommendation"],
            "index_user_trade_triggers": counts["user_trade"],
            "workers_started": started,
            "workers_finished_now": sum(1 for k in trigger_keys if workers.get(k) is not None and workers[k].done()),
            "workers_missing_now": sum(1 for k in trigger_keys if workers.get(k) is None),
            "workers_cleaned": cleaned,
            "never_ticked_symbols": never_ticked,
            "ticked_stalest_age_seconds": (round(max(now - st["tick_finished"] for st in ticked), 1) if ticked else None),
            # Per-symbol stream health detail lives here (authenticated route
            # only). /ready exposes aggregate counts, never symbol names.
            "degraded_symbols": sorted(self._degraded_symbols),
            "crossed_level_index": self._crossed_diagnostics(),
            "evidence_gap_held": self.evidence_gap_held(),
            "symbol_tick_age_seconds": self.symbol_tick_ages(),
        }
        if rec_id is not None:
            out["recommendation"] = self._describe_recommendation(rec_id, index, stats, loaded, workers, now)
        return out

    def _describe_recommendation(self, rec_id, index, stats, loaded, workers, now) -> Dict[str, Any]:
        for key, trigs in index.items():
            for t in trigs:
                if t.get("item_type") == "recommendation" and t.get("id") == rec_id:
                    st = stats.get(key, {})
                    w = workers.get(key)
                    lg = loaded.get(("recommendation", rec_id))

                    def age(x):
                        return None if not x else round(now - x, 1)

                    return {
                        "found": True,
                        "status": str(getattr(t.get("status"), "value", t.get("status"))),
                        "side": t.get("side"),
                        "cached_entry": str(t.get("entry")),
                        "cached_stop_loss": str(t.get("stop_loss")),
                        "cached_targets": [str(x.get("price")) for x in (t.get("targets") or [])],
                        "processed_events": sorted(str(e) for e in (t.get("processed_events") or [])),
                        "trigger_loaded_generation": lg[0] if lg else None,
                        "trigger_loaded_via": lg[1] if lg else None,
                        "trigger_loaded_age_seconds": age(lg[2]) if lg else None,
                        "worker_state": "missing" if w is None else ("finished" if w.done() else "alive"),
                        "ticks_processed": st.get("processed", 0),
                        "last_candle_low": st.get("low"),
                        "last_candle_high": st.get("high"),
                        "last_tick_started_age_seconds": age(st.get("tick_started")),
                        "last_tick_finished_age_seconds": age(st.get("tick_finished")),
                        "last_evaluated_triggers": st.get("n_triggers"),
                    }
        return {"found": False}

    # ─────────────────────────────────────────────────────────────────────────
    # Background runner
    # ─────────────────────────────────────────────────────────────────────────

    def _build_price_streamer(self):
        if self._streamer_arg is not None:
            return self._streamer_arg
        return PriceStreamer(self.price_queue, self.repo, plan_evidence=self.plan_evidence_owner)

    def start(self) -> None:
        if self._bg_thread and self._bg_thread.is_alive():
            log.warning("AlertService already running.")
            return
        self._started_mono = time.monotonic()
        # A restart gets a fresh startup grace and a fresh blind
        # confirmation window; no first-seen stamp survives it.
        blind_lock = getattr(self, "_feed_blind_lock", None)
        if blind_lock is None:
            blind_lock = self._feed_blind_lock = threading.Lock()
        with blind_lock:
            self._feed_blind_first_seen = {}
        with self._checkpoint_thread_lock_get():
            self._stopping = False
            # A restart supersedes the previous stop outcome: a
            # checkpoint thread that outlived a degraded stop
            # resumes its steps under the new lifecycle instead
            # of staying declared stopped-degraded while running.
            self._stop_degraded = False
            self._stop_complete = None
            self._stop_lease_release_refused = False
            self._stop_checkpoint_thread_stuck = False
        self._loop_heartbeat_mono = None
        self._guard_stopped_at = None
        self._heartbeat_task = None
        # A restart retries lease acquisition immediately; no
        # blocked/backoff state survives it (acquisition is a CAS,
        # so a still-live owner simply refuses again by name).
        self.__dict__.setdefault(
            "_evaluation_checkpoint_blocked", set()).clear()
        self.__dict__.setdefault(
            "_worker_lease_blocked_until", {}).clear()

        def _bg_runner():
            try:
                loop = asyncio.new_event_loop()
                self._bg_loop = loop
                asyncio.set_event_loop(loop)
                # Bounded worker pool sized by deployment profile:
                # the default executor sizes by host cpu_count, not
                # the container CPU quota or DB pool, so blocked DB
                # writes could mint threads beyond either.  The
                # profile sizes threads and pool together.
                loop.set_default_executor(ThreadPoolExecutor(
                    max_workers=_deployment_settings.ALERT_DB_THREAD_WORKERS,
                    thread_name_prefix="alert-db"))

                # ── Tier 1: Router Queue ───────────────────────────────────
                self.price_queue = asyncio.Queue(maxsize=ROUTER_QUEUE_SIZE)
                self._triggers_lock = asyncio.Lock()
                self._workers_lock = asyncio.Lock()
                log.info("AlertService: queues and locks created.")

                # Durable holds/stop history first: no live tick may
                # evaluate before they are restored. Fail closed:
                # if unreadable, the router holds its queue and
                # retries the read; nothing evaluates meanwhile.
                self._holds_ready = False
                self._restore_held_and_history()
                # ── PriceStreamer ──────────────────────────────────────────
                self.streamer = self._build_price_streamer()
                # Live ownership wiring begins here, before the
                # router/streamer can deliver a tick and regardless
                # of the shadow kill switch (see _worker_lease_wired).
                self._worker_lease_live_started = True

                # ✅ P1-FIX: نُمرِّر مرجع active_triggers للـ PriceStreamer
                # يُستخدم في Safety Sweep لمعرفة الرموز النشطة بدون DB
                if hasattr(self.streamer, "set_active_triggers_ref"):
                    self.streamer.set_active_triggers_ref(self.active_triggers)
                if hasattr(self.streamer,
                           "set_evaluated_frontier_provider"):
                    self.streamer.set_evaluated_frontier_provider(
                        lambda sym, market: self._backpressure_frontier(
                            sym, market))
                # Selective-recovery gap sink, wired BEFORE the
                # streamer starts so no detected gap episode is
                # missed: detection records the durable owner-only
                # gap and schedules run_pending; evaluation itself
                # stays behind SELECTIVE_RECOVERY_EVALUATION_ENABLED
                # (default OFF, freeze not lifted by wiring).
                service: SelectiveRecoveryService = \
                    self._selective_recovery_service()
                if hasattr(self.streamer, "set_gap_sink"):
                    self.streamer.set_gap_sink(service.on_gap_detected)

                # ── Tasks ──────────────────────────────────────────────────
                # Router يقرأ من price_queue ويُوجِّه لـ symbol queues
                self._routing_task   = loop.create_task(self._route_ticks())
                self._heartbeat_task = loop.create_task(self._loop_heartbeat())
                self._index_sync_task = loop.create_task(self._run_index_sync())
                self._price_cache_task = loop.create_task(self._price_cache_flush_loop())
                # B3b: a dead router means no tick ever reaches a worker.
                # Make it fail-visible instead of leaving /ready green.
                self._routing_task.add_done_callback(self._on_critical_task_done)
                try:  # diagnostic only: logs where the loop waits when ticks stop; changes no behavior
                    from capitalguard.application.services.alert_stall_watchdog import start_watchdog
                    if not getattr(self, "_stall_watchdog", None):
                        self._stall_watchdog = start_watchdog(
                            self.last_tick_age_seconds, lambda: self._bg_loop, lambda: self._bg_thread,
                            health=self._health_snapshot,
                            extra=lambda: f" (price_queue={self.price_queue.qsize() if self.price_queue else None}, "
                                    f"symbol_queues_top10={ dict(sorted(((k, q.qsize()) for k, q in list(self._symbol_queues.items()) if q.qsize()), key=lambda kv: -kv[1])[:10]) }, "
                                    f"degraded={sorted(self._degraded_symbols)})",
                        )
                except Exception as _exc:
                    _log_swallowed(log, "alert_service:stall_watchdog", _exc, level=logging.WARNING)

                self._arm_trailing_restart()
                # ── PriceStreamer start ────────────────────────────────────
                try:
                    self.streamer.start(loop=loop)
                    log.info("AlertService: PriceStreamer started.")
                except TypeError:
                    self.streamer.start()
                except Exception as e:
                    # B3b: monitoring is dead without the streamer. Crash the
                    # runner so is_running() and /ready report the failure.
                    # Type-only metadata: exception messages can carry secrets
                    # (connection URLs); never log str(e) or a traceback here.
                    log.error(
                        "AlertService: PriceStreamer start failed (%s).",
                        type(e).__name__,
                    )
                    raise
                # run_pending scheduler: pending gaps (including
                # pre-restart ones) are captured/verified/evaluated
                # only under the default-off evaluation flag.
                threading.Thread(
                    target=self._selective_recovery_scheduler_loop,
                    name="selective-recovery-scheduler",
                    daemon=True).start()

                # ── نقل triggers مُحمَّلة مسبقاً ──────────────────────────
                if self.active_triggers:
                    loaded = sum(len(v) for v in self.active_triggers.values())
                    log.info(
                        "AlertService: %d pre-loaded triggers transferred to bg loop.",
                        loaded,
                    )
                    for triggers in self.active_triggers.values():
                        for t in triggers:
                            if t.get("item_type") == "recommendation":
                                self.strategy_engine.initialize_state_for_recommendation(t)

                # A post-commit rebuild that could not be scheduled before the loop ran is honoured as soon as it runs.
                self._rebuild_task = loop.create_task(
                    self._rebuild_if_missed())
                # Held recommendations re-simulate from their durable
                # cursor before any live price may judge them.
                self._schedule_held_replay()
                self._kick_hold_persist_retry_if_pending()

                log.info(
                    "AlertService v30 started — "
                    "Partitioned Processing active."
                )
                loop.run_forever()

            except Exception as e:
                # Type-only metadata: the exception text/traceback may carry
                # secrets; the crash is still fully visible via thread death.
                log.error(
                    "AlertService background runner stopped (%s).",
                    type(e).__name__,
                )
            finally:
                # Runner exit (fatal or normal): drain any owned task
                # still pending before dropping loop/task references.
                try:
                    loop = self._bg_loop
                    if loop is not None and not loop.is_closed() and not loop.is_running():
                        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                        if pending:
                            for pending_task in pending:
                                pending_task.cancel()
                            loop.run_until_complete(asyncio.wait_for(
                                asyncio.gather(*pending, return_exceptions=True), timeout=5))
                    heartbeat = getattr(self, "_heartbeat_task", None)
                    if heartbeat is not None and heartbeat.done():
                        self._heartbeat_task = None
                        self._loop_heartbeat_mono = None
                except Exception as _exc:
                    _log_swallowed(log, "alert_service:215", _exc, level=logging.DEBUG)

        self._bg_thread = threading.Thread(
            target=_bg_runner, name="alertservice-bg", daemon=True
        )
        self._bg_thread.start()
        log.info("AlertService background thread started.")

    # ─────────────────────────────────────────────────────────────────────────
    # Tier 1 — Router
    # ─────────────────────────────────────────────────────────────────────────

    async def _loop_heartbeat(self) -> None:
        """Real loop-responsiveness proof for owner health: beats only
        while this event loop actually schedules tasks."""
        while True:
            self._loop_heartbeat_mono = time.monotonic()
            await asyncio.sleep(5)

    async def _route_ticks(self) -> None:
        """
        الطبقة 1: يقرأ من price_queue ويُوجِّه كل تيك
        لـ queue الرمز المناسب في الطبقة 2.
        لا يقوم بأي معالجة — router خالص.
        """
        log.info("AlertService: Tick Router started.")
        if getattr(self, "_holds_ready", True):
            self._schedule_held_replay()
            self._schedule_legacy_migration()
            self._kick_hold_persist_retry_if_pending()
        _pending_get = None
        while True:
            try:
                # Parked replay/control payloads (full symbol queue)
                # drain in FIFO as workers free slots; routing other
                # symbols never waits behind one symbol's backlog.
                self._flush_dispatch_pending()
                while not getattr(self, "_holds_ready", True):
                    # Fail closed: hold the queue (backpressure), never
                    # evaluate before durable holds are read.
                    await asyncio.to_thread(self._restore_held_and_history)
                    if getattr(self, "_holds_ready", True):
                        self._schedule_held_replay()
                        self._schedule_legacy_migration()
                        self._kick_hold_persist_retry_if_pending()
                    else:
                        await asyncio.sleep(5)
                if self.__dict__.get("_dispatch_pending"):
                    # Wake periodically to flush parked payloads even
                    # when no new tick arrives. The get task is reused
                    # until it completes, so no payload is ever lost
                    # to a timeout cancellation.
                    if _pending_get is None:
                        _pending_get = asyncio.ensure_future(
                            self.price_queue.get())
                    done, _ = await asyncio.wait(
                        {_pending_get}, timeout=0.05)
                    if not done:
                        continue
                    payload = _pending_get.result()
                    _pending_get = None
                else:
                    payload = await self.price_queue.get()
                self._last_pull_at = time.monotonic()
                self._router_pulled = getattr(self, "_router_pulled", 0) + 1

                # ── Stream control messages (not ticks; never counted as liveness) ──
                # Controls are dispatched INTO the per-symbol worker queues, in
                # order with the ticks they delimit, so a resync_done can never
                # overtake a queued replay tick. Only symbols with no worker at
                # all are handled inline (nothing queued exists to race with).
                if isinstance(payload, dict) and payload.get("control"):
                    ctrl = str(payload.get("control"))
                    control_key = f"{str(payload.get('symbol') or '').upper()}:{payload.get('market') or 'Futures'}"
                    pause = self._paused_symbol(control_key)
                    if pause is not None:
                        pause.collect(control_key, payload)
                        self.price_queue.task_done()
                        continue
                    sym = self._scope(str(payload.get("symbol") or "").upper(), payload.get("market"))
                    if ctrl == "resync_start" and sym:
                        _episodes = self._resync_episodes()
                        _episodes[sym] = _episodes.get(sym, 0) + 1
                        _gen = payload.get("replay_gen")
                        if type(_gen) is int:
                            _gens = self._replay_generations()
                            if _gen > (_gens.get(sym) or (0, None))[0]:
                                _gens[sym] = (
                                    _gen, payload.get("replay_from"))
                                self._drop_superseded_replay(sym)
                        # Compute the per-id replay horizon NOW (FIFO point):
                        # ids loaded into the index at or before the gap start.
                        # Trigger created during the gap -> loaded after the gap
                        # start -> outside the horizon (activation horizon).
                        gap_mono = payload.get("gap_started_mono")
                        async with self._triggers_lock:
                            horizons = self._compute_symbol_horizon(sym, gap_mono)
                        # The exact venue key is known even before it has index
                        # rows or a worker. An empty in-cycle horizon is real.
                        horizons.setdefault(control_key, frozenset())
                        self._pending_resync_completion.pop(sym, None)
                        # A saturation drop accepted as launched/scheduled
                        # is covered by the cycle whose start this is
                        # (one backfill per symbol; its start is the
                        # next start routed for the symbol).
                        _sat = self._saturation_pending().get(sym)
                        if _sat is not None and len(_sat) > 3 and _sat[3]:
                            self._saturation_pending().pop(sym, None)
                        self._clear_routed_horizon(sym)
                        self._replay_snapshot_map().update(horizons)
                        _gap_walls = self.__dict__.setdefault(
                            "_gap_started_wall", {})
                        if isinstance(gap_mono, (int, float)) \
                                and not isinstance(gap_mono, bool):
                            _gap_walls[sym] = (
                                time.time()
                                - max(0.0, time.monotonic() - gap_mono))
                        else:
                            # Unknown gap start fails closed: never
                            # let a stale start from an earlier
                            # episode prove a trigger post-gap.
                            _gap_walls.pop(sym, None)
                        self._degraded_symbols.add(sym)
                        log.critical(
                            "AlertService: %s stream degraded — evaluation of live ticks suspended until resync.",
                            sym,
                        )
                        for k in [k for k in list(self._symbol_queues) if self._scope_of_key(k) == sym]:
                            await self._dispatch_to_symbol(k, payload)
                    elif ctrl == "plan_candle_ready" and sym:
                        target = f"{payload['symbol']}:{payload['market']}"
                        async with self._triggers_lock:
                            has_plan = any(t.get('native_order_kind') == 'PLAN' for t in self.active_triggers.get(target, ()))
                        if has_plan:
                            await self._dispatch_to_symbol(target, payload)
                    elif ctrl in ("resync_done", "unsubscribed",
                                  "resync_gap_unrecovered") and sym:
                        gap_holds_persisted = False
                        if ctrl == "resync_gap_unrecovered":
                            # The stream declared this gap unrecovered
                            # after its total cap: degradation clears in
                            # the same FIFO order as resync_done, but no
                            # recovery is claimed and nothing inside the
                            # gap is evaluated retroactively -- live
                            # evaluation resumes from the next tick.
                            log.error(
                                "AlertService: %s stream gap declared "
                                "UNRECOVERED (covered through agg_id %s, "
                                "newest live agg_id seen %s, %s failed "
                                "attempts, last failure %s); evaluation "
                                "resumes from live ticks only.",
                                sym, payload.get("watermark_agg_id"),
                                payload.get("observed_head_agg_id"),
                                payload.get("attempts"),
                                payload.get("error_type"),
                            )
                        if ctrl == "unsubscribed":
                            # Explicit removal: the pending drop is moot.
                            self._saturation_pending().pop(sym, None)
                        elif ctrl == "resync_gap_unrecovered":
                            # The declaration covers only through its
                            # observed head. A saturation drop newer than
                            # that bound (dropped while this notice was
                            # still queued) is not covered by it and
                            # stays pending until a cycle covering it
                            # starts and completes, or explicit removal.
                            _sat = self._saturation_pending().get(sym)
                            _head = payload.get("observed_head_agg_id")
                            if (_sat is not None and _sat[1] is not None
                                    and isinstance(_head, int) and _sat[1] <= _head):
                                self._saturation_pending().pop(sym, None)
                        if ctrl == "resync_gap_unrecovered":
                            # Owner decision 2026-12-30: a declared gap
                            # invents no result. Every trigger in the
                            # gap horizon is held from later live
                            # evaluation, so a post-return price can
                            # never close it; other triggers/symbols
                            # keep evaluating. Held ids are declared in
                            # diagnostics, never silently dropped.
                            snap = self._replay_snapshot_map()
                            records = []
                            captured = False
                            for k, ids in list(snap.items()):
                                if self._scope_of_key(k) == sym:
                                    captured = True
                                    by_id = {t.get("id"): t for t in
                                             self.active_triggers.get(k, ())}
                                    for tid in ids or ():
                                        t = by_id.get(tid) or {}
                                        records.append({
                                            "key": k,
                                            "item_type": t.get("item_type") or "recommendation",
                                            "id": tid,
                                            "symbol": k.partition(":")[0],
                                            "market": k.partition(":")[2] or "Futures",
                                            "reason": "EVIDENCE_MISSING",
                                            "watermark_agg_id": payload.get("watermark_agg_id"),
                                            "observed_head_agg_id": payload.get("observed_head_agg_id"),
                                            "declared_at_ms": int(time.time() * 1000),
                                        })
                            if not captured:
                                for k, trigs in list(self.active_triggers.items()):
                                    if self._scope_of_key(k) == sym:
                                        for t in trigs:
                                            records.append({
                                                "key": k,
                                                "item_type": t.get("item_type") or "recommendation",
                                                "id": t.get("id"),
                                                "symbol": k.partition(":")[0],
                                                "market": k.partition(":")[2] or "Futures",
                                                "reason": "EVIDENCE_MISSING",
                                                "watermark_agg_id": payload.get("watermark_agg_id"),
                                                "observed_head_agg_id": payload.get("observed_head_agg_id"),
                                                "declared_at_ms": int(time.time() * 1000),
                                            })
                            new_holds = self._hold_evidence_gap(records)
                            log.error(
                                "AlertService: %s evidence gap declared; %d trigger(s) held from live evaluation (no invented result).",
                                sym, len(self._held_map()))
                            # The frontier may pass this gap only
                            # over a durable hold (HOLD 19073): carry
                            # the write result into the control the
                            # workers consume; a failed write keeps
                            # the saved mark behind the gap.
                            # Re-declaring the same gap yields
                            # new_holds == [] (HOLD 19080): persist
                            # the standing hold itself instead of an
                            # empty list whose True never checked the
                            # standing persistence debt, and never
                            # claim persisted while debt on this
                            # scope remains.
                            _held = self._held_map()
                            standing = [
                                dict(_held[identity]) for identity in
                                ((r.get("key"), r.get("item_type"),
                                  r.get("id")) for r in records)
                                if identity in _held]
                            gap_holds_persisted = await \
                                self._persist_evidence_holds(
                                    new_holds or standing)
                            gap_holds_persisted = bool(
                                gap_holds_persisted
                                and not self._hold_persist_debt(sym)
                                and not self._hold_cleanup_debt(sym))
                        keys = [k for k in list(self._symbol_queues) if self._scope_of_key(k) == sym]
                        if keys:
                            # Close the router's horizon at this FIFO boundary.
                            # Already-queued replay retains the immutable set it
                            # was dispatched with; later replay cannot borrow it.
                            self._clear_routed_horizon(sym)
                            completion = set(keys)
                            self._pending_resync_completion[sym] = completion
                            for k in keys:
                                await self._dispatch_to_symbol(k, {**payload, "_resync_completion": completion, "_gap_holds_persisted": gap_holds_persisted})
                        else:
                            self._clear_symbol_resync_state(sym)
                            _key = sym if ":" in sym else f"{sym}:Futures"
                            if ctrl == "resync_gap_unrecovered":
                                self._note_gap_declared(
                                    _key,
                                    payload.get("observed_head_agg_id"),
                                    payload.get("watermark_agg_id"),
                                    persisted=gap_holds_persisted)
                            elif ctrl == "unsubscribed":
                                self._reset_evaluated(_key)
                            # The declaration/unsubscribe above may
                            # have covered an evaluation-failure
                            # interval (HOLD 19080); re-check the
                            # gate now that it settled.
                            self._clear_symbol_resync_state(sym)
                    self.price_queue.task_done()
                    continue

                self._last_tick_at = time.monotonic()
                if isinstance(payload, dict) and payload.get("enq_mono") is not None:
                    try:  # diagnostic only: how long this tick waited in price_queue
                        self._router_lag_s = max(0.0, self._last_tick_at - float(payload["enq_mono"]))
                        self._router_lag_max_s = max(getattr(self, "_router_lag_max_s", 0.0), self._router_lag_s)
                    except (TypeError, ValueError) as _exc:
                        _log_swallowed(log, "alert_service:router_lag", _exc, level=logging.DEBUG)

                # ── استخراج الرمز ──────────────────────────────────────
                if isinstance(payload, dict):
                    symbol = payload.get("symbol", "")
                    market = payload.get("market", "Futures")
                elif isinstance(payload, (list, tuple)) and len(payload) >= 2:
                    symbol = payload[0]
                    market = payload[1] if len(payload) > 1 else "Futures"
                else:
                    self.price_queue.task_done()
                    continue

                symbol_upper = (symbol or '').upper()
                key = f"{symbol_upper}:{market}"
                self._symbol_last_tick[key] = time.monotonic()
                self._note_routed_payload(key, payload)

                # ── تحديث cache للـ WebApp (هنا في Router لا في Worker) ──
                # Single-writer, single-venue: the payload's own venue only,
                # never dual-written into the other venue's key.
                is_replay = isinstance(payload, dict) and bool(payload.get("replay"))
                try:
                    from capitalguard.infrastructure.price_cache import core_cache
                    close_raw = (
                        payload.get("close") if isinstance(payload, dict)
                        else (payload[4] if len(payload) > 4 else payload[3])
                    )
                    if close_raw and not is_replay:
                        # Replay still reaches the worker below, but must not renew the live display cache.
                        # Redis is OFF the live path: the router only records the latest price (a dict write).
                        # _price_cache_flush_loop writes it, with a timeout, so a slow or hung Redis cannot stall ticks.
                        self._price_cache_pending[f"price:{str(market).upper()}:{symbol_upper}"] = float(close_raw)
                except Exception as _exc:
                    _log_swallowed(log, "alert_service:266", _exc, level=logging.WARNING)

                # ── تحقق من وجود triggers لهذا الرمز ─────────────────
                async with self._triggers_lock:
                    has_triggers = bool(self.active_triggers.get(key))

                if not has_triggers and not is_replay and self._paused_symbol(key) is None:
                    # Proven nothing to evaluate: a completed
                    # disposition for the durable watermark cap.
                    self._note_evaluated_payload(key, payload)
                    self.price_queue.task_done()
                    continue

                # ── توجيه للـ Symbol Worker ────────────────────────────
                try:
                    if is_replay:
                        snapshot = self._replay_snapshot_map()
                        horizon = payload.get("_held_replay_ids") \
                            if isinstance(payload, dict) else None
                        if horizon is None:
                            horizon = snapshot.get(key)
                        scope = self._scope_of_key(key)
                        canonical = scope if ":" in scope else f"{scope}:Futures"
                        if horizon is None and canonical in snapshot:
                            horizon = frozenset()  # another key within this known cycle
                        # None is out-of-band, whereas an empty set is a proven
                        # in-cycle horizon containing no eligible trigger IDs.
                        if horizon is not None and not isinstance(horizon, frozenset):
                            horizon = frozenset(e.get("id") if isinstance(e, dict) else e for e in horizon)
                        payload = {**payload, "_routed_replay_horizon": horizon}
                    await self._dispatch_to_symbol(key, payload)
                finally:
                    self.price_queue.task_done()

            except asyncio.CancelledError:
                if _pending_get is not None:
                    _pending_get.cancel()
                log.info("AlertService: Tick Router cancelled.")
                break
            except Exception as _e:
                log.error("AlertService: Router unexpected error. (%s)", type(_e).__name__)

    async def _price_cache_flush_loop(self) -> None:
        """Writes the latest price per symbol to the WebApp cache every PRICE_CACHE_FLUSH_INTERVAL_S.
        Each write is bounded by a timeout. After the first timeout the rest of the cycle is skipped (one warning per
        cycle); the next cycle retries with newer prices. Any other error is logged and the loop continues."""
        while True:
            try:
                from capitalguard.infrastructure.price_cache import core_cache
                await asyncio.sleep(PRICE_CACHE_FLUSH_INTERVAL_S)
                if not self._price_cache_pending:
                    continue
                batch, self._price_cache_pending = self._price_cache_pending, {}
                for key, value in batch.items():
                    try:
                        await asyncio.wait_for(core_cache.set(key, value, ttl=10), PRICE_CACHE_WRITE_TIMEOUT_S)
                    except asyncio.TimeoutError:
                        log.warning("AlertService: price cache write timed out; %d price(s) skipped this cycle.", len(batch))
                        break
                    except Exception as _exc:
                        _log_swallowed(log, "alert_service:price_cache_flush", _exc, level=logging.WARNING)
            except asyncio.CancelledError:
                break
            except Exception as _exc:
                _log_swallowed(log, "alert_service:price_cache_flush_loop", _exc, level=logging.WARNING)
                await asyncio.sleep(1.0)

    def _paused_symbol(self, key: str):
        queue = self._symbol_queues.get(key)
        return queue.trailing_db_pause if isinstance(queue, _SymbolQueue) else None

    def _saturation_pending(self) -> Dict[str, tuple]:
        return self.__dict__.setdefault("_saturation_resync_pending", {})

    def _request_saturation_resync(self, key: str, symbol: str, agg_id) -> bool:
        """Ask the stream to resync from the earliest saturation-dropped id
        not yet covered by an accepted request. Explicit acceptance only:
        "running" (an already-started cycle covers the drop; its
        resync_done is the covering one) clears the pending drop, while
        "launched"/"scheduled" keep it pending — marked awaiting-start —
        until the router routes that cycle's resync_start, so an older
        queued resync_done cannot lift degraded before the replay. A
        raised exception, a missing client/id, or a refusal (removed
        symbol, no watermark, exhausted budget, finishing episode)
        keeps it pending for retry on the next overflow or dispatch.
        Returns True only on explicit acceptance."""
        pending = self._saturation_pending()
        prior = pending.get(symbol)
        earliest = agg_id
        if prior is not None and prior[1] is not None and (earliest is None or prior[1] < earliest):
            earliest = prior[1]
        logged = bool(prior and prior[2])
        if prior is not None and len(prior) > 3 and prior[3]:
            # A launched/scheduled cycle already covers the earliest
            # drop and its success gate must reach the observed head,
            # which includes any later drop recorded here; asking again
            # would only re-report the running cycle and clear the
            # pending drop before its resync_start is routed.
            pending[symbol] = (key, earliest, logged, True)
            return True
        if earliest is not None:
            try:
                _plain, _mkt = (key.split(":", 1) + [None])[:2]
                _streamer = getattr(self, "streamer", None)
                _pick = getattr(_streamer, "client_for_market", None)
                client = _pick(_mkt) if callable(_pick) and _mkt not in (None, "Futures") else getattr(_streamer, "client", None)
                if client is not None:
                    accepted = client.request_resync(_plain, int(earliest))
                    if accepted == "running":
                        pending.pop(symbol, None)
                        return True
                    if accepted in ("launched", "scheduled"):
                        pending[symbol] = (key, earliest, logged, True)
                        return True
            except Exception as _exc:
                if not logged:
                    _log_swallowed(log, "alert_service:resync_request", _exc, level=logging.WARNING)
                    logged = True
        pending[symbol] = (key, earliest, logged, False)
        # Refusal is a recorded debt, not a one-shot ask (HOLD
        # 19089): re-ask on a timer until explicit acceptance, so
        # recovery does not wait for a later tick that may never
        # dispatch (quiet symbol, no triggers) while gated live
        # ticks are consumed. The eventual replay from the
        # earliest pending id covers those gated ticks in order.
        self._ensure_resync_retry(key, symbol)
        return False

    def _ensure_resync_retry(self, key: str, symbol: str) -> None:
        tasks = self.__dict__.setdefault("_resync_retry_tasks", {})
        task = tasks.get(symbol)
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        tasks[symbol] = loop.create_task(
            self._resync_retry_loop(key, symbol),
            name=f"alert-resync-retry:{symbol}")

    async def _resync_retry_loop(self, key: str, symbol: str) -> None:
        try:
            while not getattr(self, "_stopping", False):
                delay = self.__dict__.get(
                    "_resync_retry_seconds", 5.0)
                await asyncio.sleep(max(0.01, float(delay)))
                pending = self._saturation_pending().get(symbol)
                if pending is None or (len(pending) > 3
                                        and pending[3]):
                    return  # accepted or cleared: debt settled
                if pending[1] is None:
                    continue  # no id yet; dispatch fills it
                if self._request_saturation_resync(
                        pending[0], symbol, pending[1]):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as _exc:
            _log_swallowed(log, "alert_service:resync_retry", _exc,
                           level=logging.WARNING)

    # ── Evaluation-failure recovery (HOLD 19080) ───────────────────
    # A swallowed core_evaluate failure used to be safe for the
    # saved mark but neither self-healing nor owner-visible: the
    # tick was consumed, later live ticks kept evaluating, no
    # resync was requested, no degradation was marked, and /ready
    # stayed green. Now the failure itself marks the symbol
    # degraded (owner-only face, /ready red), gates later live
    # ticks behind the failed interval, and asks the stream to
    # re-simulate from that interval through the same resync
    # machinery as a saturation drop. The gate lifts only when
    # the evaluated frontier covers the failed interval; a replay
    # that fails again stays degraded without a request loop
    # (one outstanding request per key, re-asked only for an
    # earlier interval or by the saturation retry on dispatch).

    def _note_core_eval_failure(self, key: str, payload: Any) -> None:
        scope = self._scope_of_key(key)
        interval = self._payload_agg_interval(payload)
        start, end = interval if interval is not None else (None, None)
        pending = self.__dict__.setdefault("_eval_failure_pending", {})
        if interval is None:
            # Unsequenced failure: no agg id, so no frontier can
            # ever prove it covered. It is recorded apart from the
            # sequenced interval and never cleared by that range
            # reaching its end (HOLD 19089); only unsubscribe,
            # which ends the sequence, clears it.
            self.__dict__.setdefault(
                "_eval_failure_unsequenced", set()).add(key)
        prior = pending.get(key)
        request_from = None
        if prior is None:
            pending[key] = (start, end)
            request_from = start
            log.error(
                "AlertService: %s evaluation failed over agg interval "
                "%s-%s; symbol degraded for the owner and resync "
                "requested for re-simulation in order.",
                key, start, end)
        else:
            prior_start, prior_end = prior
            merged_start = None if (start is None
                                    or prior_start is None) \
                else min(start, prior_start)
            merged_end = end if prior_end is None else (
                prior_end if end is None else max(end, prior_end))
            pending[key] = (merged_start, merged_end)
            if start is not None and prior_start is not None \
                    and start < prior_start:
                request_from = start
        self._degraded_symbols.add(scope)
        self._worker_degraded.add(key)
        if request_from is not None or prior is None:
            self._request_saturation_resync(key, scope, request_from)

    def _eval_failure_outstanding(self, key: str) -> bool:
        """True while a failed interval for ``key`` is not yet
        covered by the evaluated frontier. Coverage prunes the
        record; an unsequenced failure has no frontier proof and
        stays outstanding until unsubscribe ends the sequence."""
        if key in self.__dict__.get(
                "_eval_failure_unsequenced", ()):
            return True
        pending = self.__dict__.get("_eval_failure_pending") or {}
        entry = pending.get(key)
        if entry is None:
            return False
        _start, end = entry
        if end is not None:
            frontier = self._evaluated_frontier(key)
            if frontier is not None and frontier >= end:
                pending.pop(key, None)
                return False
        return True

    def _eval_failure_outstanding_scope(self, scope) -> bool:
        keys = set(self.__dict__.get("_eval_failure_pending") or {})
        keys |= set(self.__dict__.get(
            "_eval_failure_unsequenced", ()))
        return any(self._scope_of_key(k) == scope
                   and self._eval_failure_outstanding(k)
                   for k in keys)

    def _maybe_clear_eval_failure_gate(self, key: str, scope,
                                       had_record: bool) -> None:
        """After a resync control's done() settled its interval
        (a declared gap settles in done(), after the gate check),
        lift this worker's gate if the failed interval is now
        covered and no other gate debt stands. Only a key that
        had a failure record before done() is touched: generic
        gate clearing belongs to the completion-token path, never
        to this helper. Unsubscribe ends the sequence (done()
        already dropped the record), so it clears like a covered
        interval."""
        if not had_record:
            return
        if self._eval_failure_outstanding(key):
            return
        if scope in self._saturation_pending() \
                or scope in self.__dict__.get(
                    "_hold_persist_blocked_symbols", ()) \
                or scope in self.__dict__.get("_legacy_gap_scopes", {}) \
                or scope in self.__dict__.get("_boot_gap_scopes", {}):
            return
        self._worker_degraded.discard(key)
        if scope not in self._pending_resync_completion \
                and not self._eval_failure_outstanding_scope(scope):
            self._degraded_symbols.discard(scope)

    # ── Evaluated frontier (durable watermark cap, HOLD 19065) ──────

    def _evaluated_lock_get(self) -> threading.Lock:
        lock = self.__dict__.get("_evaluated_lock")
        if lock is None:
            lock = self.__dict__.setdefault(
                "_evaluated_lock", threading.Lock())
        return lock

    @staticmethod
    def _payload_agg_interval(payload: Any):
        """Agg id interval a tick payload covers, or None for controls
        and unsequenced payloads. A collapsed window covers
        [agg_id - window + 1, agg_id]; a leg segment carries its leg's
        last id and leg count, so its interval is the leg's."""
        if not isinstance(payload, dict) or payload.get("control"):
            return None
        agg_id = payload.get("agg_id")
        if type(agg_id) is not int:
            return None
        window = payload.get("window")
        if type(window) is int and window > 0:
            return (agg_id - window + 1, agg_id)
        return (agg_id, agg_id)

    def _note_routed_payload(self, key: str, payload: Any) -> None:
        """First payload routed for a key in this process sets the
        frontier base just below its interval: everything before it
        was never this process's to evaluate (subscription seed or
        restored watermark). Held-replay points are old ids and never
        set the base -- the live frontier must not stick behind them."""
        try:
            interval = self._payload_agg_interval(payload)
            if interval is None or not isinstance(payload, dict) \
                    or payload.get("_held_replay_ids") is not None:
                return
            with self._evaluated_lock_get():
                state = self.__dict__.setdefault("_evaluated_state", {})
                if key not in state:
                    state[key] = [interval[0] - 1, {}]
        except Exception as _exc:
            _log_swallowed(log, "alert_service:evaluated_routed", _exc,
                           level=logging.WARNING)

    @staticmethod
    def _merge_evaluated_interval(entry, start: int, end: int) -> None:
        """Merge a settled interval into [frontier, pending]; the
        frontier advances only contiguously, so a later completion
        can never jump an unevaluated gap. Caller holds the lock."""
        frontier, pending = entry
        if end <= frontier:
            return
        start = max(start, frontier + 1)
        for s0, e0 in list(pending.items()):
            if s0 <= end + 1 and start <= e0 + 1:
                start = min(start, s0)
                end = max(end, e0)
                del pending[s0]
        pending[start] = end
        while True:
            nxt = [s0 for s0 in pending if s0 <= frontier + 1]
            if not nxt:
                break
            s0 = min(nxt)
            frontier = max(frontier, pending.pop(s0))
        entry[0] = frontier

    def _note_evaluated_interval(self, key: str, start: Any,
                                 end: Any) -> None:
        """Record a completed disposition interval; the frontier
        advances only contiguously, so a later completion can never
        jump an unevaluated gap (gated/saturation drop, failed tick).
        Completed intervals merge, bounding memory while a gap is open."""
        if type(start) is not int or type(end) is not int or end < start:
            return
        try:
            with self._evaluated_lock_get():
                state = self.__dict__.setdefault("_evaluated_state", {})
                entry = state.get(key)
                if entry is None:
                    entry = state[key] = [start - 1, {}]
                self._merge_evaluated_interval(entry, start, end)
                # Buffer the evaluated action row for the production
                # result writer -- unless this tick already staged
                # individual per-transition result rows inside their
                # lifecycle transactions for exactly this interval:
                # those rows are the actual results, and no merged
                # receipt (or duplicate evaluated row) is added.
                # Drained only after the checkpoint transaction
                # covering it commits.
                ctx = _TICK_CONTEXT.get()
                staged = bool(
                    ctx is not None and ctx.get("key") == key
                    and ctx.get("agg_start") == start
                    and ctx.get("agg_end") == end
                    and ctx.get("transitions")
                    and ctx.get("checkpoint_service_id") == id(self))
                if staged:
                    # Consume the tick context: a later note of the
                    # same bounds (replay) must buffer its own
                    # evaluated row, not reuse this tick's staging.
                    ctx["transitions"] = []
                if not staged:
                    buffer = self.__dict__.setdefault(
                        "_evaluation_result_buffer", {})
                    records = buffer.setdefault(key, [])
                    record = {
                        "agg_start": start, "agg_end": end,
                        "transition_key": f"evaluated:{start}-{end}",
                        "subject_type": "path", "subject_id": None,
                        "event_id": None, "action": "evaluated",
                        "result_status": "evaluated", "payload": {}}
                    if record not in records:
                        records.append(record)
            self._schedule_evaluation_checkpoint_flush()
        except Exception as _exc:
            _log_swallowed(log, "alert_service:evaluated_interval", _exc,
                           level=logging.WARNING)

    def _note_evaluated_payload(self, key: str, payload: Any) -> None:
        interval = self._payload_agg_interval(payload)
        if interval is None:
            return
        if isinstance(payload, dict) \
                and payload.get("_held_replay_ids") is not None \
                and key not in self.__dict__.get("_evaluated_state", {}):
            return  # old held ids never create the live frontier
        self._note_evaluated_interval(key, interval[0], interval[1])

    def _note_gap_declared(self, key: str, head: Any,
                           watermark: Any = None,
                           persisted: bool = False) -> None:
        """A declared unrecovered gap is a final disposition only
        over a durable, connected hold (HOLD 19073): the hold write
        must have landed (``persisted``) and the declared bounds
        must connect to the previous mark -- the settled interval
        is (watermark, head], merged like any evaluated interval,
        so an unevaluated interval before the watermark keeps the
        frontier behind until it is evaluated, and a failed hold
        write leaves the frontier (and the saved mark) behind the
        gap entirely. Unbounded declarations settle nothing."""
        if not persisted or type(head) is not int \
                or type(watermark) is not int or watermark > head:
            return
        try:
            with self._evaluated_lock_get():
                state = self.__dict__.setdefault("_evaluated_state", {})
                entry = state.get(key)
                if entry is None:
                    # No routed tick this process: the declaration's
                    # watermark is the previous durable mark.
                    entry = state[key] = [watermark, {}]
                if head > watermark:
                    self._merge_evaluated_interval(
                        entry, watermark + 1, head)
        except Exception as _exc:
            _log_swallowed(log, "alert_service:evaluated_gap", _exc,
                           level=logging.WARNING)

    def _reset_evaluated(self, key: str) -> None:
        """Unsubscribe ends the sequence for this key; a later re-add
        seeds fresh and must not stick behind the old frontier."""
        with self._evaluated_lock_get():
            self.__dict__.get("_evaluated_state", {}).pop(key, None)
        self.__dict__.get("_eval_failure_pending", {}).pop(key, None)
        self.__dict__.get(
            "_eval_failure_unsequenced", set()).discard(key)

    def _evaluated_frontier(self, key: str):
        with self._evaluated_lock_get():
            entry = self.__dict__.get("_evaluated_state", {}).get(key)
            return entry[0] if entry is not None else None


    # ── Durable evaluation checkpoints (architecture phase 2) ──────

    def _checkpoint_thread_lock_get(self) -> threading.Lock:
        # setdefault is atomic: concurrent bare-object callers all
        # receive the one lock that won insertion.
        return self.__dict__.setdefault(
            "_evaluation_checkpoint_thread_lock", threading.Lock())

    def _schedule_evaluation_checkpoint_flush(self) -> None:
        """Wake the coalescing checkpoint/lease thread; never blocks
        caller.  The thread renews held leases even when the shadow
        log is off (ownership is independent of it), and flushes
        checkpoints only when checkpointing itself is wired."""
        if self.__dict__.get("_stopping"):
            return  # stop() joins the thread; never start one past it
        if not self.__dict__.get("_evaluation_checkpoint_enabled"):
            return
        checkpoint_wired = self._evaluation_checkpoint_wired()
        if not checkpoint_wired and not self._lease_grants() \
                and not self.__dict__.get("_worker_lease_dropped"):
            # Nothing to flush (shadow off), no lease to renew and
            # no lease-blocked drop awaiting re-acquisition.
            return
        # Creation is serialized against stop() setting _stopping
        # (same lock) and against concurrent schedulers: exactly
        # one thread is ever created, and none after stop() has
        # begun -- a scheduler that passed the checks above while
        # stop() ran re-checks _stopping inside the lock.  The
        # loop's steps never take this lock, so starting the
        # thread inside it cannot deadlock.
        with self._checkpoint_thread_lock_get():
            if self.__dict__.get("_stopping"):
                return
            wake = self.__dict__.setdefault(
                "_evaluation_checkpoint_wake", threading.Event())
            thread = self.__dict__.get(
                "_evaluation_checkpoint_thread")
            if thread is not None and thread.is_alive():
                # Shadow off: renewal/retry run on the loop's own
                # timer.  Waking it per evaluated interval only
                # churned the thread (and, before due-only
                # renewal, wrote a lease renewal + commit per
                # tick).
                if checkpoint_wired:
                    wake.set()
                return
            wake.set()
            thread = threading.Thread(
                target=self._evaluation_checkpoint_loop,
                name="evaluation-checkpoints", daemon=True)
            self.__dict__["_evaluation_checkpoint_thread"] = thread
            thread.start()

    def _evaluation_checkpoint_loop(self) -> None:
        wake = self.__dict__["_evaluation_checkpoint_wake"]
        while not self.__dict__.get("_stopping"):
            # Renew interval (5s) against the lease TTL (15s): a
            # live worker's lease never lapses under it, and a
            # renewal failure stops that symbol accepting new work
            # at once.  Each step is isolated: a renewal failure
            # never skips the flush, and neither skips releasing a
            # retired symbol's lease.  _stopping is re-checked
            # between steps (reviewer 20361): a step blocked past
            # stop()'s bounded join must be the last one -- falling
            # through to release-idle after stop has begun would
            # release leases under a declared degraded/incomplete
            # stop and invite the next owner in before a retry
            # stop() joins this thread.
            # Wake at the next due renewal/retry, not a full
            # interval after it: a blocked drop's retry cadence
            # and a grant's renewal stamp bound the wait.
            _interval = float(DEFAULT_RENEW_INTERVAL_SECONDS)
            _timeout = _interval
            _now = time.monotonic()
            for _stamped in (self.__dict__.get(
                    "_worker_lease_renewed_mono") or {}).values():
                _timeout = min(_timeout, max(
                    0.05, _stamped + _interval - _now))
            for _key in (self.__dict__.get(
                    "_worker_lease_dropped") or {}):
                _until = (self.__dict__.get(
                    "_worker_lease_blocked_until") or {}).get(_key)
                if _until is not None:
                    _timeout = min(_timeout, max(0.05, _until - _now))
            wake.wait(timeout=_timeout)
            wake.clear()
            if self.__dict__.get("_stopping"):
                break
            if not self._worker_lease_wired():
                if self.__dict__.get("_stopping"):
                    break
                # Ownership switch off / wiring removed after the
                # thread started: release every lease so a wired
                # owner can take over, and write nothing else.  The
                # shadow kill switch alone never lands here: lease
                # renewal continues with the shadow off, and only
                # the checkpoint flush step self-gates on it.
                try:
                    self._release_all_worker_leases()
                except Exception as _exc:
                    _log_swallowed(
                        log, "alert_service:lease_release_unwired",
                        _exc, level=logging.WARNING)
                continue
            for step, name in (
                    (lambda: self._renew_worker_leases(
                        only_due=True), "lease_renew"),
                    (self._flush_evaluation_checkpoints,
                     "checkpoint_flush"),
                    (self._release_idle_worker_leases,
                     "lease_release"),
                    (self._retry_blocked_worker_leases,
                     "lease_retry")):
                if self.__dict__.get("_stopping"):
                    break
                try:
                    step()
                except Exception as _exc:
                    _log_swallowed(
                        log, f"alert_service:{name}", _exc,
                        level=logging.WARNING)

    def _join_evaluation_checkpoint_thread(self, timeout) -> bool:
        """Bounded join of the checkpoint thread during stop().

        The loop renews/flushes/releases leases on its own sessions
        and commits them; returning from stop() while it is still
        mid-step lets the caller close sessions/engine under an
        in-flight commit (the teardown close()/commit() race).
        stop() sets _stopping and wakes the loop first, so an idle
        thread exits at once and a busy one exits after its current
        step; a thread still alive past the bound is named, never
        waited on forever.  False is a declared degradation, not a
        completed stop: the stuck thread may still commit after
        stop() returns, so stop() must not release leases (inviting
        the next owner under a possibly-committing predecessor) and
        must not claim completion.  The stuck state stays named in
        owner diagnostics until a later stop() joins the thread."""
        # Read under the creation lock: stop() set _stopping under
        # the same lock, so the thread seen here is the only one
        # that can exist -- no scheduler can create another after.
        with self._checkpoint_thread_lock_get():
            thread = self.__dict__.get(
                "_evaluation_checkpoint_thread")
        if thread is None or not thread.is_alive() \
                or thread is threading.current_thread():
            self.__dict__["_stop_checkpoint_thread_stuck"] = False
            return True
        thread.join(timeout=max(0.05, float(timeout)))
        if thread.is_alive():
            self.__dict__["_stop_checkpoint_thread_stuck"] = True
            errors = self.__dict__.setdefault("_stop_drain_errors", [])
            named = "stop_checkpoint_thread_join_timeout"
            if named not in errors:
                errors.append(named)
            # Declared degradation, not a silent pass (reviewer
            # 20342): the stop is incomplete while this thread
            # can still commit renew/flush/release steps, and
            # stop() must not release leases under it or report
            # a clean completion.
            self.__dict__["_stop_degraded"] = True
            self.__dict__["_stop_complete"] = False
            log.error(
                "AlertService: %s -- checkpoint thread did not exit "
                "inside the bounded join; stop is declared "
                "degraded/incomplete, leases are not released "
                "under the stuck thread (they expire by TTL), "
                "and its in-flight commit may still land.", named)
            return False
        self.__dict__["_stop_checkpoint_thread_stuck"] = False
        return True

    def _worker_lease_wired(self) -> bool:
        """True when worker ownership/fencing is wired live,
        INDEPENDENT of EVENT_LOG_SHADOW_ENABLED: the ownership
        switch is on (hardcoded on in production; no env flag) and
        either a session factory is injected (tests) or start()'s
        live runner built the streamer (it sets
        ``_worker_lease_live_started`` before the streamer starts,
        whatever the shadow switch says), so turning the shadow
        off stops checkpoint staging/advance only, never lease
        acquisition, renewal or fencing, and a second process
        still cannot steal a live symbol.  A bare service with
        neither -- including a unit stub that merely assigned a
        real PriceStreamer by hand -- keeps the pre-lease
        behaviour instead of reaching for a database it was never
        wired to or being fenced by another process's lease."""
        if not self.__dict__.get("_evaluation_checkpoint_enabled"):
            return False
        if self.__dict__.get(
                "_evaluation_checkpoint_session_factory") is not None:
            return True
        return bool(self.__dict__.get(
            "_worker_lease_live_started"))

    def _evaluation_checkpoint_wired(self) -> bool:
        """True when result staging/checkpoint advance is wired:
        the checkpoint switch is on and either a session factory is
        injected or the phase-1 shadow log is enabled (verified
        batches exist to advance over).  With the shadow kill
        switch off, lifecycle commits stage no result rows and the
        marker does not move -- but ownership/fencing above stays
        wired and every tick write is still fenced."""
        if not self.__dict__.get("_evaluation_checkpoint_enabled"):
            return False
        if self.__dict__.get(
                "_evaluation_checkpoint_session_factory") is not None:
            return True
        streamer = self.__dict__.get("streamer") or self.__dict__.get(
            "_streamer_arg")
        shadow = getattr(streamer, "event_log_shadow", None)
        if shadow is None:
            return False
        # EventLogShadowWriter.enabled is a bool property (the kill
        # switch), not a method: a disabled writer exists beside the
        # live path and must not count as wired, or result rows are
        # staged while the shadow is off.
        enabled = getattr(shadow, "enabled", False)
        try:
            return bool(enabled() if callable(enabled) else enabled)
        except Exception as _exc:
            _log_swallowed(log, "alert_service:checkpoint_wired", _exc,
                           level=logging.WARNING)
            return False

    def _checkpoint_session_factory(self, session_factory=None):
        if session_factory is not None:
            return session_factory
        factory = self.__dict__.get(
            "_evaluation_checkpoint_session_factory")
        if factory is None:
            from capitalguard.infrastructure.db.uow import _session_factory
            factory = _session_factory
        return factory

    # -- Worker lease ownership (audit 4.5, wired live) ------------

    def _lease_owner_id(self) -> str:
        owner = self.__dict__.get("_worker_lease_owner_id")
        if not owner:
            owner = f"alert:{self.__dict__.setdefault('_instance_id', uuid.uuid4().hex)}"
            self.__dict__["_worker_lease_owner_id"] = owner
        return owner

    def _lease_grants(self) -> Dict[str, Any]:
        return self.__dict__.setdefault("_worker_lease_grants", {})

    @staticmethod
    def _checkpoint_key_for(key: str):
        from capitalguard.application.services.evaluation_checkpoint import (
            CheckpointKey)
        symbol, _, market = key.partition(":")
        return CheckpointKey("binance", market or "Futures", symbol)

    def _note_lease_blocked(self, key: str, outcome: str) -> None:
        """Name a lease failure owner-visible, block only this
        symbol, and throttle re-acquisition to the renew interval:
        a held/expired/fenced symbol retries on that cadence (the
        owner may release or expire), never per tick, and never by
        stealing or by requesting catch-up for a path another live
        owner is evaluating."""
        outcomes = self.__dict__.setdefault(
            "_evaluation_checkpoint_outcomes", {})
        outcomes[key] = outcome
        self.__dict__.setdefault(
            "_evaluation_checkpoint_blocked", set()).add(key)
        self.__dict__.setdefault(
            "_worker_lease_blocked_until", {})[key] = (
                time.monotonic()
                + float(DEFAULT_RENEW_INTERVAL_SECONDS))

    def _drop_lease_grant(self, key: str) -> None:
        self._lease_grants().pop(key, None)
        self.__dict__.setdefault(
            "_evaluation_checkpoint_generations", {}).pop(key, None)
        self.__dict__.setdefault(
            "_worker_lease_renewed_mono", {}).pop(key, None)

    def _stamp_lease_renewed(self, key: str) -> None:
        self.__dict__.setdefault(
            "_worker_lease_renewed_mono", {})[key] = time.monotonic()

    def _revoked_generation(self, key: str):
        return self.__dict__.get(
            "_worker_lease_revoked_generations", {}).get(key)

    def _revoke_lease_grant(self, key: str, generation) -> None:
        """Renewal failed: stop this symbol at once.  The grant is
        dropped and its generation revoked, so neither the tick
        fast path, nor adoption of our own still-unexpired lease
        row, nor an in-flight write verification can evaluate or
        commit under the unrenewed generation.  Work resumes only
        under a fresh acquisition at a higher generation."""
        if type(generation) is int:
            self.__dict__.setdefault(
                "_worker_lease_revoked_generations", {})[key] = generation
        self._drop_lease_grant(key)

    def _clear_revoked_if_newer(self, key: str, generation) -> None:
        revoked = self._revoked_generation(key)
        if revoked is not None and type(generation) is int \
                and generation > revoked:
            self.__dict__.get(
                "_worker_lease_revoked_generations", {}).pop(key, None)

    def _adopt_own_lease(self, key, ck, factory):
        """Adopt a lease already held by THIS process instance.

        Acquisition commit outcome can be ambiguous (landed but
        reported failed): the lease row then names our unique
        owner id while no grant is remembered, and a plain
        re-acquire is refused as held -- by ourselves.  Adoption
        is sound only because the owner id is unique to this
        instance and ``verify_fencing`` proves owner+generation+
        active+unexpired in the database clock before the grant
        is remembered.  A generation revoked by a renewal failure
        is never adopted back, however unexpired its row still is:
        renewal did not land, so that generation evaluates nothing
        more.  Returns the generation or None."""
        from capitalguard.application.services.worker_lease import (
            LeaseGrant, shard_key_for)
        session = factory()
        try:
            row = WorkerLeaseStore().get(session, ck)
            if row is None or row.owner_id != self._lease_owner_id() \
                    or row.state != "active" \
                    or row.generation == self._revoked_generation(key):
                session.rollback()
                return None
            generation = WorkerLeaseStore().verify_fencing(
                session, ck, self._lease_owner_id(), row.generation)
            grant = LeaseGrant(
                ck, self._lease_owner_id(), generation,
                row.assignment_epoch, shard_key_for(ck))
            session.rollback()
        except Exception:
            try:
                session.rollback()
            except Exception as _rb_exc:
                _log_swallowed(
                    log, "alert_service:lease_adopt_rollback",
                    _rb_exc, level=logging.WARNING)
            return None
        finally:
            session.close()
        self._lease_grants()[key] = grant
        self.__dict__.setdefault(
            "_evaluation_checkpoint_generations", {})[key] = generation
        self._stamp_lease_renewed(key)
        self._clear_revoked_if_newer(key, generation)
        self.__dict__.setdefault(
            "_evaluation_checkpoint_blocked", set()).discard(key)
        self.__dict__.setdefault(
            "_worker_lease_blocked_until", {}).pop(key, None)
        return generation

    def _ensure_checkpoint_generation(self, key, ck,
                                      session_factory=None) -> int:
        """This process's lease generation for ``key``, acquired
        exactly once and shared by the symbol worker, lifecycle
        staging and the flush thread (the lock is held across
        check+acquire+remember, so the paths can never acquire two
        generations and fence each other).

        Acquisition is the lease CAS, never the old unconditional
        checkpoint raise: it succeeds only when the path is
        absent, expired by the database clock, or evacuated, and
        only the winner raises the one fencing generation.  A live
        owner is never stolen from -- ``LeaseHeldError`` names the
        holder, blocks only this symbol, and raises so the caller
        does not evaluate/write under no ownership.  Only a
        committed acquisition (or a verified adoption of our own
        lease after an ambiguous commit) is remembered."""
        generations = self.__dict__.setdefault(
            "_evaluation_checkpoint_generations", {})
        grants = self._lease_grants()
        lock = self.__dict__.setdefault(
            "_evaluation_checkpoint_generation_lock", threading.Lock())
        with lock:
            grant = grants.get(key)
            if grant is not None:
                if grant.generation == self._revoked_generation(key):
                    # Renewal failed after this grant was remembered
                    # (or it was re-seeded): the unrenewed
                    # generation evaluates/writes nothing more.
                    self._drop_lease_grant(key)
                    self._note_lease_blocked(
                        key, "lease_renewal_failed")
                    raise LeaseHeldError(
                        ck, self._lease_owner_id(), grant.generation,
                        "renewal_revoked")
                return grant.generation
            generation = generations.get(key)
            if generation is not None:
                if generation == self._revoked_generation(key):
                    self._drop_lease_grant(key)
                    self._note_lease_blocked(
                        key, "lease_renewal_failed")
                    raise LeaseHeldError(
                        ck, self._lease_owner_id(), generation,
                        "renewal_revoked")
                # A generation remembered without a grant (seeded
                # state): the fence check in the write transaction
                # decides; acquiring here would mint a new
                # generation over a possibly-live owner.
                return generation
            if self.__dict__.get("_stopping"):
                raise LeaseHeldError(ck, None, None, "stopping")
            blocked_until = self.__dict__.get(
                "_worker_lease_blocked_until", {}).get(key)
            if blocked_until is not None \
                    and time.monotonic() < blocked_until:
                raise LeaseHeldError(ck, None, None, "retry_backoff")
            factory = self._checkpoint_session_factory(session_factory)
            session = factory()
            try:
                grant = WorkerLeaseStore().acquire(
                    session, ck, self._lease_owner_id(),
                    ttl_seconds=DEFAULT_LEASE_TTL_SECONDS)
                session.commit()
            except LeaseHeldError as exc:
                try:
                    session.rollback()
                except Exception as _rb_exc:
                    _log_swallowed(
                        log, "alert_service:lease_acquire_rollback",
                        _rb_exc, level=logging.WARNING)
                session.close()
                adopted = self._adopt_own_lease(key, ck, factory)
                if adopted is not None:
                    # Renewal thread is part of holding the lease,
                    # adopted grants included.
                    self._schedule_evaluation_checkpoint_flush()
                    return adopted
                # Typed lease fields only, extracted before the log
                # call: the raw exception never reaches a log record
                # (typed-logging guard), its owner/generation/state
                # are the owner-visible diagnosis.
                held_owner = exc.owner_id
                held_generation = exc.generation
                held_state = exc.state
                self._note_lease_blocked(
                    key,
                    f"lease_held:owner={held_owner}"
                    f":generation={held_generation}"
                    f":state={held_state}")
                log.error(
                    "AlertService: %s lease held by %s at generation "
                    "%s (%s); this symbol does not evaluate here, "
                    "other symbols continue.",
                    key, held_owner, held_generation, held_state)
                raise
            except Exception:
                try:
                    session.rollback()
                except Exception as _rb_exc:
                    _log_swallowed(
                        log, "alert_service:lease_acquire_rollback",
                        _rb_exc, level=logging.WARNING)
                raise
            finally:
                session.close()
            grants[key] = grant
            generations[key] = grant.generation
            self._stamp_lease_renewed(key)
            self._clear_revoked_if_newer(key, grant.generation)
            self.__dict__.setdefault(
                "_evaluation_checkpoint_blocked", set()).discard(key)
            self.__dict__.setdefault(
                "_worker_lease_blocked_until", {}).pop(key, None)
            generation = grant.generation
        # Renewal/flush thread running is part of holding the
        # lease: without it the lease would lapse under a live
        # worker after the TTL.
        self._schedule_evaluation_checkpoint_flush()
        return generation

    def _renew_worker_leases(self, session_factory=None,
                             only_due: bool = False) -> Dict[str, str]:
        """Renew every held lease (database-clock CAS on
        owner+generation).  Per-symbol isolation: ANY renewal
        failure -- CAS refusal or a transient DB error, including
        an ambiguous commit -- revokes only that symbol's grant at
        once, names it, and stops it accepting new work; it never
        keeps evaluating under the unrenewed generation until the
        TTL, and that generation is never adopted back.  Every
        other symbol renews and keeps evaluating.  Work for the
        revoked symbol resumes only under a fresh acquisition at
        a higher generation after the lease row expires or is
        released.  A session-close failure is likewise isolated
        to its symbol (logged, never escaping the loop): it does
        not change the already-decided outcome -- a committed
        renewal stands -- and never skips the remaining symbols."""
        outcomes: Dict[str, str] = {}
        factory = self._checkpoint_session_factory(session_factory)
        for key, grant in list(self._lease_grants().items()):
            if only_due:
                # The flush thread wakes per evaluated interval;
                # renewal is due only on the renew interval since
                # acquisition/last renewal, never per tick.  A
                # grant with no stamp (seeded state) is due now.
                stamped = self.__dict__.get(
                    "_worker_lease_renewed_mono", {}).get(key)
                if stamped is not None and time.monotonic() - stamped \
                        < float(DEFAULT_RENEW_INTERVAL_SECONDS):
                    continue
            session = None
            try:
                session = factory()
                WorkerLeaseStore().renew(
                    session, grant.key, grant.owner_id,
                    grant.generation,
                    ttl_seconds=DEFAULT_LEASE_TTL_SECONDS)
                session.commit()
                self._stamp_lease_renewed(key)
                outcomes[key] = "lease_renewed"
                # Proven ownership lifts any earlier block on this
                # symbol; acceptance resumes under the same grant.
                self.__dict__.setdefault(
                    "_evaluation_checkpoint_blocked", set()).discard(key)
                self.__dict__.setdefault(
                    "_worker_lease_blocked_until", {}).pop(key, None)
            except LeaseRenewalFailed:
                if session is not None:
                    try:
                        session.rollback()
                    except Exception as _rb_exc:
                        _log_swallowed(
                            log, "alert_service:lease_renew_rollback",
                            _rb_exc, level=logging.WARNING)
                outcomes[key] = "lease_renewal_failed"
                current = self._lease_grants().get(key)
                if current is not None and \
                        current.generation == grant.generation:
                    self._revoke_lease_grant(key, grant.generation)
                    self._note_lease_blocked(
                        key, "lease_renewal_failed")
                log.error(
                    "AlertService: %s lease renewal failed at "
                    "generation %s; symbol stops accepting new "
                    "work here, other symbols continue.",
                    key, grant.generation)
            except Exception as _exc:
                if session is not None:
                    try:
                        session.rollback()
                    except Exception as _rb_exc:
                        _log_swallowed(
                            log, "alert_service:lease_renew_rollback",
                            _rb_exc, level=logging.WARNING)
                outcomes[key] = f"lease_renew_error:{type(_exc).__name__}"
                current = self._lease_grants().get(key)
                if current is not None and \
                        current.generation == grant.generation:
                    # Transient DB error: renewal did not provably
                    # land, so the grant is revoked immediately --
                    # not kept until TTL (worker_lease contract:
                    # renewal failure stops new work at once).
                    self._revoke_lease_grant(key, grant.generation)
                    self._note_lease_blocked(key, outcomes[key])
                log.error(
                    "AlertService: %s lease renewal error %s at "
                    "generation %s; grant revoked, symbol stops "
                    "accepting new work here, other symbols "
                    "continue.", key, type(_exc).__name__,
                    grant.generation)
            finally:
                if session is not None:
                    try:
                        session.close()
                    except Exception as _close_exc:
                        _log_swallowed(
                            log, "alert_service:lease_renew_close",
                            _close_exc, level=logging.WARNING)
        return outcomes

    def _release_worker_lease(self, key: str,
                              session_factory=None) -> bool:
        """Release this symbol's lease (retired worker / stopping
        process) so the next owner acquires at once at a higher
        generation.  Best-effort and named: a DB failure leaves
        the lease to expire by TTL, never blocks shutdown, and
        the grant is dropped either way so this process accepts
        no new work for the symbol."""
        grant = self._lease_grants().get(key)
        if grant is None:
            return False
        factory = self._checkpoint_session_factory(session_factory)
        released = False
        session = factory()
        try:
            released = WorkerLeaseStore().release(
                session, grant.key, grant.owner_id, grant.generation)
            session.commit()
        except Exception as _exc:
            try:
                session.rollback()
            except Exception as _rb_exc:
                _log_swallowed(
                    log, "alert_service:lease_release_rollback",
                    _rb_exc, level=logging.WARNING)
            self.__dict__.setdefault(
                "_evaluation_checkpoint_outcomes", {})[key] = (
                    f"lease_release_error:{type(_exc).__name__}")
            _log_swallowed(
                log, "alert_service:lease_release", _exc,
                level=logging.WARNING)
        finally:
            session.close()
        self._drop_lease_grant(key)
        if released:
            self.__dict__.setdefault(
                "_evaluation_checkpoint_outcomes", {})[key] = (
                    "lease_released")
        return released

    def _release_idle_worker_leases(self, session_factory=None) -> list:
        """Release leases of retired symbol workers whose evaluated
        frontier is already flushed: an idle symbol must not block
        the next owner indefinitely through renewal, and releasing
        before the flush would strand the marker.  A symbol with a
        live worker, buffered results, or an unflushed frontier
        keeps (and renews) its lease -- while checkpointing is
        wired.  With the shadow off there is no marker to strand
        and the frontier will never flush, so a retired symbol's
        lease releases on retirement alone (buffer/frontier stay
        in memory; a later flush re-acquires before advancing)."""
        workers = self.__dict__.get("_symbol_workers")
        if workers is None:
            return []
        released = []
        checkpoint_wired = self._evaluation_checkpoint_wired()
        buffer = self.__dict__.get("_evaluation_result_buffer", {})
        flushed = self.__dict__.get("_checkpoint_flushed_frontier", {})
        with self._evaluated_lock_get():
            frontiers = {
                k: entry[0] for k, entry in
                self.__dict__.get("_evaluated_state", {}).items()
                if entry and type(entry[0]) is int}
        for key in list(self._lease_grants()):
            if key in workers:
                continue
            if key in (self.__dict__.get(
                    "_worker_lease_dropped") or {}) \
                    or self._lease_resync_outstanding(key):
                # A lease-blocked drop still owes re-simulation
                # under this ownership; releasing now would strand
                # it behind the next owner's live price.
                continue
            if checkpoint_wired and buffer.get(key):
                continue
            if checkpoint_wired and \
                    frontiers.get(key, -1) > flushed.get(key, -1):
                continue
            if self._release_worker_lease(key, session_factory):
                released.append(key)
        return released

    def _release_all_worker_leases(self, session_factory=None) -> Dict[str, bool]:
        """Release every held lease in ONE transaction: shutdown
        makes a single bounded DB attempt however many symbols are
        held, never one connection wait per symbol.  Each release
        is its own owner+generation CAS; a DB failure rolls the
        batch back and every lease is left to expire by TTL, named
        per symbol.  Grants are dropped either way."""
        grants = dict(self._lease_grants())
        if not grants:
            return {}
        factory = self._checkpoint_session_factory(session_factory)
        released: Dict[str, bool] = {}
        session = factory()
        try:
            for key, grant in grants.items():
                released[key] = WorkerLeaseStore().release(
                    session, grant.key, grant.owner_id,
                    grant.generation)
            session.commit()
        except Exception as _exc:
            try:
                session.rollback()
            except Exception as _rb_exc:
                _log_swallowed(
                    log, "alert_service:lease_release_rollback",
                    _rb_exc, level=logging.WARNING)
            released = {key: False for key in grants}
            for key in grants:
                self.__dict__.setdefault(
                    "_evaluation_checkpoint_outcomes", {})[key] = (
                        f"lease_release_error:{type(_exc).__name__}")
            _log_swallowed(
                log, "alert_service:lease_release_all", _exc,
                level=logging.WARNING)
        finally:
            session.close()
        for key, done in released.items():
            self._drop_lease_grant(key)
            if done:
                self.__dict__.setdefault(
                    "_evaluation_checkpoint_outcomes", {})[key] = (
                        "lease_released")
        return released

    def _held_lease_generation(self, key: str):
        """This process's remembered lease generation for ``key``
        (grant first, then a seeded generation), or None."""
        grant = self._lease_grants().get(key)
        if grant is not None:
            return grant.generation
        return self.__dict__.get(
            "_evaluation_checkpoint_generations", {}).get(key)

    def _note_fence_unwired(self, key: str, generation) -> None:
        self.__dict__.setdefault(
            "_evaluation_checkpoint_outcomes", {})[key] = (
                f"lease_fence_unwired:checkpoint_disabled"
                f":generation={generation}")

    def _tick_checkpoint_key(self, obj, *, require_wired=True):
        """(key, CheckpointKey, ctx) when this commit belongs to the
        current worker tick's path and ownership/fencing is wired,
        else None (outside a tick, another path, or not wired).
        Fencing is independent of the shadow log: shadow-off tick
        writes are fenced exactly like shadow-on ones; only
        result-row staging additionally needs checkpoint wiring.
        With ``require_wired=False`` the tick's path is identified
        even unwired, so the fence can refuse a stale grant holder
        instead of waving it through.  The agg interval is NOT
        required here: fencing covers every tick write, including
        plan-candle and unsequenced ticks; only result-row staging
        needs the interval."""
        ctx = _TICK_CONTEXT.get()
        if ctx is None:
            return None
        asset = str(getattr(getattr(obj, "asset", None), "value",
                            getattr(obj, "asset", ""))).upper()
        market = index_market(getattr(obj, "market", "Futures"))
        key = f"{asset}:{market}"
        if ctx.get("key") != key:
            return None
        if require_wired and not self._worker_lease_wired() \
                and not self._evaluation_checkpoint_wired():
            return None
        return key, self._checkpoint_key_for(key), ctx

    @staticmethod
    def _tick_fence_transaction(session):
        """(info, transaction) for the per-transaction fence cache,
        or (None, None) when the session cannot prove transaction
        identity (stub sessions verify on every call, as before)."""
        info = getattr(session, "info", None)
        get_transaction = getattr(session, "get_transaction", None)
        if not isinstance(info, dict) or not callable(get_transaction):
            return None, None
        try:
            return info, get_transaction()
        except Exception:
            return None, None

    def verify_tick_generation(self, session, obj):
        """Lease fence inside the lifecycle result transaction:
        locks the lease row in ``session``, requires exact
        owner+generation, active and unexpired by the database
        clock, then verifies the checkpoint generation under its
        row lock -- both held until the lifecycle commit, so an
        ownership transfer cannot slip between check and commit.
        Called by the lifecycle before it flushes its events and
        again by staging: repeat calls inside the SAME transaction
        reuse the first verification (both row locks are already
        held by this transaction until commit, so re-locking and
        re-querying buys no safety), keyed by transaction identity
        so a commit/rollback -- a new transaction -- always
        re-verifies, and a revoked/replaced/dropped grant never
        hits the cache.  A stale owner records the owner-visible
        rejection, drops its grant (never steals ownership back),
        blocks only this symbol and raises, rejecting the whole
        transaction with no partial effect.  Returns the verified
        generation, or None when not this tick, or unwired with no
        grant held (the legacy shadow-off path).  Unwired WITH a
        grant held -- the shadow flag turned off under a live
        holder -- raises: the stale holder's write must not slip
        past a fence that merely stopped being checked."""
        found = self._tick_checkpoint_key(obj, require_wired=False)
        if found is None:
            return None
        key, ck, _ctx = found
        if not self._worker_lease_wired() \
                and not self._evaluation_checkpoint_wired():
            # Neither ownership nor checkpointing is wired: a
            # holder with no grant keeps the legacy unwired path,
            # but a stale grant holder must not slip past a fence
            # that merely stopped being checked (shadow flag off
            # under a held lease, no live ownership wiring).
            generation = self._held_lease_generation(key)
            if generation is None:
                return None
            self._note_fence_unwired(key, generation)
            log.error(
                "AlertService: %s write fenced whole at generation "
                "%s: checkpointing unwired (shadow flag off) under "
                "a held lease; no financial effect committed.",
                key, generation)
            raise StaleLeaseError(
                ck, self._lease_owner_id(), generation,
                None, None, "checkpoint_unwired")
        info, transaction = self._tick_fence_transaction(session)
        if info is not None and transaction is not None:
            cached = info.get("cg_tick_fence", {}).get(key)
            grant = self._lease_grants().get(key)
            remembered = grant.generation if grant is not None else \
                self.__dict__.get(
                    "_evaluation_checkpoint_generations", {}).get(key)
            if cached is not None and cached[0] is transaction \
                    and cached[1] == self._lease_owner_id() \
                    and cached[2] == remembered \
                    and cached[2] != self._revoked_generation(key):
                return cached[2]
        from capitalguard.application.services.evaluation_checkpoint import (
            StaleGenerationError)
        generation = self._ensure_checkpoint_generation(key, ck)
        try:
            verified = WorkerLeaseStore().verify_fencing(
                session, ck, self._lease_owner_id(), generation)
        except (StaleLeaseError, StaleGenerationError) as exc:
            current = getattr(exc, "current_generation", None)
            self._drop_lease_grant(key)
            self._note_lease_blocked(
                key,
                f"stale_lease_rejected:worker={generation}"
                f":current={current}")
            log.error(
                "AlertService: stale worker result rejected whole "
                "for %s (worker generation %s, current %s); no "
                "financial effect committed.",
                key, generation, current)
            raise
        info, transaction = self._tick_fence_transaction(session)
        if info is not None and transaction is not None:
            info.setdefault("cg_tick_fence", {})[key] = (
                transaction, self._lease_owner_id(), verified)
        return verified


    def _note_lease_dropped_tick(self, key: str, payload) -> None:
        """Record a sequenced tick dropped because this process did
        not own the symbol (live rival, revoked grant, or the
        post-acquisition resync gate).  The interval is owed a
        re-simulation in order once ownership lands here: without
        this record the next live price would judge the symbol
        past an unevaluated interval and the frontier would stick
        below it with no resync ever requested.  Unsequenced ticks
        carry no agg interval to re-fetch; the next tick evaluates
        the then-current index as before."""
        interval = self._payload_agg_interval(payload)
        if interval is None:
            return
        dropped = self.__dict__.setdefault(
            "_worker_lease_dropped", {})
        prior = dropped.get(key)
        dropped[key] = [
            interval[0] if prior is None
            else min(prior[0], interval[0]),
            interval[1] if prior is None
            else max(prior[1], interval[1])]
        # The lease thread retries acquisition on the renew
        # cadence even if no further tick arrives (quiet symbol,
        # dead previous owner): recovery must not wait for a tick
        # that may never come.
        self._schedule_evaluation_checkpoint_flush()

    def _begin_lease_resync(self, key: str) -> bool:
        """Ownership landed after lease-blocked drops: gate live
        ticks for this key and request resync re-simulation from
        the earliest dropped agg id through the existing
        saturation machinery (explicit acceptance, pending debt
        and timer retry on refusal).  Replay ticks still evaluate
        -- they are the covering evidence -- and the gate lifts
        only when a resync_done finds the evaluated frontier past
        the dropped interval.  Returns True when a resync was
        begun.  Safe to call from the lease thread: the request
        itself is scheduled on the background loop, where the
        stream client lives."""
        dropped = self.__dict__.setdefault(
            "_worker_lease_dropped", {})
        interval = dropped.pop(key, None)
        if interval is None:
            return False
        pending = self.__dict__.setdefault(
            "_worker_lease_resync_pending", {})
        prior = pending.get(key)
        pending[key] = [
            interval[0] if prior is None
            else min(prior[0], interval[0]),
            interval[1] if prior is None
            else max(prior[1], interval[1])]
        scope = self._scope_of_key(key)
        self.__dict__.setdefault(
            "_worker_degraded", set()).add(key)
        self.__dict__.setdefault(
            "_degraded_symbols", set()).add(scope)
        earliest = pending[key][0]
        log.error(
            "AlertService: %s lease acquired after blocked drops; "
            "live ticks gated and resync requested from agg %s "
            "for re-simulation in order.", key, earliest)
        def _request():
            self._request_saturation_resync(key, scope, earliest)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop = self.__dict__.get("_bg_loop")
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(_request)
            else:
                _request()
        else:
            _request()
        return True

    def _lease_resync_outstanding(self, key: str) -> bool:
        """True while a post-acquisition resync still owes proof
        past the dropped interval; coverage prunes the record."""
        pending = self.__dict__.get(
            "_worker_lease_resync_pending") or {}
        interval = pending.get(key)
        if interval is None:
            return False
        frontier = self._evaluated_frontier(key)
        if frontier is not None and frontier >= interval[1]:
            pending.pop(key, None)
            return False
        return True

    def _retry_blocked_worker_leases(self) -> Dict[str, str]:
        """Lease-thread step: re-acquire symbols whose ticks were
        dropped lease-blocked, on the blocked-until cadence (the
        owner may have released or expired).  Acquisition is the
        same CAS -- a still-live owner refuses by name and nothing
        is stolen -- and a win begins the resync re-simulation of
        the dropped interval at once, without waiting for the
        next tick.  Per-symbol isolated."""
        outcomes: Dict[str, str] = {}
        if self.__dict__.get("_stopping"):
            return outcomes
        dropped = self.__dict__.get("_worker_lease_dropped") or {}
        for key in list(dropped):
            if key in self._lease_grants():
                self._begin_lease_resync(key)
                outcomes[key] = "lease_resync_begun"
                continue
            blocked_until = self.__dict__.get(
                "_worker_lease_blocked_until", {}).get(key)
            if blocked_until is not None \
                    and time.monotonic() < blocked_until:
                continue
            try:
                self._ensure_checkpoint_generation(
                    key, self._checkpoint_key_for(key))
            except LeaseHeldError:
                outcomes[key] = "lease_still_held"
            except Exception as _exc:
                outcomes[key] = (
                    f"lease_acquire_error:{type(_exc).__name__}")
                self._note_lease_blocked(key, outcomes[key])
                _log_swallowed(
                    log, "alert_service:lease_retry", _exc,
                    level=logging.WARNING)
            else:
                self._begin_lease_resync(key)
                outcomes[key] = "lease_acquired_resync_begun"
        return outcomes

    async def _ensure_tick_generation(
            self, key, replay: bool = False) -> bool:
        """Acquire this symbol's lease before tick evaluation opens
        any lifecycle transaction (once per key; later ticks are a
        dict hit).  Acquiring later, inside an open lifecycle
        transaction, would need a second connection writing beside
        it -- row-lock fine on PostgreSQL but a writer-lock stall
        on SQLite -- and the fence check itself must never be the
        thing that blocks the tick.

        Returns True when this worker may evaluate (lease held, or
        ownership not wired so behaviour is unchanged -- the shadow
        log being off is NOT unwired), False when another live
        owner holds the symbol, this symbol's renewal failed and
        its generation was revoked, the service is stopping, a
        stale grant holder's wiring was turned off under it (the
        grant stays remembered so the checkpoint loop releases
        the lease for the next owner), or a post-acquisition
        resync still owes re-simulation of lease-blocked drops
        (live ticks only; ``replay`` ticks are the covering
        evidence and evaluate).  A dropped sequenced tick is
        recorded by the caller and re-simulated in order once
        ownership lands here; while a live rival holds the symbol
        no catch-up is requested from it.  Other symbols continue.
        A DB failure raises: the tick stays unevaluated rather
        than evaluating under no ownership."""
        grant = self._lease_grants().get(key)
        remembered = grant.generation if grant is not None else \
            self.__dict__.get(
                "_evaluation_checkpoint_generations", {}).get(key)
        if remembered is not None:
            if remembered == self._revoked_generation(key):
                return False
            if self.__dict__.get("_stopping"):
                return False
            if not self._worker_lease_wired() \
                    and not self._evaluation_checkpoint_wired():
                self._note_fence_unwired(key, remembered)
                return False
            if key in (self.__dict__.get(
                    "_worker_lease_dropped") or {}):
                self._begin_lease_resync(key)
            if not replay and self._lease_resync_outstanding(key):
                return False
            if key in self.__dict__.get(
                    "_evaluation_checkpoint_blocked", set()):
                return False
            return True
        if self.__dict__.get("_stopping"):
            return False
        if not self._worker_lease_wired():
            return True
        blocked_until = self.__dict__.get(
            "_worker_lease_blocked_until", {}).get(key)
        if blocked_until is not None \
                and time.monotonic() < blocked_until:
            return False
        try:
            await asyncio.to_thread(
                self._ensure_checkpoint_generation,
                key, self._checkpoint_key_for(key))
        except LeaseHeldError:
            return False
        if key in (self.__dict__.get(
                "_worker_lease_dropped") or {}):
            self._begin_lease_resync(key)
            # The tick that won ownership is live evidence past
            # the dropped interval: it waits behind the resync
            # replay like every other live tick, never judges the
            # symbol before the dropped interval is re-simulated.
            if not replay:
                return False
        return True

    def defer_tick_commit(self, session, obj) -> bool:
        """True when an early notice commit inside this tick must be
        deferred to the lifecycle result transaction: the generation
        is verified under the checkpoint row lock in ``session``
        first (stale raises, rejecting the whole transaction), and
        the caller leaves the commit to ``_commit_and_dispatch``,
        which stages the result rows and commits event, notices and
        result rows together.  Without this, a notice helper
        committing mid-transaction would land the financial event
        before the fence -- the exact partial effect blueprint 3.3
        forbids.  False outside a wired tick (behaviour unchanged);
        a stale grant holder under a turned-off shadow flag raises
        from the fence instead of committing early.  Fencing is
        independent of the shadow log, so a fenced shadow-off tick
        defers exactly like a shadow-on one: only the legacy
        unwired path (no generation verified) commits early."""
        if self._tick_checkpoint_key(obj, require_wired=False) is None:
            return False
        generation = self.verify_tick_generation(session, obj)
        return generation is not None

    def stage_tick_results(self, session, obj, transitions) -> int:
        """Stage this tick's per-transition result rows in the
        lifecycle transaction ``session`` (called by the lifecycle
        right before its commit, so result rows commit or roll back
        with the financial events they name).  One row per
        transition, never merged.  Returns rows staged; 0 outside a
        worker tick or for another path's commit.  The generation
        is verified under the checkpoint row lock in this same
        transaction before any result row is staged (blueprint
        3.3): a stale worker's whole transaction is rejected here,
        not fenced later at the marker after its result already
        committed.  Fencing runs whether or not the shadow log is
        on; only the result rows themselves are checkpoint work,
        so with the shadow off the write is fenced and stages 0.
        A staging failure raises into the lifecycle transaction:
        the tick stays unevaluated and resync replays it, rather
        than a result committing without its row."""
        if not transitions:
            return 0
        found = self._tick_checkpoint_key(obj, require_wired=False)
        if found is None:
            return 0
        _key, ck, ctx = found
        # Fencing covers every tick write; result rows additionally
        # need checkpoint wiring and the agg interval they name.
        # An unsequenced or shadow-off tick is fenced above and
        # stages nothing.  Unwired with a grant held raises from
        # the fence; unwired without one stages nothing (legacy
        # shadow-off behaviour).
        generation = self.verify_tick_generation(session, obj)
        if generation is None \
                or not self._evaluation_checkpoint_wired():
            return 0
        if type(ctx.get("agg_start")) is not int \
                or type(ctx.get("agg_end")) is not int:
            return 0
        from capitalguard.application.services.evaluation_checkpoint import (
            stage_result_rows)
        rows = stage_result_rows(
            session, ck,
            agg_start=ctx["agg_start"], agg_end=ctx["agg_end"],
            transitions=transitions, generation=generation)
        ctx["checkpoint_service_id"] = id(self)
        ctx.setdefault("transitions", []).extend(
            t["transition_key"] for t in transitions)
        return len(rows)

    def _write_evaluation_results(self, session, key, start, end,
                                  batch_seq, generation):
        """Production result writer, registered by default.

        In the caller's checkpoint transaction: deposits the buffered
        evaluated action rows for ``key`` ending at or below ``end``
        (skipping any interval a staged transition row already
        covers, e.g. replay after a crash), then links every actual
        result row for the path whose interval starts at or below
        ``end`` and is not yet linked by stamping
        ``checkpoint_batch_seq`` -- so the marker, the deposit and
        the result linkage commit or roll back together.  Returns
        (linked count, fingerprint over linked rows).  Buffered
        records stay until the flush commits, so a rollback or
        failed commit re-deposits them exactly once (unique
        path+transition identity)."""
        import hashlib
        from capitalguard.application.services.evaluation_checkpoint import (
            CheckpointKey, stage_result_rows)
        from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
            EvaluationResult)
        symbol, _, market = key.partition(":")
        market = market or "Futures"
        with self._evaluated_lock_get():
            records = sorted(
                (r for r in self.__dict__.get(
                    "_evaluation_result_buffer", {}).get(key, [])
                 if r["agg_end"] <= end),
                key=lambda r: (r["agg_start"], r["agg_end"]))
        staged_rows = (session.query(EvaluationResult)
                       .filter_by(venue="binance", market=market,
                                  symbol=symbol)
                       .filter(EvaluationResult.subject_type != "path")
                       .all())
        for record in records:
            covered = any(
                row.agg_start <= record["agg_end"]
                and row.agg_end >= record["agg_start"]
                for row in staged_rows)
            if not covered:
                stage_result_rows(
                    session, CheckpointKey("binance", market, symbol),
                    agg_start=record["agg_start"],
                    agg_end=record["agg_end"], transitions=[record],
                    generation=generation)
        linked = (session.query(EvaluationResult)
                  .filter_by(venue="binance", market=market, symbol=symbol)
                  .filter(EvaluationResult.agg_start <= end,
                          EvaluationResult.checkpoint_batch_seq.is_(None))
                  .order_by(EvaluationResult.id).all())
        for row in linked:
            row.checkpoint_batch_seq = batch_seq
        session.flush()
        return len(linked), hashlib.sha256(
            "|".join(row.fingerprint for row in linked).encode()
        ).hexdigest()

    def _prune_evaluation_results(self, key, through) -> None:
        """Drop buffered evaluated rows only after their checkpoint
        commit (or after reconciliation proves them durable)."""
        with self._evaluated_lock_get():
            buffer = self.__dict__.get("_evaluation_result_buffer", {})
            if key in buffer:
                buffer[key] = [r for r in buffer[key]
                               if r["agg_end"] > through]

    def _reconcile_evaluation_results(self, session, key, through) -> int:
        """Ambiguous-commit reconciliation: the marker already covers
        ``through`` but the commit outcome was uncertain, so buffered
        evaluated rows may or may not be durable.  Verify each
        buffered row at or below ``through`` exists (or a staged
        transition row covers its interval), prune the proven ones,
        and return how many remain unproven -- named by the caller,
        never silently dropped or re-deposited."""
        from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
            EvaluationResult)
        symbol, _, market = key.partition(":")
        market = market or "Futures"
        with self._evaluated_lock_get():
            records = [r for r in self.__dict__.get(
                "_evaluation_result_buffer", {}).get(key, [])
                if r["agg_end"] <= through]
        if not records:
            return 0
        rows = (session.query(EvaluationResult)
                .filter_by(venue="binance", market=market, symbol=symbol)
                .all())
        keys = {row.transition_key for row in rows}
        unproven = 0
        for record in records:
            covered = record["transition_key"] in keys or any(
                row.subject_type != "path"
                and row.agg_start <= record["agg_end"]
                and row.agg_end >= record["agg_start"] for row in rows)
            if covered:
                with self._evaluated_lock_get():
                    buffer = self.__dict__.get(
                        "_evaluation_result_buffer", {})
                    if key in buffer and record in buffer[key]:
                        buffer[key].remove(record)
            else:
                unproven += 1
        return unproven

    def _flush_evaluation_checkpoints(self, session_factory=None) -> Dict[str, str]:
        """Advance durable checkpoints to the evaluated frontier.

        Per key: acquire the path lease once for this process, then
        walk phase-1 batch heads in order, advancing only over
        batches fully inside the evaluated frontier and contiguous
        with the marker.  The lease fence is verified inside each
        advance transaction, so an expired/transferred lease cannot
        move the marker.  A missing/unverified batch, a lease held
        by another live owner, or a stale generation stops that key
        at its last proven marker (named in owner diagnostics) --
        never steals ownership back, never blocks other keys.
        Returns the per-key outcome names.
        """
        # Shadow kill switch: checkpointing switched on but not
        # wired (shadow log disabled, no injected factory) advances
        # NO marker and deposits nothing -- there is no verified
        # batch to advance over.  Ownership is not checkpoint
        # work: lease acquisition/renewal/fencing continue in the
        # tick path and renewal thread with the shadow off.  A
        # directly driven flush with the switch off (tests/manual)
        # is unchanged.
        if self.__dict__.get("_evaluation_checkpoint_enabled") \
                and not self._evaluation_checkpoint_wired():
            return {}
        from capitalguard.application.services.evaluation_checkpoint import (
            AdvanceOutcome, CheckpointKey, EvaluationCheckpointStore)
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead)
        if session_factory is None:
            session_factory = self.__dict__.get(
                "_evaluation_checkpoint_session_factory")
        if session_factory is None:
            from capitalguard.infrastructure.db.uow import _session_factory
            session_factory = _session_factory
        store = EvaluationCheckpointStore()
        generations = self.__dict__.setdefault(
            "_evaluation_checkpoint_generations", {})
        outcomes = self.__dict__.setdefault(
            "_evaluation_checkpoint_outcomes", {})
        blocked = self.__dict__.setdefault(
            "_evaluation_checkpoint_blocked", set())
        with self._evaluated_lock_get():
            frontiers = {
                k: entry[0] for k, entry in
                self.__dict__.get("_evaluated_state", {}).items()
                if entry and type(entry[0]) is int}
        for key, frontier in sorted(frontiers.items()):
            if key in blocked:
                blocked_until = self.__dict__.get(
                    "_worker_lease_blocked_until", {}).get(key)
                if blocked_until is not None \
                        and time.monotonic() < blocked_until:
                    continue
                # Retry cadence reached: the owner may have
                # released or expired; re-acquisition is a CAS, so
                # a still-live owner simply refuses again by name.
                blocked.discard(key)
            workers = self.__dict__.get("_symbol_workers")
            if workers is not None and key not in workers \
                    and key not in self._lease_grants() \
                    and not self.__dict__.get(
                        "_evaluation_result_buffer", {}).get(key) \
                    and frontier <= self.__dict__.get(
                        "_checkpoint_flushed_frontier", {}).get(key, -1):
                # Retired symbol, frontier already flushed, lease
                # released: do not re-acquire (generation churn)
                # for work that is already durable.
                continue
            symbol, _, market = key.partition(":")
            ck = CheckpointKey("binance", market or "Futures", symbol)
            session = session_factory()
            try:
                # Shared single lease acquisition with the symbol
                # worker and lifecycle staging: only a committed
                # acquisition (or verified adoption of our own
                # lease) is remembered.
                generation = self._ensure_checkpoint_generation(
                    key, ck, session_factory)
                row = store.get(session, ck)
                last = row.last_evaluated_agg_id if row is not None else None
                if last is not None and last >= frontier:
                    # Ambiguous-commit reconciliation: a prior flush
                    # may have committed while reporting failure, so
                    # buffered rows are verified durable and pruned,
                    # or named unproven -- never re-deposited.
                    unproven = self._reconcile_evaluation_results(
                        session, key, last)
                    outcomes[key] = (
                        AdvanceOutcome.ALREADY_RECORDED.value
                        if not unproven
                        else f"missing_result_rows:{unproven}")
                    if not unproven:
                        self.__dict__.setdefault(
                            "_checkpoint_flushed_frontier", {})[key] = last
                    continue
                # Verify-before-use at the recovery entry: chain
                # segment + tail anchor verify before any batch is
                # walked; a deleted/tampered anchored tail stops
                # this key named, other keys continue.  Unanchored
                # data stops it the same way: heads with no anchor
                # row (tail_anchor_missing, the pre-anchor legacy
                # state) or beyond the anchored tail
                # (unanchored_tail_batch) are never walked or
                # consumed until an anchored write adopts them --
                # a truncated unanchored tail must not pass as a
                # shorter valid chain.
                plan = store.verified_recovery_plan(
                    session, ck, frontier_agg_id=frontier)
                if plan.blocked_reason and plan.blocked_reason.startswith(
                        ("tail_batch_deleted", "tail_anchor_missing",
                         "unanchored_", "anchor_", "anchored_")):
                    outcomes[key] = plan.blocked_reason
                    continue
                heads = (session.query(MarketEventBatchHead)
                         .filter_by(venue=ck.venue, market=ck.market,
                                    symbol=ck.symbol)
                         .order_by(MarketEventBatchHead.batch_seq).all())
                outcome = "awaiting_batch"
                recorded_batch = row.batch_seq if row is not None else None
                for head in heads:
                    if last is not None and head.id_max <= last:
                        if recorded_batch is not None \
                                and head.batch_seq > recorded_batch:
                            # Late refill batch under the marker: named
                            # owner-visible, never silently skipped.
                            outcome = f"late_refill_batch:{head.batch_seq}"
                            break
                        continue
                    if head.id_max > frontier:
                        break  # batch not fully evaluated yet
                    start = head.id_min if last is None else last + 1
                    if head.id_min > start:
                        outcome = AdvanceOutcome.GAP.value
                        break
                    fingerprint = store.verified_interval_fingerprint(
                        session, ck, start=start, end=head.id_max,
                        batch_seq=head.batch_seq)
                    if fingerprint is None:
                        outcome = AdvanceOutcome.UNVERIFIED_BATCH.value
                        break
                    writers = self.__dict__.get(
                        "_evaluation_checkpoint_result_writers") or {}
                    # Production default: the real result writer is
                    # registered for every key; an injected writer
                    # only overrides it.
                    injected = writers.get(key)
                    if injected is not None:
                        result_writer = (
                            lambda sess, _w=injected, _s=start,
                            _e=head.id_max: _w(sess, _s, _e))
                    else:
                        result_writer = (
                            lambda sess, _k=key, _s=start,
                            _e=head.id_max, _b=head.batch_seq,
                            _g=generation:
                            self._write_evaluation_results(
                                sess, _k, _s, _e, _b, _g))
                    # A batch straddling the marker is consumed only
                    # above it; the overlap is named, never silent.
                    overlap = None
                    if last is not None and head.id_min <= last:
                        overlap = (f"overlap_batch:{head.batch_seq}:"
                                   f"{head.id_min}-{last}")
                    # Lease fence inside the advance transaction,
                    # before the marker/deposit/result linkage is
                    # staged: an expired or transferred lease
                    # rejects this key's advance whole (caught
                    # below, named, other keys continue).
                    WorkerLeaseStore().verify_fencing(
                        session, ck, self._lease_owner_id(), generation)
                    result = store.advance_with_deposit(
                        session, ck, interval_start_agg_id=start,
                        interval_end_agg_id=head.id_max,
                        batch_seq=head.batch_seq,
                        interval_fingerprint=fingerprint,
                        generation=generation,
                        result_writer=result_writer)
                    outcome = result.outcome.value
                    if overlap and result.outcome in (
                            AdvanceOutcome.ADVANCED,
                            AdvanceOutcome.ALREADY_RECORDED):
                        outcome = f"{outcome}:{overlap}"
                    if result.outcome in (AdvanceOutcome.ADVANCED,
                                          AdvanceOutcome.ALREADY_RECORDED):
                        # Result rows + deposit + marker commit
                        # atomically per batch; buffered evaluated
                        # rows drain only now.
                        session.commit()
                        self._prune_evaluation_results(
                            key, result.last_evaluated_agg_id)
                        recorded_batch = head.batch_seq
                        last = result.last_evaluated_agg_id
                        if last is not None:
                            self.__dict__.setdefault(
                                "_checkpoint_flushed_frontier",
                                {})[key] = last
                        continue
                    session.rollback()
                    if result.outcome is AdvanceOutcome.STALE_GENERATION:
                        self._drop_lease_grant(key)
                        self._note_lease_blocked(
                            key, AdvanceOutcome.STALE_GENERATION.value)
                    if result.outcome is AdvanceOutcome.NOT_ACQUIRED:
                        # Re-acquire next flush instead of sticking.
                        self._drop_lease_grant(key)
                    break
                outcomes[key] = outcome
            except LeaseHeldError:
                # Named by _ensure_checkpoint_generation
                # (lease_held:owner=...); this key only.
                try:
                    session.rollback()
                except Exception as _rb_exc:
                    _log_swallowed(log, "alert_service:checkpoint_rollback",
                                   _rb_exc, level=logging.WARNING)
            except StaleLeaseError as _exc:
                try:
                    session.rollback()
                except Exception as _rb_exc:
                    _log_swallowed(log, "alert_service:checkpoint_rollback",
                                   _rb_exc, level=logging.WARNING)
                # Typed generations only (typed-logging guard):
                # the raw exception never reaches a log record.
                stale_worker = _exc.generation
                stale_current = _exc.current_generation
                self._drop_lease_grant(key)
                worker_generation = _exc.generation
                current_generation = _exc.current_generation
                self._note_lease_blocked(
                    key,
                    f"stale_lease_rejected:worker={stale_worker}"
                    f":current={stale_current}")
                log.error(
                    "AlertService: %s checkpoint advance fenced "
                    "stale (worker generation %s, current %s); "
                    "marker unmoved, other symbols continue.",
                    key, stale_worker, stale_current)
            except Exception as _exc:
                try:
                    session.rollback()
                except Exception as _rb_exc:
                    _log_swallowed(log, "alert_service:checkpoint_rollback",
                                   _rb_exc, level=logging.WARNING)
                # Keep the grant/generation: the advance is
                # idempotent, so the next flush retries under the
                # same lease.  Dropping it would make re-acquisition
                # refuse against our own live lease until expiry.
                outcomes[key] = f"error:{type(_exc).__name__}"
                _log_swallowed(log, "alert_service:checkpoint_flush_key",
                               _exc, level=logging.WARNING)
            finally:
                session.close()
        return dict(outcomes)

    def _backpressure_frontier(self, symbol: str, market: str):
        """Frontier recovery delivery backpressures against, or
        None while this key's trailing DB pause is active
        (HOLD 19147). The router intercepts resync controls
        into the pause: resync_start sets market_busy, replay
        collects into the bounded pause cursor, and the pause
        cannot resume while market_busy -- only resync_done
        clears it. A catch-up longer than the unevaluated
        bound would therefore wait at the bound for a frontier
        the pause itself freezes, resync_done would never
        issue, and the symbol would stay degraded even after
        the DB returns. The bound exists to cap parked
        payloads; a pause parks none (first/through/newest
        only), so delivery into it needs no bound. Once the
        pause resumes, its range is noted and the bound
        re-engages against the true frontier. The saved-mark
        cap keeps reading _evaluated_frontier directly and
        stays truthful throughout."""
        key = f"{symbol}:{market}"
        if self._paused_symbol(key) is not None:
            return None
        return self._evaluated_frontier(key)

    def _dispatch_parked(self) -> Dict[str, Any]:
        return self.__dict__.setdefault("_dispatch_pending", {})

    def _replay_generations(self) -> Dict[str, Any]:
        """Latest recovery attempt generation per scope, with the
        agg id that attempt re-fetches from: (generation, from_id)."""
        return self.__dict__.setdefault("_replay_generation", {})

    def _is_superseded_replay(self, scope, payload) -> bool:
        """True for a replay payload from an earlier recovery
        attempt whose interval the current attempt re-fetches
        (HOLD 19143): the parked copy is a duplicate of evidence
        already on its way again, and keeping it stacks one
        duplicate span per stall retry behind a slow worker --
        the memory pressure that restarted the live process.
        Payloads without a generation (held replay, live ticks)
        and intervals before the current attempt's start (not
        re-fetched) are never superseded."""
        if not isinstance(payload, dict) or not payload.get("replay"):
            return False
        gen = payload.get("replay_gen")
        if type(gen) is not int:
            return False
        current = self.__dict__.get("_replay_generation", {}).get(scope)
        if current is None or gen >= current[0]:
            return False
        replay_from = current[1]
        if type(replay_from) is not int:
            return True
        interval = self._payload_agg_interval(payload)
        return interval is not None and interval[0] >= replay_from

    def _drop_superseded_replay(self, scope) -> None:
        """Drop the previous attempt's parked copy wherever the
        router parked it: dispatch-pending and the symbol queues.
        A copy already in the worker's hands is dropped by the
        worker's own generation check before disposition."""
        dropped_ids = 0
        for key in [k for k in list(self._symbol_queues)
                    if self._scope_of_key(k) == scope]:
            parked = self.__dict__.get("_dispatch_pending", {}).get(key)
            if parked:
                kept = deque()
                for payload in parked:
                    if self._is_superseded_replay(scope, payload):
                        interval = self._payload_agg_interval(payload)
                        dropped_ids += (interval[1] - interval[0] + 1
                                        if interval else 1)
                        self._note_held_replay_complete(
                            payload, failed=True)
                    else:
                        kept.append(payload)
                if len(kept) != len(parked):
                    if kept:
                        self._dispatch_parked()[key] = kept
                    else:
                        self._dispatch_parked().pop(key, None)
            queue = self._symbol_queues.get(key)
            inner = getattr(queue, "_queue", None)
            if inner:
                kept = []
                for payload in list(inner):
                    if self._is_superseded_replay(scope, payload):
                        interval = self._payload_agg_interval(payload)
                        dropped_ids += (interval[1] - interval[0] + 1
                                        if interval else 1)
                        self._note_held_replay_complete(
                            payload, failed=True)
                        queue.task_done()
                    else:
                        kept.append(payload)
                if len(kept) != len(inner):
                    inner.clear()
                    inner.extend(kept)
        if dropped_ids:
            log.warning(
                "AlertService: %s dropped %d parked replay id(s) "
                "from a superseded recovery attempt; the current "
                "attempt re-fetches that span.",
                scope, dropped_ids)

    def _flush_dispatch_pending(self) -> None:
        """Move parked replay/control payloads into their symbol queues
        in FIFO as slots free. Router-owned (single producer), so a
        full() check followed by put_nowait cannot race another put;
        workers only take. A paused symbol's parked payloads collect
        into the pause in order, exactly as a direct dispatch would."""
        parked = self.__dict__.get("_dispatch_pending")
        if not parked:
            return
        for key in list(parked):
            pending = parked.get(key)
            if not pending:
                parked.pop(key, None)
                continue
            queue = self._symbol_queues.get(key)
            if queue is None:
                continue
            pause = self._paused_symbol(key)
            while pending:
                if pause is not None:
                    collected = pending.popleft()
                    pause.collect(key, collected)
                    self._note_held_replay_complete(
                        collected, failed=True)
                elif not queue.full():
                    queue.put_nowait(pending.popleft())
                else:
                    break
            if not pending:
                parked.pop(key, None)
            if len(pending) <= DISPATCH_PARKED_MAX_PER_KEY:
                self.__dict__.get(
                    "_dispatch_parked_over_bound", set()).discard(key)

    async def _dispatch_to_symbol(self, key: str, payload: Any) -> None:
        """
        يُرسل التيك لـ queue الرمز.
        إذا لم يوجد worker → يُنشئه.
        إذا امتلأ الـ queue → يطبّق backpressure ولا يسقط أي تيك.
        """
        self._note_routed_payload(key, payload)
        async with self._workers_lock:
            pause = self._paused_symbol(key)
            if pause is not None and not self._dispatch_parked().get(key):
                pause.collect(key, payload)
                self._note_held_replay_complete(payload, failed=True)
                return  # never block the shared router on a paused symbol's queue
            # إنشاء queue + worker عند الحاجة
            if key not in self._symbol_queues:
                q = _SymbolQueue(maxsize=SYMBOL_QUEUE_SIZE)
                self._symbol_queues[key] = q
                # A worker created mid-resync inherits the symbol's degraded
                # state until the ordered resync_done reaches it.
                scope = self._scope_of_key(key)
                if scope in self._degraded_symbols and scope not in self._pending_resync_completion:
                    self._worker_degraded.add(key)
                self._start_symbol_worker(key, q)

            q = self._symbol_queues[key]
            if isinstance(q, _SymbolQueue) and q.trailing_check_in_progress and q.full():
                # A read may hang before it can report failure. Promote only this
                # key before a full queue can block the common router on a control.
                # Parked payloads collect into the pause first, in FIFO;
                # this payload never overtakes them.
                pause = self._pause_trailing_db(key, q)
                self._flush_dispatch_pending()
                if not self._dispatch_parked().get(key):
                    pause.collect(key, payload)
                    self._note_held_replay_complete(
                        payload, failed=True)
                    return

        # A saturation drop not yet accepted for resync is retried on the
        # next dispatch for the symbol, so recovery does not wait for
        # another overflow that may never come. A drop that carried no
        # agg id is retried from the next dispatched tick's id: replay
        # from there is the earliest window the stream can prove.
        _pending = self._saturation_pending().get(self._scope_of_key(key))
        if _pending is not None:
            _retry_id = _pending[1]
            if _retry_id is None and isinstance(payload, dict):
                _retry_id = payload.get("agg_id")
            if _retry_id is not None:
                self._request_saturation_resync(key, self._scope_of_key(key), _retry_id)

        # Controls delimit evaluation windows and replay ticks are the
        # recovered evidence itself: neither is EVER saturation-dropped.
        # Dropping a replay tick requested a resync that lowered the
        # transport watermark mid-attempt and failed the attempt's
        # continuity (or re-degraded the symbol right after a success),
        # so recovery could never complete for a busy symbol (live
        # 2026-12-30). They park in per-key FIFO while the worker queue
        # is full and drain as slots free; the router keeps serving
        # other symbols meanwhile (one symbol's backlog must not blind
        # the rest). Anything for a key with parked payloads queues
        # behind them, live ticks included, so FIFO order per symbol
        # is never violated. Only a live tick keeps the saturation-drop
        # contract below. The router NEVER waits behind one key, even
        # beyond the parking bound (reviewer HOLD 19065: backpressure
        # on the single router blinded every other symbol): evidence
        # parks without a count bound -- its volume per recovery
        # episode is bounded by the backfill itself (exact pages, then
        # collapsed windows) -- while live ticks park only up to the
        # bound and then saturation-drop + resync, which is what
        # bounds parked memory in practice. Parked counts are named
        # in the owner feed diagnostics, and crossing the bound logs
        # once per key until it drains back below it.
        _parked = self._dispatch_parked().get(key)
        _is_evidence = isinstance(payload, dict) and bool(
            payload.get("control") or payload.get("replay"))
        if _parked or (_is_evidence and q.full()):
            if _parked is None:
                _parked = self._dispatch_parked()[key] = deque()
            if _is_evidence or len(_parked) < DISPATCH_PARKED_MAX_PER_KEY:
                _parked.append(payload)
                if len(_parked) > DISPATCH_PARKED_MAX_PER_KEY:
                    _warned = self.__dict__.setdefault(
                        "_dispatch_parked_over_bound", set())
                    if key not in _warned:
                        _warned.add(key)
                        log.critical(
                            "AlertService: parked evidence for %s beyond "
                            "the %d bound (%d parked); router keeps "
                            "serving other symbols, evidence drains in "
                            "FIFO as the worker frees slots.",
                            key, DISPATCH_PARKED_MAX_PER_KEY, len(_parked))
                self._flush_dispatch_pending()
                return
            # Live tick beyond the parking bound: fall through to the
            # saturation contract below (drop + resync).
        if _is_evidence:
            q.put_nowait(payload)
            return

        # لا تسقط الملاحظة بصمت عند saturation؛ اجعل الفشل مرئيًا للمشغل.
        try:
            if self._dispatch_parked().get(key):
                # Live tick beyond the parking bound, behind parked
                # evidence it must not overtake: saturation contract.
                raise asyncio.QueueFull
            q.put_nowait(payload)
        except asyncio.QueueFull:
            # Fail-closed AND self-healing: the dropped tick is an unfilled
            # evaluation gap — degrade the symbol (loud, /ready goes red) and
            # ask the stream to resync from the dropped tick's id so the gap
            # is backfilled and replayed instead of silently continuing.
            # Every overflow requests, not only the first: a later dropped
            # id is outside the earlier request's window once the stream
            # watermark has passed it. The pending completion token is
            # never deleted here — a successful request supersedes it via
            # the routed resync_start, and a failed request is remembered
            # (and blocks lifting degraded) until a retry succeeds.
            symbol = self._scope_of_key(key)
            already_degraded = symbol in self._degraded_symbols
            self._degraded_symbols.add(symbol)
            agg_id = payload.get("agg_id") if isinstance(payload, dict) else None
            requested = self._request_saturation_resync(key, symbol, agg_id)
            if already_degraded:
                # Count silently instead of a critical log per dropped
                # tick at the exact moment of overload; the resync
                # request itself is a bounded dict/task check in the
                # stream client and must not be skipped.
                self._saturated_drops = getattr(self, "_saturated_drops", 0) + 1
                raise
            log.critical(
                "Financial observation queue saturated; symbol degraded and resync %s",
                "requested" if requested else "request pending retry",
                extra={"symbol": key, "queue_size": q.qsize(), "queue_capacity": q.maxsize},
            )
            raise

    # ─────────────────────────────────────────────────────────────────────────
    # Tier 2 — Per-Symbol Worker
    # ─────────────────────────────────────────────────────────────────────────

    def _start_symbol_worker(self, key: str, queue: asyncio.Queue) -> None:
        task = asyncio.create_task(self._symbol_worker(key, queue), name=f"alert-worker:{key}")
        self._symbol_workers[key] = task
        task.add_done_callback(lambda finished: self._symbol_worker_finished(key, queue, finished))
        with self._diag_lock:
            self._workers_started += 1

    def _symbol_worker_finished(self, key: str, queue: asyncio.Queue, task: asyncio.Task) -> None:
        if self._stopping or self._symbol_workers.get(key) is not task:
            return  # shutdown or ordinary, already unregistered retirement
        if task.cancelled():
            # No observation or local fence was lost. A replacement owns the
            # SAME FIFO, whether or not the router has seen its completion yet.
            if queue.empty():
                self._unregister_symbol_worker(key)
            else:
                self._start_symbol_worker(key, queue)
        else:
            # An interrupted in-flight observation is not proof of recovery.
            # A routed boundary cannot turn the failed task into a safe ack.
            self._on_critical_task_done(task)

    def _replay_snapshot_map(self) -> Dict[str, frozenset]:
        """Router-owned horizons for open cycles, on the streamer if attached."""
        if self.streamer is not None:
            snap = getattr(self.streamer, "replay_snapshot", None)
            if isinstance(snap, dict):
                return snap
            try:
                self.streamer.replay_snapshot = {}
                return self.streamer.replay_snapshot
            except Exception as _exc:
                _log_swallowed(log, "alert_service:replay_snapshot_map", _exc, level=logging.WARNING)
        return self._replay_horizon_local

    def _compute_symbol_horizon(self, symbol: str, gap_mono: Optional[float]) -> Dict[str, frozenset]:
        """Per-key SET OF TRIGGER IDS loaded into the index at or before the
        gap start. Callers hold _triggers_lock. An id whose load time is
        unknown is included (fail-open beats a silently skipped evaluation)."""
        horizons: Dict[str, frozenset] = {}
        for k, trigs in self.active_triggers.items():
            if self._scope_of_key(k) != symbol:
                continue
            ids = set()
            for t in trigs:
                loaded = self._trigger_loaded.get((t.get("item_type"), t.get("id")))
                if gap_mono is not None and loaded is not None and loaded[2] > gap_mono:
                    continue  # created/loaded during the gap: outside the horizon
                ids.add(t.get("id"))
            horizons[k] = frozenset(ids)
        return horizons

    def _post_gap_live_ids(self, key: str, triggers) -> set:
        """Ids whose whole lifecycle lies inside the live stream's own
        evidence during the current degradation: created after the gap
        started and outside the replay horizon. Their live crossings are
        proven by the connected stream itself, so live ticks evaluate
        them even while the symbol stays degraded for the gap horizon.
        (2026-12-31 live comparison, probable environmental diagnosis:
        BTC MARKET / weighted BTC crossings went unrecorded, consistent
        with creation during degradation, but no /ready reference older
        than 13:32 UTC that day proves the degradation window.)
        Unknown horizon or gap start fails closed (held for replay)."""
        scope = self._scope_of_key(key)
        horizon = self._replay_snapshot_map().get(key)
        gap_wall = self.__dict__.get("_gap_started_wall", {}).get(scope)
        if horizon is None or gap_wall is None:
            return set()
        ids = set()
        for t in triggers:
            if t.get("id") in horizon:
                continue
            created = t.get("created_at")
            if not isinstance(created, datetime):
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            # Boundary fails closed, no tolerance: a creation even
            # fractionally before the gap start stays held for
            # ordered replay. A same-second post-gap creation whose
            # stored timestamp truncates below the gap start is held
            # too -- delayed, never judged on unproven evidence.
            if created.timestamp() >= gap_wall:
                ids.add(t.get("id"))
        return ids

    def _clear_routed_horizon(self, symbol: str) -> None:
        snap = self._replay_snapshot_map()
        for k in [k for k in snap if self._scope_of_key(k) == symbol]:
            snap.pop(k, None)

    def _resync_episodes(self) -> Dict[str, int]:
        return self.__dict__.setdefault(
            "_resync_episode_generation", {})

    def _resync_episode_token(self, symbol: str):
        """Identity of the resync episode currently owning the
        scope's degraded state: (generation, pending completion
        object, saturation entry object). Captured when a pause
        disposition detaches, so its deferred clear can prove it
        still owns the state it is about to delete (HOLD 19204).
        """
        return (self._resync_episodes().get(symbol, 0),
                self._pending_resync_completion.get(symbol),
                self._saturation_pending().get(symbol))

    def _clear_symbol_resync_state(self, symbol: str,
                                   episode=None) -> None:
        if episode is not None:
            generation, pending, saturation = episode
            if self._resync_episodes().get(symbol, 0) != generation:
                # A newer resync_start was routed after this
                # disposition detached: its degraded state,
                # horizon and pending completion are not ours
                # to delete. The newer episode lifts degradation
                # through its own resync_done identity check.
                return
            if self._pending_resync_completion.get(symbol) \
                    is not pending \
                    and self._pending_resync_completion.get(
                        symbol) is not None:
                # A completion registered after capture belongs
                # to a later disposition; leave it (and the
                # degraded state it will lift) untouched.
                return
            if self._saturation_pending().get(symbol) \
                    is not saturation \
                    and self._saturation_pending().get(
                        symbol) is not None:
                # A saturation drop recorded after capture is
                # not covered by this disposition.
                return
        self._clear_routed_horizon(symbol)
        self._pending_resync_completion.pop(symbol, None)
        self._saturation_pending().pop(symbol, None)
        if symbol in self.__dict__.get(
                "_hold_persist_blocked_symbols", ()) \
                or symbol in self.__dict__.get("_legacy_gap_scopes", {}) \
                or symbol in self.__dict__.get("_boot_gap_scopes", {}) \
                or self._eval_failure_outstanding_scope(symbol):
            # Blocker 3: a resync control never opens the gate while
            # a hold write is unpersisted or a legacy migration is
            # pending; only save + completed replay lifts it. Same
            # for an evaluation-failure interval its re-simulation
            # has not covered yet (HOLD 19080).
            return
        for k in [k for k in self._worker_degraded if self._scope_of_key(k) == symbol]:
            self._worker_degraded.discard(k)
        self._degraded_symbols.discard(symbol)
        self.__dict__.get("_no_horizon_warned", set()).difference_update(
            {k for k in self.__dict__.get("_no_horizon_warned", set()) if self._scope_of_key(k) == symbol}
        )

    @staticmethod
    def _is_scalar_trailing(t):
        return (t.get('item_type') == 'recommendation' and t.get('native_order_kind') is None
                and t.get('status') == RecommendationStatusEnum.ACTIVE
                and t.get('profit_stop_active') and t.get('profit_stop_mode') == 'TRAILING')

    def _arm_trailing_restart(self):
        self._trailing_startup_pending = {key for key, triggers in self.active_triggers.items()
                                          if any(self._is_scalar_trailing(t) for t in triggers)}

    @staticmethod
    def _trailing_gap(key, reason, *, bounds=None):
        if bounds is None:
            log.warning('TRAILING_RESTART_GAP_UNRECOVERED scope=%s reason=%s', key, reason)
        else:
            log.warning('TRAILING_RESTART_GAP_UNRECOVERED scope=%s first=%s through=%s reason=%s',
                        key, bounds[0], bounds[1], reason)

    @staticmethod
    def _trailing_latest(rec_id):
        with independent_read_session() as session:
            rec = session.get(Recommendation, rec_id)
            if (not rec or rec.status != RecommendationStatusEnum.ACTIVE or not rec.profit_stop_active
                    or rec.profit_stop_mode != 'TRAILING'):
                return None, None
            ev = (session.query(RecommendationEvent).filter(
                      RecommendationEvent.recommendation_id == rec_id,
                      RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT')
                  .order_by(RecommendationEvent.id.desc()).first())
            if ev is None:
                return None, None
            data = ev.event_data if isinstance(ev.event_data, dict) else {}
            if ev.event_type != 'SL_UPDATED' or 'trailing_resume_seq' not in data:
                return ev.id, None
            return ev.id, read_checkpoint(ev, rec.trailing_restart_checkpoint, index_market(rec.market),
                                          str(rec.asset).upper(), rec.stop_loss)

    async def _prepare_trailing_restart(self, key, first, *, not_after=None):
        async with self._triggers_lock:
            scope = list(self.active_triggers.get(key, ()))
        if len(scope) != 1 or not self._is_scalar_trailing(scope[0]):
            return 'SCOPE_NOT_PROVEN', None, []
        if key.endswith(':Spot') and spot_feed_enabled():
            if self._spot_cutover_held(scope[0], scalar_spot_cutover_utc(), datetime.now(timezone.utc)):
                return 'SCOPE_NOT_PROVEN', None, []
        rec_id = scope[0]['id']
        try:
            revision, cp = await asyncio.to_thread(self._trailing_latest, rec_id)
        except Exception as exc:
            _log_swallowed(log, 'trailing_restart_database', exc,
                               level=logging.DEBUG if _TRAILING_DB_RECHECK.get() else logging.WARNING)
            return 'DB_UNVERIFIED', None, []
        try:
            if cp is None:
                return 'NO_DURABLE_ANCHOR', None, []
            anchor, state = cp
            if not_after is not None and anchor.sequence >= not_after:
                return 'GAP_ORIGIN_UNPROVEN', None, []
            if (anchor.symbol, anchor.market) != (first.symbol, first.market):
                return 'ANCHOR_SCOPE_MISMATCH', None, []
            client = self.streamer.client_for_market(first.market)
            exact = await client.verified_restart_prefix(first.symbol,
                {'a': anchor.sequence, 'T': anchor.venue_ms, 'p': float(anchor.price)},
                {'a': first.sequence, 'T': first.venue_ms, 'p': float(first.price)})
            if exact is None:
                return 'SOURCE_PREFIX_UNPROVEN', None, []
            # Until the existing TP writer carries the same version fence, do not
            # replay a tape that could run it. Ordinary live target judgment is unchanged.
            prices = [Decimal(str(row['p'])) for row in exact]
            if not_after is not None:
                prices.append(first.price)  # paused head is replayed as well
            for px in prices:
                if any(self._is_price_condition_met(str(scope[0]['side']), px, px, t.get('price'), 'TP')
                       for t in scope[0].get('targets', ())):
                    return 'TARGET_BOUNDARY_UNPROVEN', None, []
        except Exception as exc:
            _log_swallowed(log, 'trailing_restart_source', exc, level=logging.WARNING)
            return 'SOURCE_PREFIX_UNPROVEN', None, []
        try:
            if not await self.build_triggers_index_preserving_state():
                return 'DB_UNVERIFIED', None, []
            latest, current_cp = await asyncio.to_thread(self._trailing_latest, rec_id)
            if latest != revision or current_cp is None or current_cp[0] != anchor:
                return 'TERMS_VERSION_CHANGED', None, []
        except Exception as exc:
            _log_swallowed(log, 'trailing_restart_final_database', exc,
                               level=logging.DEBUG if _TRAILING_DB_RECHECK.get() else logging.WARNING)
            return 'DB_UNVERIFIED', None, []
        self.strategy_engine.restore_item(rec_id, dict(state, rec_id=rec_id))
        self._trailing_restore_active.add(rec_id)
        fence = TrailingRecoveryFence(rec_id, revision, anchor.sequence)
        if not exact and first.sequence == anchor.sequence:
            return 'ALREADY_COVERED', fence, []
        return None, fence, [
            {'symbol': first.symbol, 'market': first.market, 'scalar_source_market': first.market,
             'low': row['p'], 'high': row['p'], 'close': row['p'], 'replay': True,
             'venue_ts': row['T'], 'agg_id': row['a']} for row in exact
        ]

    async def _check_trailing_live_version(self, key, fence):
        try:
            latest, cp = await self._trailing_check(key, asyncio.to_thread(self._trailing_latest, fence.rec_id))
        except Exception as exc:
            _log_swallowed(log, 'trailing_restart_live_version', exc, level=logging.DEBUG)
            return 'DB_UNVERIFIED'
        if latest != fence.revision or cp is None or cp[0].sequence != fence.sequence:
            return 'TERMS_VERSION_CHANGED'
        return None

    def _discard_trailing_memory(self, fence):
        self._trailing_restore_active.discard(fence.rec_id)
        self.strategy_engine.clear_state(fence.rec_id)

    async def _abandon_trailing_restart(self, key, fence, reason, *, bounds=None):
        if fence is not None:
            self._discard_trailing_memory(fence)
        # A failed read is not permission to decide with the previous index.
        refreshed = await self._trailing_check(key, self.build_triggers_index_preserving_state())
        if refreshed and self._paused_symbol(key) is None:
            self._trailing_gap(key, reason, bounds=bounds)
        return refreshed

    @staticmethod
    async def _run_off_loop(coro_factory):
        """Run one DB-touching lifecycle coroutine in a worker thread.

        The lifecycle writers are async in shape but synchronous in their
        database work (session_scope + query/commit on the calling
        thread). Awaited directly on this loop, one slow/blocked remote
        DB wait parks the router, every other symbol worker and the
        Binance socket reader behind it (proven 2026-12-27: no tick
        routed for 146s while the loop thread waited in psycopg).
        Running the coroutine to completion in a worker thread with its
        own loop — the pattern native_stage_b_spot_sequence already
        uses for lifecycle writes — keeps the per-symbol FIFO contract
        (the worker still awaits completion before the next tick) while
        the shared loop keeps routing. Context variables are copied by
        asyncio.to_thread, so _TICK_COMMITS notes from the writer still
        land in this tick's bag. The factory is called inside the
        thread so the coroutine is created on the loop that runs it.
        """
        return await asyncio.to_thread(lambda: asyncio.run(coro_factory()))

    async def _trailing_check(self, key, check):
        queue = self._symbol_queues[key]
        queue.trailing_check_in_progress = True
        try:
            return await check
        finally:
            queue.trailing_check_in_progress = False

    def _drain_paused_symbol(self, key, queue, pause):
        while not queue.empty():
            collected = queue.get_nowait()
            pause.collect(key, collected)
            # Collected into the cursor unevaluated: a held
            # page ending here aborts promptly, never parks
            # its emitter in the 120s page wait.
            self._note_held_replay_complete(collected, failed=True)
            queue.task_done()

    def _pause_trailing_db(self, key, queue, pending=None, *, replay=()):
        pause = queue.trailing_db_pause
        if pause is None:
            pause = TrailingDBPause(market_busy=key in self._worker_degraded)
            queue.trailing_db_pause = pause
            log.warning('TRAILING_DB_PAUSE scope=%s: decision suspended until current stop is verified', key)
        if pending is not None:
            pause.collect(key, pending)
            self._note_held_replay_complete(pending, failed=True)
            queue.task_done()
        for payload in replay:
            pause.collect(key, payload)
            self._note_held_replay_complete(payload, failed=True)
        self._drain_paused_symbol(key, queue, pause)
        return pause

    async def _check_paused_trailing_db(self, key, queue, pause):
        self._drain_paused_symbol(key, queue, pause)
        if not await self.build_triggers_index_preserving_state():
            return False, None, [], False
        self._drain_paused_symbol(key, queue, pause)
        if pause.market_busy:
            return False, None, [], False
        through, first = pause.through, pause.first
        point = TrailingPoint.from_payload(pause.newest_live, key)
        if pause.replay_first is not None:
            # HOLD 19156: replay evidence in the cursor was never
            # evaluated, so a live point after it (e.g. a straggler
            # collected after resync_done, before the DB returns)
            # must not settle the interval on a proven prefix that
            # ends at its start. Force the durable hold below,
            # live point or not.
            reason, fence, tape = 'REPLAY_EVIDENCE_IN_PAUSE', None, []
        elif pause.unsequenced or point is None or first is None or point.sequence != through:
            reason, fence, tape = 'SOURCE_BOUNDARY_UNPROVEN', None, []
        else:
            reason, fence, tape = await self._prepare_trailing_restart(key, point, not_after=first)
            if reason == 'DB_UNVERIFIED':
                return False, None, [], False
        self._drain_paused_symbol(key, queue, pause)
        changed = (first, through) != (pause.first, pause.through) or (pause.unsequenced and fence is not None)
        if pause.market_busy or changed:
            # A proof to an earlier head is not a proof of the unretained tail.
            if fence is not None:
                self._discard_trailing_memory(fence)
            if pause.market_busy:
                return False, None, [], False
            reason, fence, tape = 'INGRESS_ADVANCED_OUTSIDE_PROOF', None, []
        if reason is not None:
            if not await self.build_triggers_index_preserving_state():
                return False, None, [], False
            self._drain_paused_symbol(key, queue, pause)
            if pause.market_busy:
                return False, None, [], False
            first, through = pause.first, pause.through
        queue.trailing_db_pause = None
        # HOLD 19204: capture the episode identity this
        # disposition owns before any wait (lock, hold write,
        # tape evaluation) during which a newer resync_start
        # may be routed. Every clear below is bound to it.
        pause.clear_episode = self._resync_episode_token(
            self._scope_of_key(key))
        # HOLD 19193: detach the pause for routing, but do NOT
        # clear the symbol degraded state yet. On the replay-hold
        # path below the bounded triggers-lock wait (and the hold
        # write) still has to land; clearing here made the
        # unevaluated interval vanish from degraded_symbols()
        # and /ready for the whole wait. The clear happens at
        # each final disposition: proven tape evaluated by the
        # worker (HOLD 19196), persisted hold, or settled gap.
        # Timeout / no-recordable-trigger / cancellation restore
        # the pause with degraded standing.
        if reason is None and fence is not None \
                and pause.replay_first is None:
            # The last paused venue point is known from its original live ingress;
            # after pause it is an ordered recovered observation, not a fresh live one.
            tape.append(dict(pause.newest_live, replay=True))
            log.info('TRAILING_DB_PAUSE_REPLAY_PROVEN scope=%s first=%s through=%s', key, first, through)
            # HOLD 19196: do NOT clear the degraded state here.
            # The tape is only proven, not yet evaluated; clearing
            # on return lifted /ready while the interval was still
            # unevaluated on the live path. The worker clears it
            # when the tape drains evaluated (pause_range claim in
            # done()), or the interval is durably held instead.
            return True, fence, tape, True
        if reason is None:
            # Replay evidence reached the cursor while the prefix
            # was being proven (bounds unchanged): same HOLD 19156
            # disposition -- discard the restored memory and hold
            # the interval instead of settling over it.
            if fence is not None:
                self._discard_trailing_memory(fence)
            reason = 'REPLAY_EVIDENCE_IN_PAUSE'
        self._trailing_gap(key, reason, bounds=(first, through))
        # HOLD 19152: replay evidence collected into this pause
        # was never evaluated (the cursor retains no prices), so
        # the frontier must not settle over the interval. Hold
        # every active trigger on the key durably (owner-visible)
        # over the whole paused interval; the landed hold write
        # schedules ordered re-simulation, and the frontier
        # advances only as that replay evaluates. A failed write
        # gates the symbol and retries -- it never settles here.
        # Live-only pause gaps keep their declared-gap disposition.
        if pause.replay_first is not None and first is not None \
                and through is not None:
            # Bounded lock wait (CI 52812102350 hang): a contended
            # triggers lock must never park the symbol worker --
            # and every router tick behind the same lock --
            # forever. Stay paused (owner-visible degraded) and
            # retry on the worker's next pass instead.
            lock = self._triggers_lock
            if lock is None:
                triggers = list(self.active_triggers.get(key, ()))
            else:
                try:
                    await asyncio.wait_for(
                        lock.acquire(),
                        timeout=self.__dict__.get(
                            "_trailing_pause_lock_timeout_seconds",
                            5.0))
                except asyncio.CancelledError:
                    # Worker cancelled mid-wait: the pause and its
                    # degraded visibility stand for the next pass;
                    # the interval is never silently dropped.
                    queue.trailing_db_pause = pause
                    raise
                except (asyncio.TimeoutError, TimeoutError):
                    queue.trailing_db_pause = pause
                    log.warning(
                        "TRAILING_PAUSE_REPLAY_LOCK_TIMEOUT scope=%s "
                        "first=%s through=%s: triggers lock "
                        "contended, pause stands for retry",
                        key, first, through)
                    return False, None, [], False
                try:
                    triggers = list(
                        self.active_triggers.get(key, ()))
                finally:
                    lock.release()
            records = [{
                "key": key,
                "item_type": t.get("item_type") or "recommendation",
                "id": t.get("id"),
                "symbol": key.partition(":")[0],
                "market": key.partition(":")[2] or "Futures",
                "reason": "TRAILING_PAUSE_REPLAY_UNEVALUATED",
                "watermark_agg_id": first - 1,
                "observed_head_agg_id": through,
                "declared_at_ms": int(time.time() * 1000),
            } for t in triggers if type(t.get("id")) is int]
            if triggers and not records:
                # Nothing holdable: stay paused (owner-visible
                # degraded) rather than settle unevaluated.
                queue.trailing_db_pause = pause
                return False, None, [], False
            if records:
                changed = self._hold_evidence_gap(records)
                if not changed:
                    held = self._held_map()
                    changed = [dict(held[(r["key"], r["item_type"],
                                          r["id"])])
                               for r in records
                               if (r["key"], r["item_type"], r["id"])
                               in held]
                try:
                    await self._persist_evidence_holds(changed)
                except BaseException:
                    # Cancelled (or failed) before the hold landed:
                    # restore the pause so the interval retries
                    # instead of vanishing unevaluated.
                    queue.trailing_db_pause = pause
                    raise
                if pause.transport_started:
                    self._clear_symbol_resync_state(
                        self._scope_of_key(key),
                        episode=pause.clear_episode)
                log.warning(
                    "TRAILING_PAUSE_REPLAY_HELD scope=%s first=%s "
                    "through=%s triggers=%d: interval durably held "
                    "for ordered re-simulation, frontier not settled",
                    key, first, through, len(records))
                return True, None, [], False
        # No replay result or use of a previously held point under new terms.
        if pause.transport_started:
            self._clear_symbol_resync_state(
                self._scope_of_key(key),
                episode=pause.clear_episode)
        return True, None, [], True

    async def _timed_window_points(self, key, payload):
        """Recover timed aggTrade points for a collapsed window.

        Within Binance's documented bounds (Futures retention 48h
        since 2026-08-13, timed windows <1h) the exact crossing
        print is recoverable
        from the same aggTrades source the backfill already uses --
        no parallel system. Returns point payloads in order, or None
        when recovery is unavailable/incomplete; the caller then
        falls back to ordered legs with the venue interval as
        evidence (crossing time unproven, never invented)."""
        market = key.partition(":")[2] or "Futures"
        symbol = key.partition(":")[0]
        client = self._held_client(market)
        fetcher = self.__dict__.get("_held_replay_rest")
        timed = self.__dict__.get("_held_replay_timed_rest")
        if client is None and fetcher is None and timed is None:
            return None
        rows = []
        try:
            agg_id = payload.get("agg_id")
            window = payload.get("window")
            if type(agg_id) is int and type(window) is int and window > 0:
                expected = agg_id - window + 1
                while expected <= agg_id:
                    if fetcher is not None:
                        page = await asyncio.wait_for(
                            fetcher(symbol, expected, 1000), timeout=15)
                    else:
                        # Bounded budget wait: exact prints are an
                        # optimisation over the ordered legs, never a
                        # reason to park this worker behind backfill
                        # paging or burn a budget token on the 15s
                        # cancellation (live 2026-12-30 stall).
                        page = await asyncio.wait_for(
                            client.fetch_agg_trades_from(
                                symbol, expected, 1000, max_wait=5.0),
                            timeout=15)
                    if not page:
                        return None
                    for row in page:
                        if not isinstance(row, dict) \
                                or row.get("a") != expected:
                            return None
                        rows.append(row)
                        expected += 1
                        if expected > agg_id:
                            break
            else:
                start = payload.get("venue_ts_start", payload.get("venue_ts"))
                end = payload.get("venue_ts_end")
                if type(start) is not int or type(end) is not int \
                        or end < start or end - start >= 3_600_000:
                    return None
                if market == "Futures" and start < \
                        int(time.time() * 1000) - 48 * 3600 * 1000:
                    return None
                page_start, expected = start, None
                while True:
                    if timed is not None:
                        page = await asyncio.wait_for(
                            timed(symbol, page_start, end, 1000), timeout=15)
                    elif client is not None:
                        page = await asyncio.wait_for(
                            client.fetch_timed_agg_trades(
                                symbol, page_start, end, 1000,
                                max_wait=5.0), timeout=15)
                    else:
                        return None
                    if not page:
                        break
                    for row in page:
                        if not isinstance(row, dict) \
                                or type(row.get("a")) is not int:
                            return None
                        if expected is not None and row["a"] != expected:
                            if row["a"] < expected:
                                continue
                            return None
                        rows.append(row)
                        expected = row["a"] + 1
                    if len(page) < 1000:
                        break
                    last_ts = page[-1].get("T")
                    if type(last_ts) is not int or last_ts <= page_start:
                        return None
                    page_start = last_ts
        except Exception as _exc:
            _log_swallowed(log, "alert_service:timed_window_recovery",
                           _exc, level=logging.WARNING)
            return None
        if not rows:
            return None
        points = []
        for row in rows:
            item = {k: v for k, v in payload.items()
                    if k not in ("legs", "window", "venue_ts_end",
                                 "venue_ts_start")}
            item.update(low=row.get("p"), high=row.get("p"),
                        close=row.get("p"), venue_ts=row.get("T"),
                        agg_id=row.get("a"), replay=True,
                        scalar_source_market=market)
            points.append(item)
        points[-1]["_window_last_leg"] = True
        for point in points[:-1]:
            point.pop("_held_replay_complete", None)
        return points

    async def _expand_window_legs(self, key: str, payload: dict):
        """Ordered legs of a collapsed replay window, when order matters.

        A collapsed window's low/high alone cannot say whether the stop
        or the target was reached first (reviewer HOLD 2026-12-29,
        cause 3), so the window carries ordered monotonic legs between
        turning points. Expand into per-leg payloads -- evaluated in
        FIFO order by this worker, still ONE queue item -- only when a
        live level (entry/stop/target) lies inside the window range or
        a trailing profit-stop is armed, where sequence decides the
        outcome. Otherwise the single window evaluation (extremes +
        close) is already exact and no leg work is spent.

        A SINGLE leg is expanded too: one monotonic leg from 110 down
        to 90 crosses a 105 target before a 95 stop, but evaluated as
        one (high, low) pair the stop check wins and the order is
        lost. Each leg is therefore split at the live levels strictly
        inside it, in path order, so every segment crosses at most the
        next level on the path and segments evaluate in the order the
        trades reached the levels. A segment's close is its path
        endpoint (the level it ends at; the leg's real close for the
        last segment).

        Endpoint levels split too (reviewer HOLD 2026-12-29, cause 3,
        third round): a leg that STARTS exactly on a level -- entry
        80, target 110, stop 90, falling 110 -> 90 -- contains no
        strictly-inside level, so it evaluated as one segment and
        the stop won over the target the path reached first. The
        starting endpoint therefore evaluates first as its own point
        segment, then the rest of the leg. The same point segment
        carries the trailing case: LONG entry 100, stop 90, trailing
        distance 10, falling 120 -> 100 raises the stop to 110 at
        the 120 peak, but the leg evaluated as one segment judged
        the descent against the OLD stop and the raised stop never
        fired inside the window. Evaluating the favourable extreme
        the leg starts from (peak for a LONG descent, trough for a
        SHORT ascent) as a point segment first lets the strategy
        engine ratchet and dispatch the raised stop before the
        adverse leg is judged -- the trigger evaluator itself is
        untouched. A start already evaluated as the previous leg's
        close is not repeated.

        The trailing split candidate is computed PER LEG from that
        leg's own favourable extreme, in sequence -- never from the
        whole window's high/low (reviewer HOLD 2026-12-29, cause 3,
        fourth round): LONG entry 100, stop 90, distance 10, path
        120 -> 100 -> 130 -> 110. The first leg's 120 peak raises
        the stop to 110 and its descent must split there; the
        window candidate 130 - 10 = 120 split nothing on that leg,
        so it closed at its 100 far close instead of 110. A later
        higher peak belongs to its own leg only. The extreme is
        the RUNNING one up to the current leg, so a later lower
        peak never lowers the candidate below the stop an earlier
        higher peak already ratcheted to."""
        legs = payload.get("legs")
        if not isinstance(legs, (list, tuple)) or len(legs) < 1:
            return None
        try:
            low = Decimal(str(payload.get("low")))
            high = Decimal(str(payload.get("high")))
        except Exception:
            return None
        async with self._triggers_lock:
            triggers = list(self.active_triggers.get(key, []))
        if not triggers:
            return None
        levels = set()
        needed = False
        armed_sides = set()
        trailing_specs = []  # (side, value, is_percentage), per leg below
        for t in triggers:
            mode = str(t.get("profit_stop_mode") or "NONE").upper()
            if t.get("profit_stop_active") or mode != "NONE":
                needed = True
            if t.get("profit_stop_active") and mode != "NONE":
                armed_sides.add(str(t.get("side") or "LONG").upper())
            raw_levels = [t.get("entry"), t.get("stop_loss")]
            if mode == "FIXED" and t.get("profit_stop_active"):
                raw_levels.append(t.get("profit_stop_price"))
            if mode == "TRAILING" and t.get("profit_stop_active"):
                # Record the trailing spec only; the split candidate
                # is derived per leg below from that leg's own
                # favourable extreme (see docstring). The strategy
                # engine remains the authority that actually moves
                # the stop (point segment above), and the evaluator
                # judges against the stop in the index. Splitting
                # the adverse leg at its own candidate makes the
                # segment that crosses the raised stop END at it, so
                # the paper fill is the raised stop, not the leg's
                # far close.
                try:
                    value = Decimal(str(
                        t.get("profit_stop_trailing_value")))
                    unit = t.get("profit_stop_trailing_unit")
                    is_percentage = unit == "percentage" or (
                        unit in (None, "legacy_guess")
                        and value <= Decimal("10"))
                    trailing_specs.append((
                        str(t.get("side") or "LONG").upper(),
                        value, is_percentage))
                except Exception as _exc:
                    _log_swallowed(
                        log, "alert_service:window_leg_trailing_spec",
                        _exc, level=logging.DEBUG)
            raw_levels += [tg.get("price") for tg in (t.get("targets") or [])
                           if isinstance(tg, dict)]
            for level in raw_levels:
                try:
                    if level is not None:
                        levels.add(Decimal(str(level)))
                except Exception as _exc:
                    _log_swallowed(
                        log, "alert_service:window_leg_level",
                        _exc, level=logging.DEBUG)
        if not needed and not any(low <= level <= high for level in levels):
            return None
        # Exact timed prints beat folded legs when recoverable.
        points = await self._timed_window_points(key, payload)
        if points:
            return points
        expanded = []
        prev_close = None
        running_peak = None    # highest leg high up to current leg
        running_trough = None  # lowest leg low up to current leg
        for leg in legs:
            leg_low, leg_high, leg_close, t0, t1, last_id, n = leg
            lo, hi, close = (Decimal(str(leg_low)), Decimal(str(leg_high)),
                             Decimal(str(leg_close)))
            descending = close <= lo
            # Sequential extremes: a descending leg starts at its
            # high and an ascending leg at its low, so folding this
            # leg in now never lets a LATER leg's extreme reach
            # back into this leg's candidate.
            running_peak = hi if running_peak is None \
                else max(running_peak, hi)
            running_trough = lo if running_trough is None \
                else min(running_trough, lo)
            leg_levels = set(levels)
            if hi > lo:
                # This leg's trailing candidate, from the running
                # favourable extreme up to this leg: a LONG descent
                # splits at peak - distance, a SHORT ascent at
                # trough + distance (percentage distance off that
                # same extreme). Favourable legs need no candidate:
                # the ratchet there is judged by the point segment
                # of the adverse leg that follows, or a later tick.
                for side, value, is_percentage in trailing_specs:
                    if side == "SHORT" and not descending:
                        distance = (running_trough * value
                                    / Decimal("100")
                                    if is_percentage else value)
                        candidate = running_trough + distance
                    elif side != "SHORT" and descending:
                        distance = (running_peak * value
                                    / Decimal("100")
                                    if is_percentage else value)
                        candidate = running_peak - distance
                    else:
                        continue
                    if candidate > 0:
                        leg_levels.add(candidate)
            inside = sorted(level for level in leg_levels
                            if lo < level < hi)
            if not inside or hi == lo:
                segments = [(leg_low, leg_high, leg_close)]
            elif descending:
                # Descending leg: path runs hi -> lo, levels met in
                # descending order.
                bounds = [hi] + list(reversed(inside)) + [lo]
                segments = [(bounds[i + 1], bounds[i], bounds[i + 1])
                            for i in range(len(bounds) - 1)]
            else:
                # Ascending leg: path runs lo -> hi.
                bounds = [lo] + inside + [hi]
                segments = [(bounds[i], bounds[i + 1], bounds[i + 1])
                            for i in range(len(bounds) - 1)]
            if hi > lo:
                # The price this leg starts from, evaluated on its
                # own before the leg when sequence makes it decisive:
                # it IS a live level (endpoint case), or it is the
                # favourable extreme an armed profit-stop ratchets
                # from before the adverse move (trailing case).
                start = hi if descending else lo
                adverse_after_extreme = (
                    (descending and "LONG" in armed_sides)
                    or (not descending and "SHORT" in armed_sides))
                if (start in leg_levels or adverse_after_extreme) \
                        and start != prev_close:
                    segments = [(start, start, start)] + segments
            prev_close = close
            for seg_low, seg_high, seg_close in segments:
                item = {k: v for k, v in payload.items() if k != "legs"}
                # Timed points: the segment crossing is proven by the
                # leg end t1, with the leg interval [t0, t1] preserved
                # as its evidence window -- never processing time.
                _point = seg_low == seg_high == seg_close
                item.update(low=seg_low, high=seg_high, close=seg_close,
                            venue_ts=t0 if _point else t1,
                            venue_ts_start=t0, venue_ts_end=t1,
                            agg_id=last_id, window=n)
                expanded.append(item)
        if expanded:
            expanded[-1]["_window_last_leg"] = True
            for item in expanded[:-1]:
                item.pop("_held_replay_complete", None)
        return expanded or None

    async def _symbol_worker(self, key: str, queue: asyncio.Queue) -> None:
        """
        الطبقة 2: معالج مستقل لرمز واحد.
        BTC worker و ETH worker يعملان بالتوازي — لا يحجب أحدهما الآخر.
        """
        log.debug("AlertService: worker started for %s", key)
        cold, pending_live, fence = deque(), None, None
        legs_pending = deque()  # ordered legs of one collapsed window
        pause_replay_through = None
        # Paused range whose disposition completes when the proven
        # tape drains (evaluated frontier, HOLD 19065).
        pause_range = [None]
        # HOLD 19196: a proven tape from a transport-started pause
        # keeps the symbol degraded until the tape drains
        # evaluated; only then is the resync state cleared.
        pause_clear_pending = [None]
        # Proven-tape payload expanded into ordered legs: the
        # last leg's completion claims the pause range instead.
        pause_tape_legs = [False]
        while True:
            replaying = bool(cold)
            handoff = check_live = False
            from_legs = False
            waiting_without_fence = False
            _payload_done = [False]
            _payload_queue_done = [None]
            try:
                pause = queue.trailing_db_pause if isinstance(queue, _SymbolQueue) else None
                if pause is not None:
                    quiet = _TRAILING_DB_RECHECK.set(True)
                    try:
                        resumed, fence, tape, settled = await self._check_paused_trailing_db(key, queue, pause)
                    finally:
                        _TRAILING_DB_RECHECK.reset(quiet)
                    if resumed:
                        cold.extend(tape)
                        pause_replay_through = pause.through if tape else None
                        if tape:
                            pause_range[0] = (pause.first, pause.through)
                            pause_clear_pending[0] = (
                                pause.clear_episode
                                if pause.transport_started else None)
                        elif settled and pause.first is not None \
                                and pause.through is not None:
                            # Resumed with no tape and a settled
                            # disposition (declared live-only gap, or
                            # nothing to judge): note the interval.
                            # An unsettled interval (HOLD 19152) is
                            # durably held for re-simulation; its
                            # replay notes the frontier as it
                            # evaluates, never here.
                            self._note_evaluated_interval(
                                key, pause.first, pause.through)
                    else:
                        await asyncio.sleep(_REBUILD_RETRY_DELAYS[1])
                    continue
                if legs_pending:
                    # Legs of the collapsed window being evaluated, in
                    # order, before any later queued payload.
                    payload = legs_pending.popleft()
                    from_legs = True
                elif replaying:
                    payload = cold.popleft()
                elif pending_live is not None:
                    payload, pending_live = pending_live, None
                    check_live = fence is not None
                else:
                    waiting_without_fence = fence is None
                    payload = await queue.get()
                    waiting_without_fence = False
                    point = TrailingPoint.from_payload(payload, key)
                    is_first_live = not isinstance(payload, dict) or not (payload.get('control') or payload.get('replay'))
                    if fence is not None and not (isinstance(payload, dict) and payload.get('control')):
                        if is_first_live:
                            check_live = True
                        else:
                            refreshed = await self._abandon_trailing_restart(key, fence, 'SCOPE_VERSION_CHANGED')
                            fence = None
                            if not refreshed or self._paused_symbol(key) is not None:
                                self._pause_trailing_db(key, queue, payload)
                                continue
                    if key in self._trailing_startup_pending and is_first_live:
                        self._trailing_startup_pending.discard(key)
                        reason, fence, tape = (await self._trailing_check(key, self._prepare_trailing_restart(key, point)) if point is not None
                                               else ('SOURCE_POINT_UNPROVEN', None, []))
                        if reason == 'DB_UNVERIFIED' or self._paused_symbol(key) is not None:
                            if fence is not None:
                                self._discard_trailing_memory(fence)
                                fence = None
                            self._pause_trailing_db(key, queue, payload)
                            continue
                        if reason == 'TERMS_VERSION_CHANGED':
                            # The row changed during proof. Do not judge the held quote
                            # against terms from either side of an unproven boundary.
                            refreshed = await self._abandon_trailing_restart(key, None, reason)
                            if not refreshed or self._paused_symbol(key) is not None:
                                self._pause_trailing_db(key, queue, payload)
                            else:
                                # Final disposition: not judged under
                                # either terms version, in-process or
                                # after a restart.
                                self._note_evaluated_payload(key, payload)
                                queue.task_done()
                            continue
                        if reason == 'ALREADY_COVERED':
                            # Duplicate of the committed anchor; the next actual live
                            # observation still belongs to the guarded handoff.
                            self._note_evaluated_payload(key, payload)
                            queue.task_done()
                            continue
                        if reason:
                            self._trailing_gap(key, reason)
                        else:
                            cold.extend(tape)
                            pending_live = payload
                            continue

                if self._is_superseded_replay(
                        self._scope_of_key(key), payload):
                    # Parked copy of a span the current recovery
                    # attempt re-fetches (HOLD 19143): drop it
                    # unevaluated; the new copy decides the
                    # interval, the frontier never jumps it.
                    if not replaying and not (
                            from_legs
                            and not payload.get("_window_last_leg")):
                        queue.task_done()
                    self._note_held_replay_complete(
                        payload, failed=True)
                    continue
                if not replaying:
                    pause_replay_through = None
                if check_live:
                    # A live no-op did not make recovered memory ordinary. Verify
                    # before evaluation, and still fence writes against a racing edit.
                    status = await self._check_trailing_live_version(key, fence)
                    if status == 'DB_UNVERIFIED' or self._paused_symbol(key) is not None:
                        self._discard_trailing_memory(fence)
                        fence = None
                        self._pause_trailing_db(key, queue, payload)
                        continue
                    if status:
                        refreshed = await self._abandon_trailing_restart(key, fence, status)
                        fence = None
                        if not refreshed or self._paused_symbol(key) is not None:
                            self._pause_trailing_db(key, queue, payload)
                            continue
                    else:
                        handoff = True


                # Leg payloads are not queue items: only the last leg
                # completes the window's queue item. Every completion
                # also records the evaluated frontier (HOLD 19065),
                # except branches that pass complete=False (gated or
                # malformed drops: unevaluated, replay must cover them).
                _queue_done = None if replaying or (
                    from_legs and not payload.get("_window_last_leg")) \
                    else queue.task_done
                _payload_queue_done[0] = _queue_done
                _done_payload, _done_replaying = payload, replaying
                _done_tape_leg = bool(
                    from_legs and pause_tape_legs[0]
                    and isinstance(payload, dict)
                    and payload.get("_window_last_leg"))
                _done_in_tape_legs = bool(
                    from_legs and pause_tape_legs[0])
                # A swallowed evaluation/hold-persist failure during
                # this payload flips this off (HOLD 19073): the tick
                # was not evaluated, so its interval must not complete
                # however clean the rest of the disposition was.
                _interval_complete = [True]

                def done(complete: bool = True):
                    _payload_done[0] = True
                    # Page-end disposition always wakes the held
                    # emitter; an incomplete interval notes failed
                    # so the page aborts promptly instead of the
                    # emitter sitting out its 120s wait.
                    self._note_held_replay_complete(
                        _done_payload,
                        failed=not (complete
                                    and _interval_complete[0]))
                    if complete and _interval_complete[0]:
                        if isinstance(_done_payload, dict) and \
                                _done_payload.get("control"):
                            _ctrl = str(_done_payload.get("control"))
                            if _ctrl == "resync_gap_unrecovered":
                                self._note_gap_declared(
                                    key, _done_payload.get(
                                        "observed_head_agg_id"),
                                    _done_payload.get(
                                        "watermark_agg_id"),
                                    persisted=bool(_done_payload.get(
                                        "_gap_holds_persisted")))
                            elif _ctrl == "unsubscribed":
                                self._reset_evaluated(key)
                        else:
                            self._note_evaluated_payload(
                                key, _done_payload)
                        if (_done_replaying or _done_tape_leg) \
                                and not cold and not legs_pending \
                                and pause_range[0] is not None:
                            _first, _through = pause_range[0]
                            pause_range[0] = None
                            pause_tape_legs[0] = False
                            if _first is not None and _through is not None:
                                self._note_evaluated_interval(
                                    key, _first, _through)
                            # HOLD 19196: the proven tape has now
                            # drained evaluated; only here may the
                            # degraded state lift.
                            if pause_clear_pending[0] is not None:
                                _episode = pause_clear_pending[0]
                                pause_clear_pending[0] = None
                                self._clear_symbol_resync_state(
                                    self._scope_of_key(key),
                                    episode=_episode)
                    elif _done_replaying or _done_in_tape_legs:
                        # Incomplete disposition: the pause range was
                        # not proven evaluated; never let a later
                        # payload claim it, and the degraded state
                        # stands for the recovery that covers it.
                        pause_range[0] = None
                        pause_tape_legs[0] = False
                        pause_clear_pending[0] = None
                    if _queue_done is not None:
                        _queue_done()

                # Collapsed window with ordered legs: expand when a
                # level inside its range makes sequence decisive, then
                # evaluate the legs in order (see _expand_window_legs).
                if not from_legs and isinstance(payload, dict) \
                        and not payload.get("control") \
                        and payload.get("legs"):
                    expanded = await self._expand_window_legs(key, payload)
                    if expanded:
                        if replaying and pause_range[0] is not None:
                            pause_tape_legs[0] = True
                        legs_pending.extend(expanded)
                        continue
                if not from_legs and isinstance(payload, dict) \
                        and not payload.get("control") \
                        and payload.get("venue_ts_end") is not None \
                        and payload.get("low") != payload.get("high"):
                    points = await self._timed_window_points(key, payload)
                    if points:
                        if replaying and pause_range[0] is not None:
                            pause_tape_legs[0] = True
                        legs_pending.extend(points)
                        continue

                # ── Ordered stream controls (in FIFO with this key's ticks) ──
                if isinstance(payload, dict) and payload.get("control"):
                    ctrl = str(payload.get("control"))
                    sym = self._scope_of_key(key)
                    if ctrl == "resync_start":
                        self._worker_degraded.add(key)
                    elif ctrl in ("resync_done", "unsubscribed",
                                  "resync_gap_unrecovered"):
                        # A saturation drop still pending (unaccepted, or
                        # accepted awaiting its cycle's resync_start) is
                        # outside this episode: keep this worker gated
                        # until the covering cycle's own resync_done.
                        # Same for an unpersisted evidence hold
                        # (blocker 3): a resync control never opens
                        # the gate while the durable hold write has
                        # not succeeded -- the gate lifts only after
                        # the write lands and replay completes.
                        if ctrl in ("unsubscribed",
                                    "resync_gap_unrecovered"):
                            # Sequence ended / gap declared and
                            # held: the lease-drop interval is
                            # settled by that disposition, never
                            # by a frontier that cannot cover it.
                            self.__dict__.setdefault(
                                "_worker_lease_resync_pending",
                                {}).pop(key, None)
                            self.__dict__.setdefault(
                                "_worker_lease_dropped",
                                {}).pop(key, None)
                        if sym not in self._saturation_pending() \
                                and sym not in self.__dict__.get(
                                    "_hold_persist_blocked_symbols", ()) \
                                and sym not in self.__dict__.get(
                                    "_legacy_gap_scopes", {}) \
                                and sym not in self.__dict__.get(
                                    "_boot_gap_scopes", {}) \
                                and not self._eval_failure_outstanding(
                                    key) \
                                and not self._lease_resync_outstanding(
                                    key):
                            self._worker_degraded.discard(key)
                        self.__dict__.get("_no_horizon_warned", set()).discard(key)
                        if ctrl == "resync_done" and self.unverified_windows():
                            log.warning(
                                "AlertService: %s resync complete with %d unverified replay window(s) so far; review stop edits made during the outage.",
                                key, self.unverified_windows(),
                            )
                        completion = payload.get("_resync_completion")
                        if completion is not None and completion is self._pending_resync_completion.get(sym):
                            completion.discard(key)
                            if not completion:
                                self._pending_resync_completion.pop(sym, None)
                                # A saturation drop whose resync request
                                # has not yet succeeded is outside this
                                # episode's window: stay degraded until
                                # the retry's own resync_done arrives.
                                if sym not in self._saturation_pending() \
                                        and sym not in self.__dict__.get(
                                            "_hold_persist_blocked_symbols", ()) \
                                        and sym not in self.__dict__.get(
                                            "_boot_gap_scopes", {}) \
                                        and not \
                                        self._eval_failure_outstanding_scope(
                                            sym) \
                                        and not \
                                        self._lease_resync_outstanding(
                                            key):
                                    self._degraded_symbols.discard(sym)
                    elif ctrl == "plan_candle_ready":
                        _TICK_COMMITS.set(set())
                        _TICK_CONTEXT.set({"key": key, "agg_start": None,
                                           "agg_end": None,
                                           "transitions": []})
                        async with self._triggers_lock:
                            plans = [t for t in self.active_triggers.get(key, ()) if t.get('native_order_kind') == 'PLAN']
                        if self._scope_of_key(key) in self.__dict__.get(
                                "_boot_gap_scopes", {}):
                            # Boot hole: no plan result/send over
                            # it until verified recovery lifts
                            # the gate (reviewer 20914).
                            plans = []
                        if key in self._worker_degraded:
                            _eligible = self._post_gap_live_ids(key, plans)
                            plans = [t for t in plans
                                     if t.get("id") in _eligible]
                        if key.endswith(':Spot') and spot_feed_enabled():
                            cutoff, now = scalar_spot_cutover_utc(), datetime.now(timezone.utc)
                            plans = [plan for plan in plans if not self._spot_cutover_held(plan, cutoff, now)]
                        if plans and not await self._ensure_tick_generation(key):
                            # Another live owner holds this symbol:
                            # do not evaluate here, request no
                            # catch-up, other symbols continue.
                            plans = []
                        for plan in plans:
                            await self._evaluate_core_triggers(plan, Decimal(0), Decimal(0))
                        await self._refresh_index_if_mutated(key)
                    _had_eval_failure = key in (
                        self.__dict__.get("_eval_failure_pending")
                        or {})
                    done()
                    if ctrl in ("resync_done", "unsubscribed",
                                "resync_gap_unrecovered"):
                        # done() settled this control's interval (a
                        # declared gap settles there, after the gate
                        # check above): lift the gate if that covered
                        # an evaluation-failure interval (HOLD 19080).
                        self._maybe_clear_eval_failure_gate(
                            key, sym, _had_eval_failure)
                    if ctrl in ("resync_done", "unsubscribed",
                                "resync_gap_unrecovered") and await self._cleanup_worker_if_idle(key, queue):
                        return
                    continue

                # ── استخراج بيانات التيك ──────────────────────────────
                if isinstance(payload, (list, tuple)):
                    if len(payload) == 4:
                        symbol, market, low_raw, high_raw = payload
                        close_raw = None  # no close in a 4-tuple: the stop fill falls back to the stop level
                    elif len(payload) >= 5:
                        symbol, market, low_raw, high_raw, close_raw = payload[:5]
                    else:
                        done(complete=False)
                        continue
                elif isinstance(payload, dict):
                    symbol    = payload.get("symbol")
                    market    = payload.get("market", "Futures")
                    low_raw   = payload.get("low")
                    high_raw  = payload.get("high")
                    close_raw = payload.get("close")  # absent -> None, never a manufactured high
                else:
                    done(complete=False)
                    continue

                try:
                    low_price   = Decimal(str(low_raw))
                    high_price  = Decimal(str(high_raw))
                    close_price = Decimal(str(close_raw)) if close_raw is not None else None
                except Exception:
                    done(complete=False)
                    continue

                tick = {
                    "high":  high_price,
                    "low":   low_price,
                    "close": close_price if close_price is not None else high_price,
                    # Wall-clock routing time is the evaluation clock (strategy
                    # engine last_tick_ts). The venue trade time travels
                    # separately and never substitutes for it.
                    "ts":    int(time.time()),
                    "venue_ts": payload.get("venue_ts") if isinstance(payload, dict) else None,
                    "agg_id":   payload.get("agg_id") if isinstance(payload, dict) else None,
                }

                # ── snapshot triggers لهذا الرمز ──────────────────────
                # Replay (backfill) ticks evaluate the CURRENT committed index
                # entries for the horizon id-set only — never stale copies — so
                # an activation or edit committed during the gap is honoured,
                # while triggers created during the gap stay outside.
                is_replay = isinstance(payload, dict) and bool(payload.get("replay"))

                _gate_scope = self._scope_of_key(key)
                if _gate_scope in self.__dict__.get(
                        "_boot_gap_scopes", {}) and not (
                        isinstance(payload, dict)
                        and payload.get("_held_replay_ids")):
                    # Boot-degraded scope (reviewer 20914): live
                    # ticks and ordinary replay over the hole are
                    # dropped unevaluated -- no result, no send --
                    # while healthy scopes evaluate.  Only the
                    # documented verified-recovery replay
                    # (_held_replay_ids, selective recovery on
                    # VERIFIED_READY evidence) may evaluate here,
                    # in true order; it is what heals the scope.
                    done(complete=False)
                    continue
                _live_partial_ids = None
                if not is_replay and key in self._worker_degraded \
                        and _gate_scope not in self.__dict__.get(
                            "_hold_persist_blocked_symbols", ()) \
                        and _gate_scope not in self.__dict__.get(
                            "_legacy_gap_scopes", {}):
                    async with self._triggers_lock:
                        _gate_current = list(
                            self.active_triggers.get(key, []))
                    _eligible = self._post_gap_live_ids(
                        key, _gate_current)
                    if _eligible:
                        # Post-gap triggers evaluate on this live tick;
                        # the gap horizon stays held and the interval
                        # stays incomplete for the watermark.
                        _live_partial_ids = _eligible
                if not is_replay and _live_partial_ids is None and (key in self._worker_degraded
                        or _gate_scope in self.__dict__.get(
                            "_hold_persist_blocked_symbols", ())
                        or _gate_scope in self.__dict__.get(
                            "_legacy_gap_scopes", {})):
                    if _gate_scope in self.__dict__.get(
                            "_hold_persist_blocked_symbols", ()) \
                            or _gate_scope in self.__dict__.get(
                                "_legacy_gap_scopes", {}):
                        # Live tick dropped while the symbol is held
                        # for an unpersisted hold write (or a pending
                        # legacy migration): remember the dropped agg
                        # range so every active trigger re-simulates
                        # it after the write/migration succeeds.
                        agg_id = payload.get("agg_id") \
                            if isinstance(payload, dict) else None
                        if type(agg_id) is int:
                            dropped = self.__dict__.setdefault(
                                "_hold_blocked_dropped", {})
                            scope = self._scope_of_key(key)
                            prior = dropped.get(scope)
                            dropped[scope] = (
                                min(prior[0], agg_id) if prior else agg_id,
                                max(prior[1], agg_id) if prior else agg_id)
                    # Ordered gating: a non-replay tick behind a resync_start is
                    # suspended until this worker consumes the resync_done.
                    # Unevaluated: its replay copy must close the gap
                    # before the durable watermark may pass it.
                    done(complete=False)
                    continue

                async with self._triggers_lock:
                    current = list(self.active_triggers.get(key, []))
                if replaying or handoff:
                    if (len(current) != 1 or current[0].get('id') != fence.rec_id
                            or not self._is_scalar_trailing(current[0])):
                        raise TrailingRecoveryStale('SCOPE_VERSION_CHANGED')
                    if replaying and any(self._is_price_condition_met(str(current[0]['side']), low_price, high_price, t.get('price'), 'TP')
                           for t in current[0].get('targets', ())):
                        raise TrailingRecoveryStale('TARGET_BOUNDARY_UNPROVEN')
                    triggers_for_key = current
                elif is_replay:
                    horizon_ids = payload.get("_routed_replay_horizon")
                    if horizon_ids is not None:
                        triggers_for_key = [t for t in current if t.get("id") in horizon_ids]
                    else:
                        # No horizon information (out-of-band replay): never
                        # silently drop — evaluate the current index.
                        # Fail-open stays (nothing is dropped); the warning is once
                        # per key per resync, not once per replayed tick.
                        _warned = self.__dict__.setdefault("_no_horizon_warned", set())
                        if key not in _warned:
                            _warned.add(key)
                            log.warning("AlertService: replay tick for %s without a horizon entry; evaluating current index (further ticks this resync not logged).", key)
                        triggers_for_key = current
                    venue_ts = payload.get("venue_ts")
                    if venue_ts is not None:
                        # Per-id creation horizon: a trade that predates the
                        # trigger's creation can never activate it.
                        triggers_for_key = [
                            t for t in triggers_for_key
                            if not _created_after_venue_ts(t, venue_ts)
                        ]
                    # Stop-edit history: judge this replay tick against the stop
                    # in force at its venue_ts, never the newest committed stop.
                    with self._diag_lock:
                        stop_edits = {k: list(v) for k, v in (getattr(self, "_stop_edits", None) or {}).items()}
                    window_end = payload.get("venue_ts_end") if isinstance(payload, dict) else None
                    window_start = payload.get("venue_ts_start", venue_ts) if isinstance(payload, dict) else venue_ts
                    _window_new_holds = []
                    _window_holds_declared = False
                    if stop_edits:
                        substituted = []
                        for t in triggers_for_key:
                            pts = stop_edits.get((t.get("item_type"), t.get("id")))
                            if pts and window_end is not None and window_start is not None and any(
                                int(window_start) < int(st_) <= int(window_end) for st_, _ in pts
                            ):
                                # A stop edit lies INSIDE a collapsed window: the stop
                                # in force at the crossing is unprovable from
                                # folded extremes. Hold the recommendation
                                # (owner-only, durable) -- never judge it
                                # with either stop and never let the next
                                # live tick close it on a post-return price.
                                self._unverified_windows = getattr(self, "_unverified_windows", 0) + 1
                                _new = self._hold_evidence_gap([{
                                    "key": key,
                                    "item_type": t.get("item_type") or "recommendation",
                                    "id": t.get("id"),
                                    "symbol": key.partition(":")[0],
                                    "market": key.partition(":")[2] or "Futures",
                                    "reason": "STOP_EDIT_INSIDE_WINDOW",
                                    "window_start_ms": int(window_start) if window_start is not None else None,
                                    "window_end_ms": int(window_end) if window_end is not None else None,
                                }])
                                _window_holds_declared = True
                                _window_new_holds.extend(_new)
                                log.warning(
                                    "AlertService: UNVERIFIED replay window for %s trigger id=%s: stop edited inside window [%s..%s] ms; recommendation held for owner treatment (total unverified: %d).",
                                    key, t.get("id"), window_start, window_end, self._unverified_windows,
                                )
                                continue
                            if pts:
                                eff = _stop_in_force(pts, window_start)
                                if eff is None:
                                    # Pre-edit stop unknown (legacy
                                    # event without its replaced
                                    # stop): hold, never judge the
                                    # past with the new stop.
                                    _new = self._hold_evidence_gap([{
                                        "key": key,
                                        "item_type": t.get("item_type")
                                        or "recommendation",
                                        "id": t.get("id"),
                                        "symbol": key.partition(":")[0],
                                        "market": key.partition(":")[2]
                                        or "Futures",
                                        "reason":
                                            "STOP_HISTORY_ORIGIN_UNKNOWN",
                                        "window_start_ms":
                                            int(window_start)
                                            if window_start is not None
                                            else None,
                                        "window_end_ms":
                                            int(window_end)
                                            if window_end is not None
                                            else int(window_start)
                                            if window_start is not None
                                            else None,
                                    }])
                                    _window_holds_declared = True
                                    _window_new_holds.extend(_new)
                                    continue
                                if eff != t.get("stop_loss"):
                                    t = dict(t)
                                    t["stop_loss"] = eff
                            substituted.append(t)
                        triggers_for_key = substituted
                    if _window_holds_declared:
                        _window_persisted = True
                        if _window_new_holds:
                            _window_persisted = await \
                                self._persist_evidence_holds(
                                    _window_new_holds)
                        _scope = self._scope_of_key(key)
                        if not _window_persisted \
                                or self._hold_persist_debt(_scope) \
                                or self._hold_cleanup_debt(_scope):
                            # Hold not durable yet (HOLD 19073/19080
                            # family): completing this interval could
                            # save a mark past a hold a restart would
                            # never see -- including a re-declared
                            # window hold whose changed list is empty
                            # over standing persistence debt.
                            _interval_complete[0] = False
                else:
                    triggers_for_key = current
                    if _live_partial_ids is not None:
                        triggers_for_key = [
                            t for t in triggers_for_key
                            if t.get("id") in _live_partial_ids]

                _held = self._held_map()
                if _held:
                    _held_replay_ids = payload.get("_held_replay_ids") \
                        if isinstance(payload, dict) else None
                    triggers_for_key = [
                        t for t in triggers_for_key
                        if not self._is_evidence_held(key, t)
                        or (is_replay and _held_replay_ids is not None
                            and t.get("id") in _held_replay_ids)]
                if not triggers_for_key:
                    self._note_held_replay_complete(payload)
                    done(complete=_live_partial_ids is None)
                    if is_replay or _held:
                        continue  # held/empty horizon: skip, keep the worker
                    if await self._cleanup_worker_if_idle(key, queue):
                        return
                    continue  # newer queued ticks/controls still belong to this worker

                if key.endswith(':Spot') and spot_feed_enabled():
                    cutoff, now = scalar_spot_cutover_utc(), datetime.now(timezone.utc)
                    triggers_for_key = [t for t in triggers_for_key if not self._spot_cutover_held(t, cutoff, now)]
                    if not triggers_for_key:
                        # Keep the symbol worker and its control FIFO healthy;
                        # a held recommendation remains visible in the index.
                        # Unevaluated for the held triggers: a held
                        # page ending here aborts, never clears.
                        self._note_held_replay_complete(
                            payload, failed=True)
                        done(complete=_live_partial_ids is None)
                        continue

                with self._diag_lock:
                    st = self._worker_stats.setdefault(key, {"processed": 0})
                    st["tick_started"] = time.monotonic()
                    st["low"], st["high"] = str(low_price), str(high_price)
                    st["n_triggers"] = len(triggers_for_key)
                    vts = payload.get("venue_ts") if isinstance(payload, dict) else None
                    wm = getattr(self, "_symbol_last_venue_ts", None)
                    if isinstance(vts, (int, float)) and wm is not None:
                        sym = self._scope_of_key(key)
                        if vts > wm.get(sym, 0):
                            wm[sym] = int(vts)

                _TICK_COMMITS.set(set())
                _tick_interval = self._payload_agg_interval(payload)
                _TICK_CONTEXT.set({
                    "key": key,
                    "agg_start": _tick_interval[0] if _tick_interval else None,
                    "agg_end": _tick_interval[1] if _tick_interval else None,
                    "transitions": []})
                # Lease ownership in hand before any lifecycle
                # transaction opens (fencing, 3.3), for every tick
                # shape.  Not owned here (another live owner holds
                # the symbol, or stopping), or a post-acquisition
                # resync still owes the dropped interval: skip
                # unevaluated and record the sequenced drop, so
                # ownership landing here re-simulates it in order
                # instead of the next live price judging past it.
                # While a live rival holds the symbol no catch-up
                # is requested from it; other symbols continue.
                if not await self._ensure_tick_generation(
                        key, replay=bool(
                            is_replay or replaying or handoff)):
                    if not self.__dict__.get("_stopping"):
                        self._note_lease_dropped_tick(key, payload)
                    done(complete=False)
                    continue
                # ── Evaluation ────────────────────────────────────────
                strategy_actions = await self._evaluate_strategy_actions(key, triggers_for_key, tick)
                trailing_states = {a.rec_id: self.strategy_engine.snapshot_item(a.rec_id) for a in strategy_actions
                                   if isinstance(a, MoveSLAction) and (a.metadata or {}).get('mode') == 'TRAILING'}
                crossing = ScalarCrossing.from_stream_point(payload, market, symbol, low_price, high_price, close_price) if isinstance(payload, dict) else None
                crossing_kw = {"venue_crossing": crossing} if crossing is not None else {}
                if crossing is not None:
                    strategy_actions = [
                        replace(action, venue_crossing=crossing)
                        if isinstance(action, CloseAction) and action.reason == "PROFIT_STOP_HIT" else action
                        for action in strategy_actions
                    ]

                core_actions: List[BaseAction] = []
                # Phase-4 live wiring: on a live tick the crossed-level
                # index selects only triggers whose entry/target/stop
                # (incl. ratcheted trailing/BE stop) this range touches,
                # plus triggers carrying a non-price duty.  Replay,
                # trailing-tape and handoff ticks keep evaluating the
                # full horizon exactly as before -- recovery semantics
                # are not this batch's to change.  Strategy actions
                # above still see every trigger (trailing/BE/time
                # duties are per-tick, not level touches).
                _crossed_bypass = bool(is_replay or replaying or handoff)
                core_triggers = triggers_for_key if _crossed_bypass else \
                    self._crossed_candidates(key, triggers_for_key, low_price, high_price)
                for trig in core_triggers:
                    try:
                        # Evaluation itself is a pure price decision and
                        # stays on this loop; _evaluate_core_triggers
                        # offloads only an actual lifecycle DB write to a
                        # worker thread, so a blocked remote DB cannot
                        # park this shared loop and a tick that touches
                        # no level pays no thread/loop creation. Native
                        # triggers likewise stay on the loop (their
                        # evidence owner is mutated by the streamer
                        # here); their DB segments are offloaded inside.
                        acts = await self._evaluate_core_triggers(
                            trig, high_price, low_price, close_price, **crossing_kw,
                            **({'trailing_fence': fence} if handoff else {}))
                        if acts:
                            core_actions.extend(acts)
                    except TrailingRecoveryStale:
                        raise
                    except Exception as _e:
                        if handoff:
                            raise
                        # Swallowed for liveness, never for proof
                        # (HOLD 19073): this tick is unevaluated for
                        # this trigger, so its interval must not
                        # complete and the saved watermark must stay
                        # below it until replay covers it. And the
                        # failure must heal itself and show to the
                        # owner (HOLD 19080): mark degraded, gate
                        # later live ticks, and request resync
                        # re-simulation from this interval. Held
                        # replay and trailing-restart replay already
                        # own their recovery and owner visibility
                        # (standing hold / trailing pause), so they
                        # do not start a second recovery here.
                        _interval_complete[0] = False
                        if isinstance(_e, (StaleLeaseError, StaleGenerationError,
                                          LeaseHeldError)):
                            # Fenced whole: this process no longer
                            # owns the symbol, so no evaluation
                            # failure is recorded and no catch-up
                            # is requested from the live owner; the
                            # grant is already dropped and named
                            # owner-visible.  The sequenced drop is
                            # recorded: ownership landing here
                            # re-simulates it in order.
                            self._note_lease_dropped_tick(
                                key, payload)
                            log.error(
                                "core_evaluate fenced stale id=%s "
                                "key=%s; drop recorded for "
                                "re-simulation on ownership",
                                trig.get("id"), key)
                        else:
                            if not replaying and not (
                                    isinstance(payload, dict)
                                    and payload.get("_held_replay_ids")
                                    is not None):
                                self._note_core_eval_failure(key, payload)
                            log.error("core_evaluate failed id=%s (%s)", trig.get("id"), type(_e).__name__)
                if not _crossed_bypass:
                    self._crossed_note_evaluated(key, core_triggers)

                all_actions = strategy_actions + core_actions

                if not all_actions:
                    await self._refresh_index_if_mutated(key)
                    self._mark_tick_finished(key)
                    if _interval_complete[0]:
                        self._note_held_replay_complete(payload)
                    done(complete=_live_partial_ids is None)
                    continue

                try:
                    write_kwargs = {}
                    if replaying:
                        write_kwargs['trailing_fence'] = fence
                        write_kwargs['trailing_point'] = TrailingPoint.from_payload(dict(payload, replay=False), key)
                    else:
                        if handoff:
                            write_kwargs['trailing_fence'] = fence
                        live_point = TrailingPoint.from_payload(payload, key)
                        if live_point is not None:
                            write_kwargs['trailing_point'] = live_point
                    if write_kwargs and trailing_states:
                        write_kwargs['trailing_states'] = trailing_states
                    await self._dispatch_actions(all_actions, triggers_for_key, **write_kwargs)
                    await self._refresh_index_if_mutated(key)
                    terminal = any(isinstance(a, CloseAction) for a in all_actions)
                    if (handoff or replaying) and terminal:
                        cold.clear()
                        self._trailing_restore_active.discard(fence.rec_id)
                        fence = None
                finally:
                    self._mark_tick_finished(key)
                    if _interval_complete[0]:
                        self._note_held_replay_complete(payload)

                done(complete=_live_partial_ids is None)

            except TrailingRecoveryStale as exc:
                self._note_held_replay_complete(
                    locals().get("payload"), failed=True)
                unresolved = [payload, *cold] if replaying else ()
                cold.clear()
                pause_range[0] = None
                pause_tape_legs[0] = False
                bounds = (payload['agg_id'], pause_replay_through) if replaying and pause_replay_through is not None else None
                refreshed = await self._abandon_trailing_restart(key, fence, str(exc), bounds=bounds)
                fence = None
                if handoff:
                    # No stale write occurred. Judge this same real observation once with
                    # the refreshed ordinary live index; do not drop it or wait for another.
                    pending_live = payload
                if not refreshed or self._paused_symbol(key) is not None:
                    self._pause_trailing_db(key, queue, pending_live, replay=unresolved)
                    pending_live = None
                    if pause_clear_pending[0] is not None \
                            and queue.trailing_db_pause is not None:
                        # HOLD 19196: the transport episode stays
                        # open across the re-pause; its final
                        # disposition clears the degraded state.
                        queue.trailing_db_pause.transport_started = True
                        pause_clear_pending[0] = None
                elif pause_clear_pending[0] is not None:
                    # Gap declared settled by the abandon above:
                    # final disposition, degraded state may lift.
                    _episode = pause_clear_pending[0]
                    pause_clear_pending[0] = None
                    self._clear_symbol_resync_state(
                        self._scope_of_key(key), episode=_episode)
            except asyncio.CancelledError:
                log.debug("AlertService: worker cancelled for %s", key)
                # A held page ending on this payload was not
                # evaluated: wake its emitter to abort promptly
                # instead of parking in the 120s page wait.
                self._note_held_replay_complete(
                    locals().get("payload"), failed=True)
                if self._stopping:
                    break
                if waiting_without_fence:
                    raise  # no observation removed and no local proof state to recover
                raise RuntimeError("RESYNC_WORKER_OBSERVATION_UNSETTLED") from None
            except Exception as _e:
                log.error("AlertService: unexpected error in worker for %s (%s)", key, type(_e).__name__)
                # Dropped unevaluated: a held page ending here
                # aborts promptly instead of parking its emitter
                # in the 120s page wait.
                self._note_held_replay_complete(
                    locals().get("payload"), failed=True)
                if isinstance(_e, (StaleLeaseError,
                                   StaleGenerationError,
                                   LeaseHeldError)) \
                        and not self.__dict__.get("_stopping"):
                    # Fenced whole at dispatch/staging: record the
                    # sequenced drop for re-simulation once
                    # ownership lands here, as at the tick gate.
                    self._note_lease_dropped_tick(
                        key, locals().get("payload"))
                if not replaying and not handoff \
                        and _payload_queue_done[0] is not None \
                        and not _payload_done[0]:
                    # The queue item is settled incomplete, never
                    # left unfinished: a lease DB failure at the
                    # tick gate must not park queue.join() (and
                    # every drain behind it) forever.
                    done(complete=False)
                if replaying or handoff:
                    unresolved = [payload, *cold] if replaying else ()
                    cold.clear()
                    pause_range[0] = None
                    pause_tape_legs[0] = False
                    bounds = (payload['agg_id'], pause_replay_through) if replaying and pause_replay_through is not None else None
                    refreshed = await self._abandon_trailing_restart(key, fence, 'WRITER_UNVERIFIED', bounds=bounds)
                    fence = None
                    paused = not refreshed or self._paused_symbol(key) is not None
                    if paused:
                        self._pause_trailing_db(key, queue, payload if handoff else pending_live, replay=unresolved)
                        pending_live = None
                        if pause_clear_pending[0] is not None \
                                and queue.trailing_db_pause is not None:
                            queue.trailing_db_pause.transport_started = True
                            pause_clear_pending[0] = None
                    elif pause_clear_pending[0] is not None:
                        _episode = pause_clear_pending[0]
                        pause_clear_pending[0] = None
                        self._clear_symbol_resync_state(
                            self._scope_of_key(key),
                            episode=_episode)
                    if handoff and not paused:
                        # A generic writer failure may be after a commit. Do not re-issue it.
                        self._note_evaluated_payload(key, payload)
                        queue.task_done()

    # Guards lazy creation of the eval-state lock for instances built
    # without __init__ (tests); production instances create it in __init__.
    _eval_state_init_lock = threading.Lock()

    def _eval_lock(self) -> threading.Lock:
        lock = self.__dict__.get("_eval_state_lock")
        if lock is None:
            with AlertService._eval_state_init_lock:
                lock = self.__dict__.setdefault("_eval_state_lock", threading.Lock())
        return lock

    def note_committed_mutation(self, asset: Any, market: Any) -> None:
        """Called by the lifecycle right after a COMMIT. Inside a worker tick it records the symbol key, so the worker
        refreshes the index even if a later step of the handler (card update, notification) raises. Never raises.
        The key mirrors the index builder exactly (asset.upper():market, a NULL market is indexed as Futures)."""
        try:
            bag = _TICK_COMMITS.get()
            if bag is not None:
                with self._eval_lock():
                    bag.add(f"{str(getattr(asset, 'value', asset)).upper()}:{index_market(market)}")
        except Exception as _e:
            log.error("note_committed_mutation failed (%s)", type(_e).__name__)

    def _mark_mutated(self, trigger: Dict[str, Any]) -> None:
        """A lifecycle handler is about to change this trigger's item (activation, target hit, invalidation). Remember the
        symbol key so the worker refreshes the index before it evaluates the next queued tick."""
        try:
            key = f"{str(trigger.get('asset')).upper()}:{index_market(trigger.get('market', 'Futures'))}"
            with self._eval_lock():
                self.__dict__.setdefault("_mutated_keys", set()).add(key)
        except Exception as _e:
            log.error("mark_mutated failed (%s)", type(_e).__name__)

    async def _refresh_index_if_mutated(self, key: str) -> None:
        """Post-commit rebuilds are only SCHEDULED on the loop, so a tick already queued behind the mutating tick would be
        judged against the old snapshot and a one-time touch of the new level could be lost for good. Refresh once, inline,
        for this symbol before the worker takes the next tick. Single attempt: on failure the scheduled retrying rebuild and
        the periodic sync stay the fallbacks. Other symbols' workers are not blocked."""
        bag = _TICK_COMMITS.get()
        # Check-and-discard atomically against worker threads still
        # marking other symbols (and, for a late mark of this symbol,
        # the scheduled rebuild remains the fallback, as before).
        with self._eval_lock():
            committed = bool(bag) and key in bag
            if bag is not None:
                bag.discard(key)
            mutated = self.__dict__.setdefault("_mutated_keys", set())
            if key not in mutated and not committed:
                return
            mutated.discard(key)
        try:
            await self.build_triggers_index_preserving_state()
        except Exception as _e:
            log.error("Inline index refresh failed (%s)", type(_e).__name__)

    async def _dispatch_actions(self, all_actions: List[BaseAction], triggers_for_key: List[Dict[str, Any]], *,
                                trailing_point: TrailingPoint | None = None,
                                trailing_fence: TrailingRecoveryFence | None = None,
                                trailing_states: dict | None = None) -> None:
        """Run strategy/core actions. Every action targets a RECOMMENDATION id: an action whose
        id has no recommendation trigger (e.g. a user-trade id) is never applied (F-54)."""
        all_actions = [
            a for a in all_actions
            if self._find_user_id_for_rec(a.rec_id, triggers_for_key, _present_only=True)
        ]
        if not all_actions:
            return
        # Preserve close precedence over other action types and use the first close
        # for each recommendation (strategy actions precede core), not one per batch.
        close_ids = set()
        for close_action in all_actions:
            if not isinstance(close_action, CloseAction) or close_action.rec_id in close_ids:
                continue
            close_ids.add(close_action.rec_id)
            try:
                # Lifecycle DB work runs in a worker thread (see
                # _run_off_loop); engine state stays on this loop.
                await self._run_off_loop(lambda close_action=close_action:
                    self.lifecycle_service.close_recommendation_async(
                        rec_id=close_action.rec_id,
                        user_id=self._find_user_id_for_rec(
                            close_action.rec_id, triggers_for_key
                        ),
                        exit_price=close_action.price,
                        reason=getattr(close_action, "reason", "CLOSE"),
                        rebuild_alerts=False,
                        **({"trailing_fence": trailing_fence} if trailing_fence is not None else {}),
                        **({"venue_crossing": close_action.venue_crossing} if close_action.venue_crossing is not None else {}),
                    ))
            except Exception as _e:
                if trailing_fence is not None:
                    raise
                log.error("close_recommendation_async failed rec=%s (%s)", close_action.rec_id, type(_e).__name__)
            try:
                self.strategy_engine.clear_state(close_action.rec_id)
            except Exception as _exc:
                _log_swallowed(log, "alert_service:430", _exc, level=logging.WARNING)
        if close_ids:
            return

        for act in all_actions:
            try:
                if isinstance(act, MoveSLAction):
                    await self._run_off_loop(lambda act=act:
                        self.lifecycle_service.update_sl_for_user_async(
                            rec_id=act.rec_id,
                            user_id=self._find_user_id_for_rec(
                                act.rec_id, triggers_for_key
                            ),
                            new_sl=act.new_sl,
                            engine_mode=(act.metadata or {}).get("mode"),
                            **({'trailing_point': trailing_point, 'trailing_state': trailing_states.get(act.rec_id),
                                'trailing_expected_version': triggers_for_key[0].get('trailing_version')}
                               if trailing_point is not None and trailing_states and len(triggers_for_key) == 1
                               and 'trailing_version' in triggers_for_key[0] and (act.metadata or {}).get('mode') == 'TRAILING' else {}),
                            **({'trailing_fence': trailing_fence} if trailing_fence is not None else {}),
                        ))
                elif isinstance(act, AlertAction):
                    if hasattr(self.lifecycle_service, "send_alert_async"):
                        try:
                            await self.lifecycle_service.send_alert_async(
                                rec_id=act.rec_id,
                                level=getattr(act, "level", "info"),
                                message=getattr(act, "message", ""),
                                metadata=getattr(act, "metadata", None),
                            )
                        except Exception as _exc:
                            _log_swallowed(log, "alert_service:454", _exc, level=logging.WARNING)
            except Exception as _e:
                if trailing_fence is not None:
                    raise
                log.error("Action %s failed rec=%s (%s)", type(act), getattr(act, "rec_id", None), type(_e).__name__)

    # ── Phase-4 crossed-level index: live candidate selection ─────────
    # The index only SELECTS; _evaluate_core_triggers remains the one
    # decision writer with every existing rule (reference approach,
    # wrong-side LIMIT, stop-before-entry, processed events, paper
    # fill).  A trigger is evaluated on a live tick iff a level of it
    # is touched by the tick range or it carries a non-price duty
    # (native evidence, stuck-final settlement, first evaluation /
    # reference establishment, or a level set that cannot be indexed
    # exactly -- corrupt values keep today's failure semantics).
    # Selection is a superset of effect-capable triggers: including an
    # extra trigger is harmless, missing one would change a result.
    _crossed_state_init_lock = threading.Lock()

    def _crossed_state(self):
        lock = self.__dict__.get("_crossed_lock")
        if lock is None:
            with AlertService._crossed_state_init_lock:
                lock = self.__dict__.setdefault("_crossed_lock", threading.Lock())
                self.__dict__.setdefault("_crossed_index", CrossedLevelIndex())
                self.__dict__.setdefault("_crossed_always", {})
                self.__dict__.setdefault("_crossed_known", set())
                self.__dict__.setdefault("_crossed_last", {})
        return lock

    @staticmethod
    def _crossed_identity(trigger):
        return (trigger.get("item_type", "recommendation"), trigger.get("id"))

    def _crossed_reference_peek(self, identity):
        with self._eval_lock():
            return self.__dict__.setdefault("_entry_references", {}).get(identity)

    def _crossed_levels_for_trigger(self, key, trigger, *, stop_kind_hint=None):
        """(levels, always) for one trigger dict, exactly as written.

        ``always`` means evaluate every live tick: a non-price duty or
        a level set that cannot be represented exactly.  Never raises.
        """
        identity = self._crossed_identity(trigger)
        rec_id = f"{identity[0]}:{identity[1]}"
        symbol, _, market = key.partition(":")
        market = market or "Futures"
        side = str(getattr(trigger.get("side"), "value", trigger.get("side")) or "").upper()
        status = str(getattr(trigger.get("status"), "value", trigger.get("status")) or "").upper()
        pending = status in ("PENDING", "WATCHLIST", "PENDING_ACTIVATION")
        active = status in ("ACTIVE", "ACTIVATED")
        if (trigger.get("native_order_kind") is not None or not (pending or active)
                or side not in ("LONG", "SHORT") or market not in ("Spot", "Futures")
                or not symbol):
            return (), True
        if active and self._stuck_final_target(trigger) is not None:
            return (), True
        done = trigger.get("processed_events") or set()
        levels = []
        try:
            if pending and "ACTIVATED" not in done:
                entry = _decimal_or_none(trigger.get("entry"))
                if entry is None:
                    return (), True
                reference = trigger.get("reference_price")
                if reference is None:
                    reference = self._crossed_reference_peek(identity)
                levels.append(IndexedLevel(
                    rec_id, market, symbol, side, "ENTRY", entry, "PENDING",
                    leg=0,
                    order_type=str(getattr(trigger.get("order_type"), "value",
                                           trigger.get("order_type")) or "LIMIT"),
                    reference_price=_decimal_or_none(reference)))
            if "SL_HIT" not in done and "FINAL_CLOSE" not in done:
                stop = _decimal_or_none(trigger.get("stop_loss"))
                if stop is None:
                    return (), True
                mode = str(stop_kind_hint or trigger.get("profit_stop_mode") or "").upper()
                kind = mode if (mode in ("TRAILING_STOP", "BREAK_EVEN")
                                or (mode in ("TRAILING", "BREAK_EVEN")
                                    and trigger.get("profit_stop_active"))) else "STOP"
                kind = {"TRAILING": "TRAILING_STOP"}.get(kind, kind)
                levels.append(IndexedLevel(
                    rec_id, market, symbol, side, kind, stop,
                    "PENDING" if pending else "ACTIVE"))
            for number, target in enumerate(trigger.get("targets") or (), 1):
                if f"TP{number}_HIT" in done:
                    continue
                if not isinstance(target, dict):
                    return (), True
                price = _decimal_or_none(target.get("price"))
                if price is None:
                    return (), True
                share = _decimal_or_none(target.get("close_percent"))
                levels.append(IndexedLevel(
                    rec_id, market, symbol, side, "TARGET", price,
                    "PENDING" if pending else "ACTIVE",
                    share=share, target=number))
            # Fixed profit-stop touch is a strategy close; index its
            # written level so the trigger is selected on that tick
            # too (strategy evaluation itself still sees every trigger).
            if active and trigger.get("profit_stop_active") \
                    and str(trigger.get("profit_stop_mode") or "").upper() == "FIXED":
                profit = _decimal_or_none(trigger.get("profit_stop_price"))
                if profit is not None:
                    levels.append(IndexedLevel(
                        rec_id, market, symbol, side, "TARGET", profit,
                        "ACTIVE", target=len(trigger.get("targets") or ()) + 1))
        except Exception as _e:
            _log_swallowed(log, "alert_service:crossed_levels", _e, level=logging.DEBUG)
            return (), True
        return tuple(levels), False

    def _crossed_sync_trigger_locked(self, key, trigger, *, stop_kind_hint=None,
                                     collect=None):
        identity = self._crossed_identity(trigger)
        rec_id = f"{identity[0]}:{identity[1]}"
        if collect is None:
            self._crossed_index.remove_recommendation(rec_id)
        levels, always = self._crossed_levels_for_trigger(
            key, trigger, stop_kind_hint=stop_kind_hint)
        # First evaluation carries duties beyond price (late flag,
        # approach-reference establishment): evaluate it whatever the
        # range, then _crossed_note_evaluated re-indexes exactly.
        with self._eval_lock():
            first_pending = identity not in self.__dict__.setdefault("_first_eval_done", set())
        if first_pending:
            always = True
        if levels:
            if collect is None:
                for level in levels:
                    self._crossed_index.add(level)
            else:
                collect.extend(levels)
        bucket = self._crossed_always.setdefault(key, set())
        if always:
            bucket.add(identity)
        else:
            bucket.discard(identity)
        self._crossed_known.add(identity)

    def _crossed_sync_trigger(self, key, trigger, *, stop_kind_hint=None):
        try:
            with self._crossed_state():
                self._crossed_sync_trigger_locked(
                    key, trigger, stop_kind_hint=stop_kind_hint)
        except Exception as _e:
            # Fail open: an unindexable trigger is evaluated every tick,
            # exactly as before this wiring.
            log.error("crossed index sync failed (%s)", type(_e).__name__)
            try:
                with self._crossed_state():
                    self._crossed_always.setdefault(key, set()).add(
                        self._crossed_identity(trigger))
                    self._crossed_known.add(self._crossed_identity(trigger))
            except Exception as _e2:
                _log_swallowed(
                    log, "alert_service:crossed_sync_trigger_recovery", _e2)

    def _crossed_sync_remove(self, item_type, item_id):
        try:
            identity = (item_type, item_id)
            with self._crossed_state():
                self._crossed_index.remove_recommendation(f"{item_type}:{item_id}")
                for bucket in self._crossed_always.values():
                    bucket.discard(identity)
                self._crossed_known.discard(identity)
        except Exception as _e:
            log.error("crossed index remove failed (%s)", type(_e).__name__)

    def _crossed_sync_all(self, new_index):
        try:
            with self._crossed_state():
                self._crossed_index = CrossedLevelIndex()
                self._crossed_always = {}
                self._crossed_known = set()
                collected = []
                for key, triggers in (new_index or {}).items():
                    for trigger in triggers or ():
                        self._crossed_sync_trigger_locked(
                            key, trigger, collect=collected)
                if collected:
                    self._crossed_index.bulk_add(collected)
        except Exception as _e:
            # Fail open wholesale: with no known set, candidate
            # selection evaluates every trigger as before.
            log.error("crossed index rebuild failed (%s)", type(_e).__name__)
            try:
                with self._crossed_state():
                    self._crossed_index = CrossedLevelIndex()
                    self._crossed_always = {}
                    self._crossed_known = set()
            except Exception as _e2:
                _log_swallowed(
                    log, "alert_service:crossed_sync_all_recovery", _e2)

    def _crossed_candidates(self, key, triggers, low_price, high_price):
        """Triggers a live tick must evaluate, in index order.

        Fail-open on any selector error: the full list, as before.
        """
        try:
            symbol, _, market = key.partition(":")
            with self._crossed_state():
                if triggers and not self._crossed_known:
                    # Manual/test index or a failed sync: self-heal from
                    # the snapshot the worker is about to judge.
                    for trigger in triggers:
                        self._crossed_sync_trigger_locked(key, trigger)
                touched = {
                    tuple(c.level.recommendation_id.split(":", 1))
                    for c in self._crossed_index.touched(
                        market=market or "Futures", symbol=symbol,
                        low_price=low_price, high_price=high_price)
                }
                # recommendation_id is "item_type:id"; ids are ints in
                # the trigger dicts, so compare in that form too.
                touched_ids = set()
                for item_type, raw_id in touched:
                    try:
                        touched_ids.add((item_type, int(raw_id)))
                    except (TypeError, ValueError):
                        touched_ids.add((item_type, raw_id))
                always = set(self._crossed_always.get(key, ()))
                known = set(self._crossed_known)
                selected = []
                for trigger in triggers:
                    identity = self._crossed_identity(trigger)
                    if identity in touched_ids or identity in touched \
                            or identity in always or identity not in known:
                        selected.append(trigger)
                self._crossed_last = {
                    "key": key, "total": len(triggers),
                    "candidates": len(selected),
                    "touched": len(touched_ids), "always": len(always),
                    "levels": len(self._crossed_index),
                }
                return selected
        except Exception as _e:
            log.error("crossed candidate selection failed (%s)", type(_e).__name__)
            return list(triggers)

    def _crossed_note_evaluated(self, key, candidates):
        """Re-index evaluated candidates: first-evaluation duty is now
        discharged and the approach reference is known, so the next
        tick selects by exact levels alone."""
        for trigger in candidates or ():
            self._crossed_sync_trigger(key, trigger)

    def _crossed_diagnostics(self):
        try:
            with self._crossed_state():
                return {
                    "levels": len(self._crossed_index),
                    "known_triggers": len(self._crossed_known),
                    "always_triggers": sum(
                        len(v) for v in self._crossed_always.values()),
                    "last_selection": dict(self._crossed_last),
                }
        except Exception:
            return {"levels": None, "known_triggers": None,
                    "always_triggers": None, "last_selection": {}}

    async def _evaluate_strategy_actions(self, key: str, triggers_for_key: List[Dict[str, Any]], tick: Dict[str, Any]) -> List[BaseAction]:
        """Strategy-engine actions. Engine state/locks are keyed by bare id, and its
        actions are applied through recommendation-only lifecycle methods, so only
        recommendation triggers are evaluated here. UserTrade protection stays
        unevaluated until B8/D7 defines its own action path (F-54)."""
        rec_triggers = [t for t in triggers_for_key
                        if t.get("item_type") == "recommendation" and t.get("native_order_kind") is None]
        strategy_actions: List[BaseAction] = []
        if rec_triggers:
            try:
                batch = await self.strategy_engine.evaluate_batch(rec_triggers, tick)
                if batch:
                    strategy_actions.extend(batch)
            except Exception as _e:
                log.error("evaluate_batch failed key=%s (%s)", key, type(_e).__name__)
        return strategy_actions

    async def _cleanup_worker_if_idle(self, key: str, queue: asyncio.Queue) -> bool:
        """Retire an empty, inactive worker without losing ordered controls."""
        async with self._workers_lock:
            if self._symbol_queues.get(key) is not queue or not queue.empty() or self.active_triggers.get(key):
                return False
            if self.__dict__.get("_dispatch_pending", {}).get(key):
                return False  # parked evidence still owes this worker
            self._unregister_symbol_worker(key)
        return True

    def _unregister_symbol_worker(self, key: str) -> None:
        # Registry writes have no suspension point; the worker and its done
        # callback run on the same loop as the router.
        self._symbol_queues.pop(key)
        self._symbol_workers.pop(key, None)
        with self._diag_lock:
            self._worker_stats.pop(key, None)
            self._symbol_last_tick.pop(key, None)
        with self._diag_lock:
            self._workers_cleaned += 1
        log.debug("AlertService: worker cleaned up for %s", key)

    # ─────────────────────────────────────────────────────────────────────────
    # Index builders — thread-safe
    # ─────────────────────────────────────────────────────────────────────────

    def build_trigger_data_from_orm(
        self, item_orm: Union[Recommendation, UserTrade], *, committed_plan_handoff=False
    ) -> Optional[Dict[str, Any]]:
        """تحويل ORM إلى trigger dict."""
        try:
            if isinstance(item_orm, Recommendation):
                rec = item_orm
                entry_dec = _to_decimal(rec.entry)
                sl_dec    = _to_decimal(rec.stop_loss)
                targets_list = [
                    {
                        "price": _to_decimal(t.get("price")) if isinstance(t, dict) else Decimal(0),
                        "close_percent": t.get("close_percent", 0.0) if isinstance(t, dict) else 0.0,
                    }
                    for t in (rec.targets or [])
                ]
                user = getattr(rec, "analyst", None)
                if not user:
                    log.warning("Skipping Rec %s: analyst missing.", rec.id)
                    return None
                from capitalguard.application.services.native_stage_b_recovery import live_plan_trigger

                return {
                    **(live_plan_trigger(rec, committed_handoff=committed_plan_handoff) or {}),
                    "id": rec.id,
                    "item_type": "recommendation",
                    "user_id": str(user.telegram_user_id),
                    "user_db_id": rec.analyst_id,
                    "asset": rec.asset,
                    "side": rec.side,
                    "entry": entry_dec,
                    "stop_loss": sl_dec,
                    "targets": targets_list,
                    "status": rec.status,
                    "order_type": rec.order_type,
                    "native_order_kind": getattr(rec, "native_order_kind", None),
                    "native_acceptance_revision": getattr(rec, "native_acceptance_revision", None),
                    "market": index_market(rec.market),
                    # Stored open size, for the legacy stuck-row settlement
                    # drive in _evaluate_core_triggers (ACTIVE 0.00 with
                    # the final target already recorded).
                    "open_size_percent": (Decimal(str(rec.open_size_percent))
                                          if getattr(rec, "open_size_percent", None) is not None
                                          else None),
                    "processed_events": {
                        e.event_type for e in (getattr(rec, "events", []) or [])
                    },
                    # Recorded hit prices: a stuck final target settles
                    # from its stored evidence even when the formed
                    # level is missing/invalid.
                    "recorded_target_prices": {
                        int(e.event_type[2:-4]): _to_decimal(
                            (e.event_data or {}).get("price"))
                        for e in (getattr(rec, "events", []) or [])
                        if e.event_type.startswith("TP")
                        and e.event_type.endswith("_HIT")
                        and e.event_type[2:-4].isascii() and e.event_type[2:-4].isdigit()
                        and isinstance(e.event_data, dict)
                    },
                    "profit_stop_mode": getattr(rec, "profit_stop_mode", "NONE"),
                    "profit_stop_price": _to_decimal(
                        getattr(rec, "profit_stop_price", None)
                    ) if getattr(rec, "profit_stop_price", None) is not None else None,
                    "profit_stop_trailing_value": _to_decimal(
                        getattr(rec, "profit_stop_trailing_value", None)
                    ) if getattr(rec, "profit_stop_trailing_value", None) is not None else None,
                    "profit_stop_trailing_unit": getattr(rec, "profit_stop_trailing_unit", None),
                    "profit_stop_active": getattr(rec, "profit_stop_active", False),
                    "entry_activation_price": _to_decimal(getattr(rec, "entry_activation_price", None)) if getattr(rec, "entry_activation_price", None) is not None else None,
                    "original_published_at": None,
                    "created_at": getattr(rec, "created_at", None),
                    "trailing_version": max((e.id for e in (getattr(rec, "events", ()) or ()) if e.id is not None), default=None),
                    **({'scalar_target_terms': scalar_target_terms(rec.targets, rec.events or ())}
                       if rec.native_order_kind is None else {}),
                }

            elif isinstance(item_orm, UserTrade):
                trade = item_orm
                if getattr(trade, 'entry_plan_terms', None) is not None:
                    return None  # The linked source plan has one evaluator; no scalar WATCH effects.
                if is_unconfirmed_watch(trade):   # owner item 1: an unconfirmed-market WATCH item is not tracked (no index entry, no subscription)
                    return None
                entry_dec = _to_decimal(trade.entry)
                sl_dec    = _to_decimal(trade.stop_loss)
                targets_list = [
                    {
                        "price": _to_decimal(t.get("price")) if isinstance(t, dict) else Decimal(0),
                        "close_percent": t.get("close_percent", 0.0) if isinstance(t, dict) else 0.0,
                    }
                    for t in (trade.targets or [])
                ]
                user = getattr(trade, "user", None)
                if not user:
                    log.warning("Skipping UserTrade %s: user missing.", trade.id)
                    return None
                return {
                    "id": trade.id,
                    "item_type": "user_trade",
                    "tracking_kind": getattr(trade, "tracking_kind", None),
                    "user_id": str(user.telegram_user_id),
                    "user_db_id": trade.user_id,
                    "asset": trade.asset,
                    "side": trade.side,
                    "entry": entry_dec,
                    "stop_loss": sl_dec,
                    "targets": targets_list,
                    "status": trade.status,
                    "order_type": OrderTypeEnum.LIMIT,
                    "market": user_trade_market(trade),
                    # The tick stream is Futures-only. A close-based paper stop fill is allowed only when the
                    # trade's venue is Futures: source rec market Futures, or an untracked manual/forward trade
                    # (legacy Futures assumption, unverified). Spot, unknown or source-gone keep the stop fill.
                    "close_fill_ok": user_trade_close_fill_ok(trade),
                    "open_size_percent": (Decimal(str(trade.open_size_percent))
                                          if getattr(trade, "open_size_percent", None) is not None
                                          else None),
                    "processed_events": {
                        e.event_type for e in (getattr(trade, "events", []) or [])
                    },
                    "recorded_target_prices": {
                        int(e.event_type[2:-4]): _to_decimal(
                            (e.event_data or {}).get("price"))
                        for e in (getattr(trade, "events", []) or [])
                        if e.event_type.startswith("TP")
                        and e.event_type.endswith("_HIT")
                        and e.event_type[2:-4].isascii() and e.event_type[2:-4].isdigit()
                        and isinstance(e.event_data, dict)
                    },
                    # Tracked trades inherit the source recommendation's protection
                    # policy. Direct inputs keep the safe NONE default until an
                    # explicit strategy configuration is introduced.
                    "profit_stop_mode": getattr(getattr(trade, "source_recommendation", None), "profit_stop_mode", "NONE"),
                    "profit_stop_price": _to_decimal(getattr(getattr(trade, "source_recommendation", None), "profit_stop_price", None)) if getattr(getattr(trade, "source_recommendation", None), "profit_stop_price", None) is not None else None,
                    "profit_stop_trailing_value": _to_decimal(getattr(getattr(trade, "source_recommendation", None), "profit_stop_trailing_value", None)) if getattr(getattr(trade, "source_recommendation", None), "profit_stop_trailing_value", None) is not None else None,
                    "profit_stop_trailing_unit": getattr(getattr(trade, "source_recommendation", None), "profit_stop_trailing_unit", None),
                    "profit_stop_active": bool(getattr(getattr(trade, "source_recommendation", None), "profit_stop_active", False)),
                    "break_even_after_profit_pct": getattr(getattr(trade, "source_recommendation", None), "break_even_after_profit_pct", None),
                    "break_even_buffer": getattr(getattr(trade, "source_recommendation", None), "break_even_buffer", "0"),
                    "original_published_at": trade.original_published_at,
                    "created_at": getattr(trade, "created_at", None),
                }
        except Exception as _e:
            log.error("Failed to build trigger data from ORM. (%s)", type(_e).__name__)
        return None

    def reseed_engine_state_for_recommendation(self, rec) -> None:
        """Re-seed engine state on the PENDING -> ACTIVATED transition.

        The state may have been seeded while the recommendation was PENDING, before the
        activation price was known. H2: the basis for highest/lowest after activation is the
        recorded activation price, not the raw entry.

        Activation now runs in a worker thread, while strategy evaluation
        and index rebuilds mutate engine state on the alert loop. The
        trigger data is built here (it reads the caller's ORM session,
        which belongs to this thread); only the engine-state write hops
        to the owning loop and is awaited, so the re-seed is ordered
        against evaluation/rebuild and cannot be lost between a rebuild's
        clear and re-seed. The hop waits only for in-memory work on the
        loop, never for DB. With no running background loop (startup,
        tests) or already on it, the write is inline under the engine's
        own thread lock."""
        try:
            data = self.build_trigger_data_from_orm(rec)
            if not data:
                return
            bg_loop = getattr(self, "_bg_loop", None)
            if bg_loop is not None and bg_loop.is_running():
                try:
                    current = asyncio.get_running_loop()
                except RuntimeError:
                    current = None
                if current is not bg_loop:
                    _abandoned = threading.Event()

                    async def _reseed_on_loop():
                        if _abandoned.is_set():
                            return
                        self.strategy_engine.initialize_state_for_recommendation(data)
                    _future = asyncio.run_coroutine_threadsafe(_reseed_on_loop(), bg_loop)
                    try:
                        _future.result(timeout=OWNER_LOOP_HOP_TIMEOUT_S)
                    except TimeoutError:
                        # The owning loop stopped (or stalled) after the
                        # is_running() check. Never park this thread: it
                        # may hold an open session and row lock. Cancel
                        # so the re-seed cannot land late, fail loudly,
                        # and let a rebuild re-derive state from the DB.
                        _abandoned.set()
                        _future.cancel()
                        log.error(
                            "reseed_engine_state_for_recommendation timed out after %ss "
                            "waiting for the background loop (rec %s); scheduling index rebuild",
                            OWNER_LOOP_HOP_TIMEOUT_S, getattr(rec, "id", None))
                        self.schedule_rebuild_index()
                    return
            self.strategy_engine.initialize_state_for_recommendation(data)
        except Exception as _e:
            log.error("reseed_engine_state_for_recommendation failed for rec %s (%s)", getattr(rec, "id", None), type(_e).__name__)

    def _schedule_rebuild_after_commit(self, session) -> None:
        """Schedule the fallback rebuild only once the caller's row is visible.

        Creation callers may still hold an uncommitted session (the UoW
        commits after the handler returns); a rebuild scheduled at once
        can run before that commit, miss the new row, and leave it
        untracked until the periodic sync. With a session in a
        transaction, bind the rebuild to the outer commit (inert on
        rollback, when there is no row to track). Without one, the row
        is already committed and the rebuild is scheduled immediately.
        """
        if session is None:
            self.schedule_rebuild_index()
            return
        try:
            in_transaction = session.in_transaction()
        except Exception:
            in_transaction = False
        if not in_transaction:
            self.schedule_rebuild_index()
            return
        from sqlalchemy import event

        state = {"done": False}
        enclosing = set()
        transaction = session.get_nested_transaction()
        while transaction is not None:
            enclosing.add(transaction)
            transaction = transaction.parent

        def _on_commit(committed_session) -> None:
            # after_commit also fires on RELEASE SAVEPOINT; only the
            # outer commit makes the row visible to the rebuild.
            if state["done"] or committed_session.in_nested_transaction():
                return
            state["done"] = True
            self.schedule_rebuild_index()

        def _on_rollback(_sess, previous_transaction) -> None:
            if previous_transaction.parent is None or previous_transaction in enclosing:
                state["done"] = True

        event.listen(session, "after_commit", _on_commit)
        event.listen(session, "after_soft_rollback", _on_rollback)

    async def add_trigger_data(self, item_data: Dict[str, Any], *, required: bool = False,
                               session=None) -> None:
        # Same ownership rule as remove_single_trigger: the index and
        # engine state are mutated on the background loop, and
        # _triggers_lock belongs to it. Creation callers run on the main
        # loop; hop and still await completion (required errors keep
        # propagating to the caller).
        bg_loop = getattr(self, "_bg_loop", None)
        if bg_loop is not None and bg_loop.is_running() and item_data:
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is not bg_loop:
                _abandoned = threading.Event()
                _future = asyncio.run_coroutine_threadsafe(
                    AlertService._add_trigger_data_on_loop(
                        self, item_data, required=required, _abandoned=_abandoned), bg_loop)
                try:
                    await asyncio.wait_for(
                        asyncio.wrap_future(_future), timeout=OWNER_LOOP_HOP_TIMEOUT_S)
                except asyncio.CancelledError:
                    # Caller cancelled: same abandonment as a timeout, so
                    # the queued coroutine cannot land late on recovery.
                    _abandoned.set()
                    _future.cancel()
                    raise
                except (asyncio.TimeoutError, TimeoutError):
                    _abandoned.set()
                    _future.cancel()
                    # Rebuild is the fallback for every timed-out add,
                    # required included: the caller still sees the
                    # explicit TimeoutError, but the committed row must
                    # not stay untracked until some later rebuild.
                    log.error(
                        "add_trigger_data timed out after %ss waiting for the background "
                        "loop (item %s); scheduling index rebuild",
                        OWNER_LOOP_HOP_TIMEOUT_S, item_data.get("id"))
                    self._schedule_rebuild_after_commit(session)
                    if required:
                        raise TimeoutError(
                            "add_trigger_data timed out waiting for the background loop"
                        ) from None
                return
        await AlertService._add_trigger_data_on_loop(self, item_data, required=required)

    async def _add_trigger_data_on_loop(self, item_data: Dict[str, Any], *, required: bool = False,
                                        _abandoned: Optional[threading.Event] = None) -> None:
        if not item_data:
            if required:
                raise ValueError("Missing native trigger data")
            return
        item_id   = item_data.get("id")
        item_type = item_data.get("item_type")
        asset     = item_data.get("asset")
        if not asset:
            if required:
                raise ValueError("Missing native trigger asset")
            log.error("add_trigger_data: missing asset for item %s", item_id)
            return
        key = f"{asset.upper()}:{index_market(item_data.get('market', 'Futures'))}"

        try:
            if self._triggers_lock is not None:
                async with self._triggers_lock:
                    if _abandoned is not None and _abandoned.is_set():
                        return  # caller timed out; rebuild re-derives the index
                    self._add_trigger_unsafe(key, item_data, item_id, item_type)
            else:
                with self._sync_lock:
                    if _abandoned is not None and _abandoned.is_set():
                        return
                    self._add_trigger_unsafe(key, item_data, item_id, item_type)
        except Exception as _e:
            if required:
                raise
            log.error("add_trigger_data failed for %s (%s)", item_id, type(_e).__name__)

    def _add_trigger_unsafe(self, key, item_data, item_id, item_type):
        # The caller serializes index mutations. Do not hold the diagnostic lock
        # while invoking engine hooks, which may themselves take a snapshot.
        with self._diag_lock:
            if any(t["id"] == item_id and t["item_type"] == item_type
                   for t in self.active_triggers.get(key, ())):
                return  # Keep the existing trigger and its running engine state.
        if item_type == "recommendation":
            self.strategy_engine.initialize_state_for_recommendation(item_data)
        # Publish neither the trigger nor its load stamp until initialization
        # returns. A failed attempt leaves no duplicate for a retry to skip.
        with self._diag_lock:
            self.active_triggers.setdefault(key, []).append(item_data)
            self._trigger_loaded[(item_type, item_id)] = (self._index_generation, "add", time.monotonic())
        self._crossed_sync_trigger(key, item_data)

    async def remove_single_trigger(self, item_type: str, item_id: int) -> None:
        # Lifecycle writers now run in worker threads (and always could run
        # on the main loop): _triggers_lock belongs to the background loop,
        # and an asyncio.Lock waiter created on a foreign loop is not woken
        # thread-safely when the background loop releases it. Hop to the
        # owning loop and still await the removal, preserving semantics.
        bg_loop = getattr(self, "_bg_loop", None)
        if bg_loop is not None and bg_loop.is_running():
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is not bg_loop:
                _abandoned = threading.Event()
                _future = asyncio.run_coroutine_threadsafe(
                    self._remove_single_trigger_on_loop(
                        item_type, item_id, _abandoned=_abandoned), bg_loop)
                try:
                    await asyncio.wait_for(
                        asyncio.wrap_future(_future), timeout=OWNER_LOOP_HOP_TIMEOUT_S)
                except asyncio.CancelledError:
                    _abandoned.set()
                    _future.cancel()
                    raise
                except (asyncio.TimeoutError, TimeoutError):
                    # Caller may hold an open session/row lock; never park
                    # it on a stopped loop. Cancel the late removal and
                    # let a rebuild drop the trigger from DB state.
                    _abandoned.set()
                    _future.cancel()
                    log.error(
                        "remove_single_trigger timed out after %ss waiting for the "
                        "background loop (%s:%s); scheduling index rebuild",
                        OWNER_LOOP_HOP_TIMEOUT_S, item_type, item_id)
                    self.schedule_rebuild_index()
                except Exception as _e:
                    log.error("remove_single_trigger failed for %s:%s (%s)",
                              item_type, item_id, type(_e).__name__)
                return
        await self._remove_single_trigger_on_loop(item_type, item_id)

    async def _remove_single_trigger_on_loop(self, item_type: str, item_id: int,
                                             _abandoned: Optional[threading.Event] = None) -> None:
        try:
            if self._triggers_lock is not None:
                async with self._triggers_lock:
                    if _abandoned is not None and _abandoned.is_set():
                        return  # caller timed out; rebuild re-derives the index
                    self._remove_trigger_unsafe(item_type, item_id)
            else:
                with self._sync_lock:
                    if _abandoned is not None and _abandoned.is_set():
                        return
                    self._remove_trigger_unsafe(item_type, item_id)
            if _abandoned is not None and _abandoned.is_set():
                return
            if item_type == "recommendation":
                self.strategy_engine.clear_state(item_id)
        except Exception as _e:
            log.error("remove_single_trigger failed for %s:%s (%s)", item_type, item_id, type(_e).__name__)

    def _remove_trigger_unsafe(self, item_type, item_id):
        with self._diag_lock:
            for key in list(self.active_triggers.keys()):
                lst = self.active_triggers.get(key, [])
                obj = next(
                    (t for t in lst if t["id"] == item_id and t["item_type"] == item_type),
                    None,
                )
                if obj:
                    lst.remove(obj)
                    if not lst:
                        del self.active_triggers[key]
                    break
        self._crossed_sync_remove(item_type, item_id)

    def _schedule_on_background_loop(self, coroutine_factory, operation: str) -> bool:
        """Submit work to AlertService's loop without crossing event-loop ownership."""
        loop = self._bg_loop
        if loop is None or not loop.is_running():
            log.warning("Cannot schedule %s: AlertService background loop is not running.", operation)
            return False
        future = asyncio.run_coroutine_threadsafe(coroutine_factory(), loop)
        registry = self.__dict__.setdefault("_background_futures", set())
        registry.add(future)
        future.add_done_callback(registry.discard)

        def _report_failure(done_future):
            try:
                done_future.result()
            except Exception as _e:
                log.error("Scheduled AlertService operation failed: %s (%s)", operation, type(_e).__name__)

        future.add_done_callback(_report_failure)
        return True

    def schedule_rebuild_index(self) -> bool:
        """Thread-safe entry point for callers running outside AlertService's loop.

        Never raises. Returns False when nothing was scheduled; the miss is remembered so the background runner
        rebuilds as soon as its loop runs (startup window), and is logged at error level (type-only)."""
        with self._diag_lock:
            self._rebuild_pending += 1
        try:
            ok = self._schedule_on_background_loop(
                lambda: self._rebuild_scheduled(), "rebuild_triggers_index"
            )
        except Exception as _e:
            log.error("schedule_rebuild_index failed (%s)", type(_e).__name__)
            ok = False
        if not ok:
            with self._diag_lock:
                self._rebuild_pending -= 1
                self._rebuild_missed = True
            log.error("AlertService: index rebuild NOT scheduled; stop edits rely on in-place patch and the next rebuild.")
        return ok

    def schedule_administrative_index_refresh(self) -> bool:
        return self._schedule_on_background_loop(self._refresh_administrative_notices, 'refresh_administrative_notices')

    async def _refresh_administrative_notices(self) -> None:
        # Catch the acknowledgement after the transaction's first refresh without
        # clearing any already-running recommendation's strategy state.
        for delay in (0, 2, 4, 8, 16, 30):
            if delay:
                await asyncio.sleep(delay)
            if await self.build_triggers_index_preserving_state():
                if not getattr(self.active_triggers, 'pending_administrative_notice_ids', ()):
                    return

    async def _rebuild_with_retry(self) -> bool:
        """Rebuild the index; a failed DB read is retried (bounded) instead of leaving the old stops until the safety sync."""
        for delay in _REBUILD_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                if await self.build_triggers_index():
                    return True
            except Exception as _e:
                log.error("Index rebuild attempt raised (%s)", type(_e).__name__)
        log.error("AlertService: index rebuild failed after retries; old index kept until the next sync.")
        return False

    async def _rebuild_scheduled(self) -> bool:
        try:
            return await self._rebuild_with_retry()
        finally:
            with self._diag_lock:
                self._rebuild_pending -= 1

    async def _rebuild_if_missed(self) -> None:
        if self._rebuild_missed:
            with self._diag_lock:
                self._rebuild_missed = False
                self._rebuild_pending += 1
            try:
                await self._rebuild_with_retry()
            finally:
                with self._diag_lock:
                    self._rebuild_pending -= 1

    def apply_committed_stop(self, item_type: str, item_id: Any, new_stop: Any,
                             mode: Any = None) -> bool:
        """Synchronous, thread-safe, loop-independent patch of the cached stop for a stop edit that is ALREADY COMMITTED.

        The scheduled rebuild still runs afterwards and realigns everything else; this only closes the window in which
        a committed protective stop is missing from the in-memory index. Never raises. True if a cached trigger was patched."""
        try:
            if new_stop is None:
                return False
            stop = new_stop if isinstance(new_stop, Decimal) else Decimal(str(new_stop))
            if not stop.is_finite() or stop <= 0:
                return False
            patched = False
            with self._diag_lock:
                if self._inflight_reads:
                    self._patch_seq += 1
                    self._recent_patches[(item_type, item_id)] = (self._patch_seq, stop)
                # The loop thread may add/remove triggers (dict and list mutation) while this runs on another
                # thread: iterate snapshots, never the live containers.
                for k, lst in list(self.active_triggers.items()):
                    for t in list(lst):
                        if t.get("id") == item_id and t.get("item_type") == item_type:
                            if t.get("stop_loss") == stop:
                                # Re-asserting the same stop (e.g. on
                                # activation during replay) is not an
                                # edit; recording it would falsely hold
                                # the window it happens inside.
                                patched = True
                                continue
                            _prior_stop = t.get("stop_loss")
                            # Stamp the ACTUAL edit time (reviewer HOLD
                            # 2026-12-30, blocker 2): stamping the last
                            # pre-gap venue tick hid edits made during
                            # an outage from the window check. Durable
                            # history comes from the SL_UPDATED event
                            # committed with the edit itself.
                            stamp = int(time.time() * 1000)
                            t["stop_loss"] = stop
                            if mode not in ("TRAILING", "BREAK_EVEN"):
                                # Engine moves are judged by the
                                # strategy engine/checkpoint, never by
                                # manual stop-edit history: recording
                                # them would substitute the pre-ratchet
                                # stop back into replay segments.
                                pts = self._stop_edits.setdefault(
                                    (item_type, item_id), [])
                                if not pts:
                                    pts.append((0, _prior_stop))
                                pts.append((max(stamp, pts[-1][0]), stop))
                            # _trigger_loaded keeps its ORIGINAL stamp: an edit must
                            # not empty replay horizons computed for an open gap.
                            patched = True
            if patched:
                # The ratcheted/edited stop is the level the live
                # index must touch on; re-index this trigger now, in
                # the same commit patch, never at the next rebuild.
                for k, lst in list(self.active_triggers.items()):
                    for t in list(lst):
                        if t.get("id") == item_id and t.get("item_type") == item_type:
                            self._crossed_sync_trigger(k, t, stop_kind_hint=mode)
            return patched
        except Exception as _e:
            log.error("apply_committed_stop failed (%s)", type(_e).__name__)
            return False

    def schedule_add_trigger_data(self, item_data: Dict[str, Any]) -> bool:
        """Thread-safe entry point for adding a trigger from another event loop."""
        return self._schedule_on_background_loop(
            lambda: self.add_trigger_data(item_data), "add_trigger_data"
        )

    def _cached_stop(self, item_type: str, item_id: Any) -> Optional[Decimal]:
        with self._diag_lock:
            for lst in list(self.active_triggers.values()):
                for t in list(lst):
                    if t.get("id") == item_id and t.get("item_type") == item_type:
                        try:
                            return t["stop_loss"] if isinstance(t["stop_loss"], Decimal) else Decimal(str(t["stop_loss"]))
                        except Exception:
                            return None
        return None

    def reconcile_stop_from_db(self, item_type: str, item_id: Any, max_rounds: int = 3) -> str:
        """Patch-then-verify. After a patch, read the committed stop and, if the cache differs, patch the DB value
        and verify again. Whichever patcher applies last verifies AFTER its own apply, so a late, out-of-order patch
        of an older commit is corrected by its own verification, and a commit after the verification read brings its
        own patch and verification. Returns 'ok', 'not_in_index', 'read_failed' or 'unsettled'. Never raises.
        On 'read_failed' nothing is claimed: the scheduled rebuild (bounded retry) is the only remaining correction."""
        try:
            from capitalguard.infrastructure.db.models import Recommendation as _Rec, UserTrade as _UT
            model = _Rec if item_type == "recommendation" else _UT if item_type == "user_trade" else None
            if model is None:
                return "not_in_index"
            for _ in range(max_rounds):
                try:
                    # Never session_scope() here: it would remove the CALLER's task-scoped session (post-commit path).
                    with independent_read_session() as session:
                        row = session.query(model.stop_loss).filter(model.id == item_id).first()
                    db_stop = None if row is None else row[0]
                except Exception as _e:
                    log.error("Stop reconcile read failed (%s)", type(_e).__name__)
                    return "read_failed"
                if db_stop is None:
                    return "not_in_index"
                cached = self._cached_stop(item_type, item_id)
                if cached is None:
                    return "not_in_index"
                if cached == (db_stop if isinstance(db_stop, Decimal) else Decimal(str(db_stop))):
                    return "ok"
                self.apply_committed_stop(item_type, item_id, db_stop)
            return "unsettled"
        except Exception as _e:
            log.error("Stop reconcile failed (%s)", type(_e).__name__)
            return "read_failed"

    async def build_triggers_index(self) -> bool:
        log.info("AlertService: Building triggers index from DB...")
        return await self._rebuild_index_from_committed_rows()

    async def build_triggers_index_preserving_state(self) -> bool:
        """Same read and swap, preserving the strategy engine's per-item state."""
        return await self._rebuild_index_from_committed_rows(preserve_engine_state=True)

    async def _rebuild_index_from_committed_rows(self, preserve_engine_state=False) -> bool:
        with self._diag_lock:
            seq0 = self._patch_seq
            self._inflight_reads.append(seq0)
            self._index_read_ticket += 1
            read_ticket = self._index_read_ticket
        try:
            return await self._build_triggers_index_inner(seq0, preserve_engine_state, read_ticket=read_ticket)
        finally:
            with self._diag_lock:
                self._inflight_reads.remove(seq0)
                floor = min(self._inflight_reads) if self._inflight_reads else None
                self._recent_patches = {
                    k: v for k, v in self._recent_patches.items() if floor is not None and v[0] > floor
                }

    async def _build_triggers_index_inner(self, seq0, preserve_engine_state=False, *, read_ticket=None):
        # The effect-causing symbol still waits for a fresh index before
        # judging its next tick. Synchronous SQL and dictionary building
        # must not park the reader and every other symbol's workers.
        new_index = await asyncio.to_thread(self._read_trigger_index)
        if new_index is None:
            # Failure of an older overlapping read cannot invalidate a newer
            # successfully applied snapshot. Do not erase last-known rows.
            with self._diag_lock:
                failed = read_ticket if read_ticket is not None else self._index_applied_read_ticket + 1
                self._index_failed_read_ticket = max(self._index_failed_read_ticket, failed)
            return False
        kwargs = {} if read_ticket is None else {'read_ticket': read_ticket}
        if self._triggers_lock is not None:
            async with self._triggers_lock:
                applied = self._apply_new_index(new_index, seq0, preserve_engine_state, **kwargs)
        else:
            with self._sync_lock:
                applied = self._apply_new_index(new_index, seq0, preserve_engine_state, **kwargs)
        if applied is not False:
            log.info("AlertService: index built: %d symbols, %d triggers.",
                     len(new_index), sum(len(v) for v in new_index.values()))
        return True  # a newer successfully applied read also satisfies this refresh

    def _read_trigger_index(self):
        try:
            # This UoW is opened, queried and closed in the executor thread.
            with session_scope() as session:
                items = self.repo.list_all_active_triggers_data(session)
                # Read notices AFTER active rows: a concurrent commit cannot create a gap
                # where its closed rows are missing and its pending notifications unseen.
                if spot_feed_enabled():
                    from capitalguard.application.services.spot_administrative_closure import pending_notice_ids
                    pending = pending_notice_ids(session)
                else:
                    pending = frozenset()
        except Exception as exc:
            log.log(logging.DEBUG if _TRAILING_DB_RECHECK.get() else logging.ERROR,
                    "Failed reading triggers from DB. (%s)", type(exc).__name__)
            return None
        new_index = _IndexSnapshot()
        new_index.pending_administrative_notice_ids = pending
        for d in items:
            if not d:
                continue
            try:
                asset = d.get("asset")
                if not asset:
                    continue
                key = f"{asset.upper()}:{index_market(d.get('market', 'Futures'))}"
                new_index.setdefault(key, []).append(d)
            except Exception as exc:
                log.error("Failed to process trigger item: %s (%s)", d.get("id"), type(exc).__name__)
        return new_index

    def _apply_new_index(self, new_index: Dict, read_started_seq: Optional[int] = None,
                         preserve_engine_state: bool = False, *, read_ticket: Optional[int] = None):
        now = time.monotonic()
        with self._diag_lock:
            if read_ticket is not None:
                if read_ticket < self._index_applied_read_ticket:
                    return False  # do not let a parked read overwrite a newer snapshot
                self._index_applied_read_ticket = read_ticket
            # A stop edit that committed (and was patched) after this rebuild started reading may be missing from
            # the rows it read. Re-apply the latest such patch per item; the swap and the re-apply are atomic with
            # respect to apply_committed_stop (same lock), so no edit falls between the old and the new dict.
            if read_started_seq is not None:
                for (it, iid), (seq, stop) in self._recent_patches.items():
                    if seq > read_started_seq:
                        for lst in new_index.values():
                            for t in lst:
                                if t.get("id") == iid and t.get("item_type") == it:
                                    t["stop_loss"] = stop
            self.active_triggers = new_index
            # Stop-edit history lives on the service (the worker reads it, not
            # the dicts): only PRUNE entries for triggers that left the index.
            # Re-applying the newest point here would override a fresher DB read;
            # edits a rebuild missed are already covered by _recent_patches above.
            live_ids = {(t.get("item_type"), t.get("id")) for v in new_index.values() for t in v}
            for gone in [k for k in self._stop_edits if k not in live_ids]:
                self._stop_edits.pop(gone, None)
            # First-evaluation marks and entry references are per-item
            # process memory with the same lifetime as the index entry:
            # prune items that left, or both grow for the process life.
            # A closed item never re-enters under the same id, so no
            # late-activation or approach-reference meaning is lost.
            with self._eval_lock():
                self.__dict__.setdefault("_first_eval_done", set()).intersection_update(live_ids)
                refs = self.__dict__.setdefault("_entry_references", {})
                for gone in [k for k in refs if k not in live_ids]:
                    refs.pop(gone, None)
            # The streamer's safety sweep reads the dict it was handed at start; keep it pointing at the live index.
            _set_ref = getattr(self.streamer, "set_active_triggers_ref", None) if getattr(self, "streamer", None) else None
            if callable(_set_ref):
                try:
                    _set_ref(new_index)
                except Exception as _e:
                    log.error("Streamer index ref refresh failed (%s)", type(_e).__name__)
            self._index_generation += 1
            self._index_built_at = now
            self._index_counts = {
                "symbols": len(new_index),
                "recommendation": sum(1 for v in new_index.values() for t in v if t.get("item_type") == "recommendation"),
                "user_trade": sum(1 for v in new_index.values() for t in v if t.get("item_type") == "user_trade"),
            }
            gen = self._index_generation
            # Preserve the ORIGINAL load stamp for triggers that were already
            # indexed: a rebuild must not restamp them, or a replay horizon
            # computed for a gap that started before the rebuild silently
            # empties and real gap touches are lost. Only genuinely new
            # triggers get the rebuild's stamp.
            prev_loaded = self._trigger_loaded
            self._trigger_loaded = {
                (t.get("item_type"), t.get("id")): prev_loaded.get(
                    (t.get("item_type"), t.get("id")), (gen, "rebuild", now)
                )
                for v in new_index.values() for t in v
            }
            # Same swap, same lock: the crossed-level index mirrors
            # exactly this snapshot (recent stop patches already
            # re-applied above), so no tick can select from a stale
            # level set after a rebuild.
            self._crossed_sync_all(new_index)
        if preserve_engine_state:
            # Inline per-tick refresh: keep the running engine state (highest/lowest, profit zone, trailing stop) of items
            # that are still indexed; initialise only new items; drop only items that left the index.
            # One engine-lock hold across prune + seed, and no direct
            # _state reads: a worker-thread re-seed cannot land between
            # the membership check and the seed and be lost/overwritten.
            live = {t.get("id") for v in new_index.values() for t in v
                    if t.get("item_type") in {"recommendation", "user_trade"}}
            with self.strategy_engine.locked_state():
                seeded = self.strategy_engine.state_ids()
                for gone in [i for i in seeded if i not in live]:
                    self.strategy_engine.clear_state(gone)
                for triggers in new_index.values():
                    for t in triggers:
                        if t.get("item_type") in {"recommendation", "user_trade"} and t.get("id") not in seeded:
                            self.strategy_engine.initialize_state_for_recommendation(t)
                            seeded.add(t.get("id"))
            return
        # A full refresh may use a snapshot read before a concurrent stop edit,
        # or see this worker's own commit before its fence has advanced. Neither
        # snapshot retires the fence. Keep the memory private to recovery; the
        # worker checks the committed version before the next live evaluation,
        # and the existing writers lock/check it again before effects.
        # One engine-lock hold across snapshot + clear + re-seed +
        # restore: a worker-thread re-seed lands wholly before or wholly
        # after the rebuild, never between clear and re-seed.
        with self.strategy_engine.locked_state():
            restored = {rec_id: self.strategy_engine.snapshot_item(rec_id) for rec_id in self._trailing_restore_active}
            self.strategy_engine.clear_all_states()
            recovered = set()
            for triggers in new_index.values():
                for t in triggers:
                    if t.get("item_type") in {"recommendation", "user_trade"}:
                        if restored.get(t.get('id')) is not None and self._is_scalar_trailing(t):
                            recovered.add(t['id'])
                        else:
                            self.strategy_engine.initialize_state_for_recommendation(t)
            # Recommendation and user-trade ids are separate DB namespaces. A later
            # seed from a user trade must not replace the recovered recommendation.
            for rec_id in recovered:
                self.strategy_engine.restore_item(rec_id, restored[rec_id])

    async def _run_index_sync(self, interval_seconds: int = 600) -> None:
        """شبكة أمان — كل 10 دقائق فقط."""
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.build_triggers_index()
            except Exception as _e:
                log.error("Index sync iteration failed. (%s)", type(_e).__name__)


    # ─────────────────────────────────────────────────────────────────────────
    # Core evaluation helpers (بدون تغيير)
    # ─────────────────────────────────────────────────────────────────────────

    def _is_price_condition_met(
        self,
        side: str,
        low_price: Decimal,
        high_price: Decimal,
        target_price: Decimal,
        condition_type: str,
    ) -> bool:
        return price_condition_met(side, low_price, high_price, target_price, condition_type)

    @staticmethod
    def _is_stop_order(order_type: Any) -> bool:
        return str(getattr(order_type, "value", order_type) or "").upper() == "STOP_MARKET"

    @staticmethod
    def _stop_activation(side: Optional[str], entry: Any, low_price: Decimal, high_price: Decimal) -> Optional[Decimal]:
        """STOP_MARKET entry (owner-approved H2): LONG activates when price >= entry, SHORT when price <= entry.
        Returns the first observed price meeting the condition, or None when the tick range does not reach entry:
        entry itself when the tick range crosses/touches it, else the nearest observed bound (a gap)."""
        s = (side or "").upper()
        entry_d = Decimal(str(entry))
        if s == "LONG" and high_price >= entry_d:
            return entry_d if low_price <= entry_d else low_price
        if s == "SHORT" and low_price <= entry_d:
            return entry_d if high_price >= entry_d else high_price
        return None

    def _first_evaluation(self, item_type: str, item_id: Any) -> bool:
        """True the first time this process evaluates a trigger (after a restart a late activation is flagged).

        Worker threads for different symbols evaluate concurrently now:
        check-and-add is atomic under the eval-state lock, so exactly one
        caller ever sees True for an item."""
        key = (item_type, item_id)
        with self._eval_lock():
            done = self.__dict__.setdefault("_first_eval_done", set())
            if key in done:
                return False
            done.add(key)
            return True

    def _observed_reference(self, item_type, item_id, price):
        """First live price observed for a pending item becomes its approach
        reference: a wrong-side LIMIT then activates only when price travels
        back to the entry, never on a tick merely beyond it. Later ticks keep
        the original reference (the side price approached from)."""
        # First-write-wins must be atomic across worker threads: every
        # concurrent caller returns the one stored reference.
        key = (item_type, item_id)
        with self._eval_lock():
            refs = self.__dict__.setdefault("_entry_references", {})
            if key not in refs and price is not None:
                try:
                    refs[key] = Decimal(str(price))
                except (InvalidOperation, ValueError) as _exc:
                    _log_swallowed(log, "alert_service:observed_reference", _exc, level=logging.DEBUG)
            return refs.get(key)

    @staticmethod
    def _paper_stop_fill(side: Optional[str], stop: Any, observed: Optional[Decimal]) -> Any:
        """Prospective paper stop fill: never better than the stop.
        LONG sells: min(stop, observed). SHORT buys: max(stop, observed).
        No observed price (None/non-finite) -> the stop level, as before.
        Only called after the SL condition is met; TP and entry are unchanged."""
        try:
            stop_d = Decimal(str(stop))
            if observed is None:
                return stop
            obs = Decimal(str(observed))
            if not obs.is_finite() or obs <= 0:
                return stop
        except (InvalidOperation, ValueError, TypeError):
            return stop
        s = (side or "").upper()
        if s == "LONG":
            return min(stop_d, obs)
        if s == "SHORT":
            return max(stop_d, obs)
        return stop

    def recommendation_window_effects(self, trigger, high, low, close=None, *, first_eval=False, historical=False):
        """Yield legacy recommendation decisions without writing or sending.

        Live ordering stays unchanged. Historical use refuses a window in which
        order matters and the candle alone does not establish it. The caller must
        validate the entire window and discard all staged effects on ambiguity.
        """
        status, side = trigger.get("status"), trigger.get("side")
        done = trigger.get("processed_events", set())
        if trigger.get("native_order_kind") is not None:
            return
        entry, stop = trigger.get("entry"), trigger.get("stop_loss")

        def touches(level, kind):
            return self._is_price_condition_met(side, low, high, level, kind)

        def targets():
            for index, target in enumerate(trigger.get("targets") or (), 1):
                if f"TP{index}_HIT" not in done:
                    price = Decimal(str(target.get("price")))
                    if touches(price, "TP"):
                        yield "TARGET", price, index, False

        if status == RecommendationStatusEnum.PENDING:
            stop_order = self._is_stop_order(trigger.get("order_type"))
            activation = None
            entry_hit = False
            _reference = trigger.get("reference_price")
            if "ACTIVATED" not in done and stop_order:
                activation = self._stop_activation(side, entry, low, high)
                entry_hit = activation is not None
            elif "ACTIVATED" not in done and (historical or _reference is not None):
                entry_hit = price_condition_met(side, low, high, entry, "ENTRY",
                                                reference_price=_reference,
                                                order_type=trigger.get("order_type") or "LIMIT")
            elif "ACTIVATED" not in done and first_eval and not historical:
                # First live observation with no stored reference: a tick range
                # wholly beyond the entry on the limit side proves no touch
                # (wrong-side LIMIT created before the creation guard, or a
                # gap while the worker was down). Hold until price actually
                # reaches the entry; containment still activates.
                _e = Decimal(str(entry))
                entry_hit = low <= _e <= high
            # A stop touched before any activation ends the plan, even when
            # the same range also reaches a LIMIT entry: activating would
            # lose the stop touch for good (the next print may already be
            # back beyond it) and a later target would be counted on a plan
            # whose stop was already crossed. STOP_MARKET is the owner-
            # approved exception (H2): activation and an SL jump in one
            # tick activate first, then close at the stop below.
            invalidates = ("INVALIDATED" not in done and "ACTIVATED" not in done
                           and touches(stop, "SL")
                           and (not entry_hit or not stop_order or historical))
            if historical and entry_hit and (invalidates or next(targets(), None) is not None):
                yield "AMBIGUOUS", None, None, False
                return
            if invalidates:
                yield "INVALIDATE", None, None, False
                return
            if (not stop_order and not historical and "ACTIVATED" not in done
                    and _reference is None and not first_eval):
                # Legacy stateless callers only; every live evaluation now
                # carries an observed reference, so this never re-decides a
                # wrong-side LIMIT with the naive predicate.
                entry_hit = touches(entry, "ENTRY")
            if not entry_hit:
                return
            late = stop_order and (first_eval or activation != Decimal(str(entry)))
            yield "ACTIVATE", activation, None, late
            if not stop_order or historical:
                return
            status = RecommendationStatusEnum.ACTIVE
        if status != RecommendationStatusEnum.ACTIVE:
            return
        if "SL_HIT" not in done and "FINAL_CLOSE" not in done and touches(stop, "SL"):
            if historical and next(targets(), None) is not None:
                yield "AMBIGUOUS", None, None, False
            else:
                yield "STOP", self._paper_stop_fill(side, stop, close), None, False
            return
        if historical:
            hits = tuple(targets())
            if len(hits) > 1:
                yield "AMBIGUOUS", None, None, False
            else:
                yield from hits
        else:
            yield from targets()

    @staticmethod
    def _stuck_final_target(trigger: Dict[str, Any]):
        """(final index, final price) for a legacy stuck row, else None.

        Stored open 0.00 with the final target already recorded and no
        final close: the window evaluator would never yield that target
        again, so without this drive the row stays ACTIVE until a stop
        touch closes it at the wrong price/reason. The lifecycle
        callback re-proves every condition under the row lock; this only
        routes the settlement to it. A stored remainder still open
        (a declared 0.05%) is not stuck and is never driven."""
        targets = trigger.get("targets") or []
        raw_open = trigger.get("open_size_percent")
        if not targets or raw_open is None:
            return None
        try:
            open_size = Decimal(str(raw_open))
        except (InvalidOperation, ValueError, TypeError, AttributeError):
            return None
        done = trigger.get("processed_events", set())
        if not (open_size == 0 and f"TP{len(targets)}_HIT" in done
                and "FINAL_CLOSE" not in done):
            return None
        # Stored hit evidence first: the recorded TP price settles
        # even when the formed final level is missing/invalid; the
        # written level is next; with neither, price 0 routes to the
        # locked callback, which saves the explicit unproven state
        # instead of this tick judging a newer stop/target.
        recorded = (trigger.get("recorded_target_prices") or {}).get(len(targets))
        try:
            recorded_price = Decimal(str(recorded)) if recorded is not None else Decimal(0)
        except (InvalidOperation, ValueError, TypeError):
            recorded_price = Decimal(0)
        if recorded_price.is_finite() and recorded_price > 0:
            return len(targets), recorded_price
        final = targets[-1]
        try:
            price = Decimal(str(final.get("price"))) if isinstance(final, dict) else Decimal(0)
        except (InvalidOperation, ValueError, TypeError, AttributeError):
            price = Decimal(0)
        return len(targets), (price if price.is_finite() and price > 0 else Decimal(0))

    def _plan_core_effects(self, trigger, high_price, low_price, close_price,
                           *, first_eval, venue_crossing):
        """Ordered lifecycle effects for one recommendation tick, decided
        without writing. Each entry is (kind, price, index, late); STOP
        carries its CloseAction price and writes nothing itself. Lazy:
        effects are produced as the executor consumes them, so a corrupt
        later target cannot prevent an earlier effect that precedes it
        (the pre-batch interleaved order)."""
        status = trigger.get("status")
        if trigger.get("reference_price") is None and status == RecommendationStatusEnum.PENDING:
            trigger = {**trigger, "reference_price": self._observed_reference(
                trigger.get("item_type", "recommendation"), trigger.get("id"),
                close_price if close_price is not None else high_price)}
        yield from self.recommendation_window_effects(
            trigger, high_price, low_price, close_price, first_eval=first_eval)

    def _plan_user_trade_effects(self, trigger, high_price, low_price, close_price):
        """Lazy like _plan_core_effects: a corrupt later target must not
        prevent an earlier effect that precedes it."""
        status = trigger.get("status")
        side = trigger.get("side")
        processed_events = trigger.get("processed_events", set())
        if status in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            entry_price = trigger.get("entry")
            sl_price = trigger.get("stop_loss")
            published_at = trigger.get("original_published_at")
            if published_at and datetime.now(timezone.utc) < published_at:
                return
            if trigger.get("tracking_kind") == "WATCH":
                if self._is_price_condition_met(side, low_price, high_price, sl_price, "SL"):
                    yield ("WATCH_TERMINAL", sl_price, "STOP_TOUCHED", None)
                    return
                targets = trigger.get("targets") or []
                for i, target in enumerate(targets, 1):
                    if f"WATCH_TP{i}_HIT" in processed_events:
                        continue
                    price = Decimal(str(target.get("price")))
                    if not self._is_price_condition_met(side, low_price, high_price, price, "TP"):
                        break
                    if i == len(targets):
                        yield ("WATCH_TERMINAL", price, "TARGET_REACHED",
                               {"tracking": "FULL", "targets_total": len(targets)})
                    else:
                        yield ("WATCH_TARGET", price, i, None)
                return
            if "INVALIDATED" not in processed_events and self._is_price_condition_met(
                    side, low_price, high_price, sl_price, "SL"):
                yield ("UT_INVALIDATE", sl_price, None, None)
                return
            if "ACTIVATED" not in processed_events and price_condition_met(
                    side, low_price, high_price, entry_price, "ENTRY",
                    reference_price=trigger.get("reference_price") or self._observed_reference(
                        trigger.get("item_type", "user_trade"), trigger.get("id"),
                        close_price if close_price is not None else high_price),
                    order_type=trigger.get("order_type") or "LIMIT"):
                yield ("UT_ACTIVATE", None, None, None)
            return
        if status == UserTradeStatusEnum.ACTIVATED:
            stuck = self._stuck_final_target(trigger)
            if stuck is not None:
                yield ("UT_STUCK", stuck[1], stuck[0], None)
                return
            sl_price = trigger.get("stop_loss")
            if "SL_HIT" not in processed_events and "FINAL_CLOSE" not in processed_events:
                if self._is_price_condition_met(side, low_price, high_price, sl_price, "SL"):
                    yield ("UT_SL", self._paper_stop_fill(
                        side, sl_price,
                        close_price if trigger.get("close_fill_ok", False) else None), None, None)
                    return
            for i, target in enumerate(trigger.get("targets", []) or [], 1):
                if f"TP{i}_HIT" in processed_events:
                    continue
                price = Decimal(str(target.get("price")))
                if self._is_price_condition_met(side, low_price, high_price, price, "TP"):
                    yield ("UT_TP", price, i, None)

    async def _execute_core_effects(self, trigger, plan, *, trailing_fence=None,
                                    venue_crossing=None):
        """Apply a planned effect list in order. Runs off the alert loop:
        every entry except STOP is a synchronous-DB lifecycle write."""
        actions: List[BaseAction] = []
        item_id = trigger.get("id")
        evidence_kw = {"venue_crossing": venue_crossing} if venue_crossing is not None else {}
        for kind, price, index, late in plan:
            if kind == "STOP":
                actions.append(CloseAction(rec_id=item_id, price=price, reason="SL_HIT",
                                           venue_crossing=venue_crossing))
                return actions
            if kind == "ACTIVATE":
                if price is None:
                    await self.lifecycle_service.process_activation_event(item_id, **evidence_kw)
                else:
                    await self.lifecycle_service.process_activation_event(
                        item_id, activation_price=price, late=late, **evidence_kw)
            elif kind == "INVALIDATE":
                await self.lifecycle_service.process_invalidation_event(item_id)
            elif kind == "TARGET":
                applied = await self.lifecycle_service.process_tp_hit_event(
                    item_id, index, price, **evidence_kw,
                    **({'trailing_fence': trailing_fence} if trailing_fence is not None else {}),
                    **({'expected_terms': trigger['scalar_target_terms'].candidate(index)}
                       if 'scalar_target_terms' in trigger else {}))
                if applied is False:
                    self._mark_mutated(trigger)
                    return actions
            elif kind == "WATCH_TERMINAL":
                await self.lifecycle_service.process_watch_terminal_event(
                    item_id, index, price, **({"detail": late} if late else {}))
            elif kind == "WATCH_TARGET":
                await self.lifecycle_service.process_watch_target_event(item_id, index, price)
            elif kind == "UT_INVALIDATE":
                await self.lifecycle_service.process_user_trade_invalidation_event(item_id, price)
            elif kind == "UT_ACTIVATE":
                await self.lifecycle_service.process_user_trade_activation_event(item_id)
            elif kind == "UT_STUCK":
                await self.lifecycle_service.process_user_trade_tp_hit_event(
                    item_id, index, price, _stuck_recovery=True)
            elif kind == "UT_SL":
                await self.lifecycle_service.process_user_trade_sl_hit_event(item_id, price)
                self._mark_mutated(trigger)
                return actions
            elif kind == "UT_TP":
                await self.lifecycle_service.process_user_trade_tp_hit_event(item_id, index, price)
            self._mark_mutated(trigger)
        return actions

    async def _evaluate_core_triggers(
        self,
        trigger: Dict[str, Any],
        high_price: Decimal,
        low_price: Decimal,
        close_price: Optional[Decimal] = None,
        *, venue_crossing: Optional[ScalarCrossing] = None,
        trailing_fence: TrailingRecoveryFence | None = None,
    ) -> List[BaseAction]:
        actions: List[BaseAction] = []
        item_id         = trigger.get("id")
        status          = trigger.get("status")
        side            = trigger.get("side")
        item_type       = trigger.get("item_type", "recommendation")
        processed_events = trigger.get("processed_events", set())
        first_eval = self._first_evaluation(item_type, item_id)

        try:
            if item_type == "recommendation":
                if status == RecommendationStatusEnum.ACTIVE:
                    stuck = self._stuck_final_target(trigger)
                    if stuck is not None:
                        # Settle the stored result before any native
                        # dispatch or stop/target judgement on this
                        # tick; the locked callback re-proves it.
                        # DB write off this loop even on the native path
                        # (plan_candle_ready reaches here on the loop).
                        await self._run_off_loop(lambda: self.lifecycle_service.process_tp_hit_event(
                            item_id, stuck[0], stuck[1],
                            _stuck_recovery=True,
                            **({'trailing_fence': trailing_fence}
                               if trailing_fence is not None else {})))
                        self._mark_mutated(trigger)
                        return actions
                if trigger.get("native_order_kind") is not None:
                    # Native records never fall back to OHLC/legacy H2 or LIMIT.
                    # Keep all other native effects held until their evidence path is reviewed.
                    is_plan = trigger.get("native_order_kind") == "PLAN"
                    if is_plan:
                        owner = getattr(getattr(self, "streamer", None), "plan_evidence", None)
                        if hasattr(owner, 'for_item'):
                            owner = owner.for_item(item_id)
                    else:
                        owner = getattr(self, "native_stage_b_evidence_owner", None)
                    if status in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE) and owner is not None:
                        revision = trigger.get("native_acceptance_revision")
                        runtime_plan = is_plan and isinstance(revision, str) and revision.startswith('telegram-plan:')
                        if runtime_plan and item_id not in getattr(
                                owner, '_accepted', {}):
                            # Restart: registry starts empty; rebind
                            # from the durable fence/checkpoint
                            # before judging anything (blocker 2).
                            # Throttled: a pre-fence plan has nothing
                            # durable to rebind yet.
                            attempts = self.__dict__.setdefault(
                                '_plan_rebind_attempts', {})
                            now_mono = time.monotonic()
                            if now_mono - attempts.get(item_id, 0) >= 30:
                                attempts[item_id] = now_mono
                                def _rebind():
                                    with session_scope() as session:
                                        return self.lifecycle_service.rebind_live_plan_evidence(
                                            session, item_id, revision,
                                            owner)
                                await asyncio.to_thread(_rebind)
                        held_reason = getattr(owner, 'held_reason', None)
                        if runtime_plan and held_reason:
                            # Pure DB segment: worker thread, never this loop.
                            def _record_hold():
                                with session_scope() as session:
                                    self.lifecycle_service.record_plan_evidence_hold(
                                        session, item_id, revision, held_reason)
                            await asyncio.to_thread(_record_hold)
                            return actions
                        if runtime_plan and not owner.due_for_write(item_id, time.monotonic()):
                            return actions
                        evidence = (await owner.recover_slice(item_id, revision) if runtime_plan
                                    else await owner.recover(item_id, revision))
                        if runtime_plan and evidence is None:
                            # Capture the live fence HERE, on the loop that
                            # owns the evidence owner's point dict (the
                            # streamer mutates it on this loop); the worker
                            # thread must not read it concurrently. The DB
                            # segment then runs off-loop with the captured
                            # point; the watermark is adopted below, after
                            # commit.
                            _live_fence = getattr(owner, "live_fence", None)
                            fence_point = _live_fence() if callable(_live_fence) else None
                            def _bind_fence():
                                with session_scope() as session:
                                    return self.lifecycle_service.bind_live_plan_fence(
                                        session, item_id, revision, owner,
                                        fence_point=fence_point)
                            binding = await asyncio.to_thread(_bind_fence)
                            if binding is not None:  # Only adopt the watermark after the transaction commits.
                                owner.adopt_live_fence(item_id, revision, *binding)
                            return actions
                        if evidence is not None:
                            if runtime_plan:
                                evidence_item_id, stored, window, points, final_bars, checkpoint = evidence
                                options = {"final_candle": final_bars, "plan_checkpoint": checkpoint}
                            elif is_plan:
                                evidence_item_id, stored, window, points, final_bars = evidence
                                options = {"final_candle": final_bars}
                            else:
                                evidence_item_id, stored, window, points = evidence
                                options = {}
                            # DB segment in a worker thread (points are an
                            # immutable snapshot; owner acknowledgement
                            # stays on this loop after the commit).
                            async def _stage():
                                completed = False
                                verified_tail = None
                                with session_scope() as session:
                                    applied = await self.lifecycle_service.stage_native_stage_b(
                                        session, item_id, revision=revision, evidence_item_id=evidence_item_id,
                                        stored=stored, window=window, points=points, **options)
                                    if runtime_plan:
                                        plan_row = self.repo.get(session, item_id)
                                        completed = bool(plan_row and plan_row.status == RecommendationStatusEnum.CLOSED)
                                        committed_marker = plan_row.native_entry_progress if plan_row else None
                                        if (isinstance(committed_marker, dict)
                                                and committed_marker.get('checkpoint') == self.lifecycle_service._native_stage_b_point_record(points[-1])):
                                            verified_tail = points[-1]
                                return applied, completed, verified_tail
                            applied, completed, verified_tail = await self._run_off_loop(_stage)
                            if verified_tail is not None:
                                owner.acknowledge_slice(item_id, stored, verified_tail)
                            if completed:
                                owner.finish_live(item_id, revision)
                            if applied:
                                self._mark_mutated(trigger)
                    return actions
                # Pure decision first, on this loop: a tick that touches
                # no level must not pay a worker thread + fresh event
                # loop (measured ~550us vs ~0.1us direct, per tick per
                # trigger, on the current small deployment profile). Only a planned lifecycle
                # DB write is offloaded, preserving order and the
                # mark-mutated-after-write contract.
                # Peek the first effect on this loop: no effect (the
                # overwhelmingly common no-touch tick) pays no thread.
                # The rest of the lazy plan is consumed by the executor
                # in order, preserving the interleaved plan/apply order.
                plan = self._plan_core_effects(
                    trigger, high_price, low_price, close_price,
                    first_eval=first_eval, venue_crossing=venue_crossing)
                first = next(plan, None)
                if first is not None:
                    chained = chain((first,), plan)
                    if first[0] == "STOP":
                        # STOP writes nothing itself; its close is
                        # applied by the worker off this loop.
                        actions.extend(await self._execute_core_effects(
                            trigger, chained, trailing_fence=trailing_fence,
                            venue_crossing=venue_crossing))
                    else:
                        actions.extend(await self._run_off_loop(
                            lambda: self._execute_core_effects(
                                trigger, chained, trailing_fence=trailing_fence,
                                venue_crossing=venue_crossing)))
                return actions

            if item_type == "user_trade":
                plan = self._plan_user_trade_effects(
                    trigger, high_price, low_price, close_price)
                first = next(plan, None)
                if first is not None:
                    chained = chain((first,), plan)
                    actions.extend(await self._run_off_loop(
                        lambda: self._execute_core_effects(
                            trigger, chained, trailing_fence=trailing_fence)))
                return actions

        except TrailingRecoveryStale:
            raise
        except Exception as _e:
            if trailing_fence is not None:
                raise
            log.error("Error evaluating trigger for %s id=%s (%s)", item_type, item_id, type(_e).__name__)

        return actions

    # ─────────────────────────────────────────────────────────────────────────
    # Utility
    # ─────────────────────────────────────────────────────────────────────────

    def _find_user_id_for_rec(
        self, rec_id: int, trig_list: List[Dict[str, Any]], _present_only: bool = False
    ) -> Optional[str]:
        """Owner of the RECOMMENDATION trigger with this id. A user-trade trigger with the
        same number is a different item and never matches (F-54). _present_only returns
        a truthy marker when a recommendation trigger exists (even without a user_id)."""
        for t in trig_list:
            if t.get("item_type") == "recommendation" and t.get("id") == rec_id:
                return (t.get("user_id") or "present") if _present_only else t.get("user_id")
        return None

    def stop(self) -> bool:
        """Stop the service; True only on a complete stop.

        A checkpoint thread still alive past the bounded join
        (reviewer 20342) makes this return False with the stop
        declared degraded/incomplete in owner diagnostics and
        leases deliberately NOT released under the live thread
        (they expire by TTL, or a later stop() releases them
        once the thread has exited).  Callers must not mark a
        graceful/complete shutdown on False.
        """
        errors_before = len(
            self.__dict__.get("_stop_drain_errors", ()))
        # _stopping under the checkpoint-thread lock: a scheduler
        # either created its thread before this point (the join
        # below then waits for it) or re-checks inside the lock
        # and creates none after stop() has begun; the existing
        # thread is joined below, or the stop is declared
        # degraded/incomplete on join timeout.
        with self._checkpoint_thread_lock_get():
            self._stopping = True
            wake = self.__dict__.get("_evaluation_checkpoint_wake")
            if wake is not None:
                wake.set()
        self._guard_stopped_at = time.monotonic()
        self._loop_heartbeat_mono = None
        # Bounded drain budget (see __init__): 3x the persist
        # timeout by default. stop() always returns within the
        # budget plus a short cancellation/exit grace, settling
        # stuck/failed hold writes by name instead of hanging or
        # counting them drained (reviewer HOLD on 51826ce3).
        try:
            drain_budget = float(self.__dict__.get(
                "_stop_drain_timeout_seconds", 30.0) or 30.0)
        except (TypeError, ValueError):
            drain_budget = 30.0
        drain_budget = max(0.05, drain_budget)
        try:
            if self.streamer and hasattr(self.streamer, "stop"):
                self.streamer.stop()
            if self._bg_loop and self._bg_loop.is_running():
                # Drain owned tasks (heartbeat included) before stopping
                # the loop: cancelling and stopping in one batch leaves
                # the heartbeat coroutine pending at thread exit.
                owned = [t for t in (self._routing_task,
                                     getattr(self, "_heartbeat_task", None),
                                     self._price_cache_task,
                                     self._index_sync_task,
                                     *self._symbol_workers.values(),
                                     self.__dict__.get(
                                         "_evidence_hold_retry_task"),
                                     self.__dict__.get(
                                         "_legacy_migration_task"),
                                     *self.__dict__.get(
                                         "_held_replay_tasks", {}).values(),
                                     *self.__dict__.get(
                                         "_hold_cleanup_tasks", {}).values(),
                                     *self.__dict__.get(
                                         "_hold_late_write_tasks", ()),
                                     *self.__dict__.get(
                                         "_hold_store_write_tasks", ()),
                                     *self.__dict__.get(
                                         "_resync_retry_tasks",
                                         {}).values(),
                                     self.__dict__.get(
                                         "_rebuild_task"))
                         if t is not None]
                loop = self._bg_loop
                # Snapshot in-flight writes with their records now:
                # one failing before the shutdown task runs must
                # still be retried/settled, not lost with its
                # registry entry.
                snapshot = {
                    t: list(records) for t, records in
                    self.__dict__.get(
                        "_hold_store_write_records", {}).items()}
                for t in self.__dict__.get(
                        "_hold_store_write_tasks", ()):
                    snapshot.setdefault(t, [])
                def _schedule_shutdown():
                    async def _shutdown():
                        # Durable hold writes are not cancelled
                        # while they can still land: cancelling
                        # the asyncio wrapper does not wait for
                        # its to_thread worker, so the loop could
                        # stop before the DB write lands (fa515e07
                        # HOLD). But the wait is bounded by the
                        # drain budget (51826ce3 HOLD): a stuck
                        # writer is settled by name as outstanding
                        # debt and stop() returns; a failed write
                        # gets one bounded retry inside the budget
                        # and is then settled the same way, never
                        # gathered away as drained.
                        deadline = loop.time() + drain_budget
                        retried = set()
                        inspected = set()
                        try:
                            while True:
                                records_by_task = dict(snapshot)
                                records_by_task.update({
                                    t: list(records) for t, records in
                                    self.__dict__.get(
                                        "_hold_store_write_records",
                                        {}).items()})
                                writes = [t for t in records_by_task
                                          if not t.done()]
                                uninspected = [
                                    t for t in records_by_task
                                    if t.done()
                                    and id(t) not in inspected]
                                others = []
                                seen = set()
                                candidates = list(owned)
                                candidates += list(self.__dict__.get(
                                    "_held_replay_tasks",
                                    {}).values())
                                candidates += list(self.__dict__.get(
                                    "_hold_cleanup_tasks",
                                    {}).values())
                                candidates += list(self.__dict__.get(
                                    "_hold_late_write_tasks", ()))
                                candidates += list(self.__dict__.get(
                                    "_resync_retry_tasks",
                                    {}).values())
                                candidates += list(self.__dict__.get(
                                    "_background_futures", ()))
                                candidates.append(self.__dict__.get(
                                    "_rebuild_task"))
                                write_ids = {id(t) for t in writes}
                                for task in candidates:
                                    if task is None or task.done() \
                                            or id(task) in seen \
                                            or id(task) in write_ids:
                                        continue
                                    seen.add(id(task))
                                    others.append(task)
                                if not writes and not others \
                                        and not uninspected:
                                    break
                                remaining = deadline - loop.time()
                                if remaining <= 0:
                                    for task in writes:
                                        await self._settle_unlanded_hold_write(
                                            records_by_task.get(task),
                                            "hold_write_stuck_at_shutdown",
                                            error="drain_timeout_%ss"
                                            % drain_budget)
                                        inspected.add(id(task))
                                        task.cancel()
                                    for task in uninspected:
                                        inspected.add(id(task))
                                        if task.cancelled():
                                            await self._settle_unlanded_hold_write(
                                                records_by_task.get(task),
                                                "hold_write_failed_at_shutdown",
                                                error="CancelledError")
                                        elif task.exception() is not None:
                                            await self._settle_unlanded_hold_write(
                                                records_by_task.get(task),
                                                "hold_write_failed_at_shutdown",
                                                error=type(
                                                    task.exception()
                                                ).__name__)
                                    if others:
                                        errors = self.__dict__.setdefault(
                                            "_stop_drain_errors", [])
                                        named = ("stop_drain_timeout:"
                                                 "others=%d" % len(others))
                                        if named not in errors:
                                            errors.append(named)
                                        log.error(
                                            "AlertService: %s -- "
                                            "background tasks did not "
                                            "end inside the drain "
                                            "budget; cancelling and "
                                            "returning.", named)
                                    for task in others:
                                        task.cancel()
                                    # Short grace for cancellation
                                    # delivery only; still bounded.
                                    try:
                                        await asyncio.wait_for(
                                            asyncio.gather(
                                                *[t if isinstance(
                                                    t, asyncio.Task)
                                                  else asyncio.wrap_future(
                                                      t, loop=loop)
                                                  for t in others + writes],
                                                return_exceptions=True),
                                            timeout=1.0)
                                    except asyncio.TimeoutError:
                                        log.error(
                                            "AlertService: "
                                            "stop_drain_cancel_grace_"
                                            "timeout -- returning "
                                            "without the stuck tasks.")
                                    break
                                for task in others:
                                    task.cancel()
                                if writes or others:
                                    try:
                                        await asyncio.wait_for(
                                            asyncio.shield(asyncio.gather(
                                                *[t if isinstance(
                                                    t, asyncio.Task)
                                                  else asyncio.wrap_future(
                                                      t, loop=loop)
                                                  for t in others + writes],
                                                return_exceptions=True)),
                                            timeout=remaining)
                                    except asyncio.TimeoutError:
                                        log.warning(
                                            "AlertService: shutdown "
                                            "drain budget exhausted; "
                                            "settling stuck writes "
                                            "by name.")
                                        continue
                                # Inspect every finished write:
                                # success lands, failure retries
                                # once inside the budget, then
                                # settles by name.
                                for task in list(records_by_task):
                                    if not task.done() \
                                            or id(task) in inspected:
                                        continue
                                    inspected.add(id(task))
                                    records = records_by_task.get(task)
                                    if task.cancelled():
                                        await self._settle_unlanded_hold_write(
                                            records,
                                            "hold_write_failed_at_shutdown",
                                            error="CancelledError")
                                        continue
                                    exc = task.exception()
                                    if exc is None:
                                        continue
                                    uncovered = [
                                        r for r in records or ()
                                        if not self._hold_covered_by_saved(r)]
                                    key = frozenset(
                                        self._hold_identity(r)
                                        for r in uncovered)
                                    if uncovered and key not in retried \
                                            and loop.time() < deadline:
                                        retried.add(key)
                                        log.warning(
                                            "AlertService: hold write "
                                            "failed during shutdown "
                                            "(%s); one bounded retry "
                                            "inside the drain budget.",
                                            type(exc).__name__)
                                        retry = \
                                            self._start_hold_store_write(
                                                uncovered)
                                        snapshot[retry] = list(uncovered)
                                    else:
                                        await self._settle_unlanded_hold_write(
                                            records,
                                            "hold_write_failed_at_shutdown",
                                            error=type(exc).__name__)
                        except Exception as _exc:
                            errors = self.__dict__.setdefault(
                                "_stop_drain_errors", [])
                            named = "stop_drain_failed:%s" % \
                                type(_exc).__name__
                            if named not in errors:
                                errors.append(named)
                            log.error(
                                "AlertService: %s -- shutdown drain "
                                "failed; returning bounded.", named)
                        finally:
                            loop.stop()
                    loop.create_task(_shutdown())
                loop.call_soon_threadsafe(_schedule_shutdown)
            elif self._bg_loop and not self._bg_loop.is_closed():
                # Already-stopped loop: run it briefly to drain the
                # owned heartbeat cancellation to completion.
                heartbeat_task = getattr(self, "_heartbeat_task", None)
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        self._bg_loop.run_until_complete(asyncio.wait_for(
                            asyncio.gather(heartbeat_task, return_exceptions=True), timeout=5))
                    except Exception as exc:
                        log.warning("AlertService heartbeat drain failed (%s)", type(exc).__name__)
            if self._bg_thread:
                # Bounded join reserving the full debt-write
                # limit: settlement debt writes start only when
                # the drain expires and run up to the whole
                # _hold_debt_persist_budget_seconds each (one
                # settlement per snapshotted write), then the 1s
                # cancel grace and 5s loop-exit grace. Joining
                # for drain+5 alone returned before the debt
                # rewrite could land. A thread that still has
                # not exited is named, never waited on forever
                # (51826ce3 HOLD).
                settlements = len(locals().get("snapshot") or ()) \
                    or 1
                self._bg_thread.join(
                    timeout=self._stop_join_timeout_seconds(
                        drain_budget, settlements))
                if self._bg_thread.is_alive():
                    errors = self.__dict__.setdefault(
                        "_stop_drain_errors", [])
                    named = "stop_bg_thread_join_timeout"
                    if named not in errors:
                        errors.append(named)
                    log.error(
                        "AlertService: %s -- background thread did "
                        "not exit inside the bounded join; stop() "
                        "returns with the failure named.", named)
            self._heartbeat_task = None
            self._loop_heartbeat_mono = None
        except Exception as _e:
            log.error("Error stopping AlertService. (%s)", type(_e).__name__)
        # The checkpoint thread commits renew/flush/release steps on
        # its own sessions: join it (bounded by the drain budget)
        # before releasing leases, so no commit of its can land
        # after stop() returns and race the caller's session/engine
        # teardown close().
        joined = self._join_evaluation_checkpoint_thread(drain_budget)
        if not joined:
            # Reviewer 20342: explicit declared degradation and
            # refusal of a false completion.  The thread may
            # still renew/flush/release on its own sessions, so
            # releasing leases here would hand ownership to the
            # next owner while the old thread can still commit
            # beside it -- and doing so silently would read as a
            # clean stop.  Leases stay held (grants retained):
            # they expire by TTL if the process exits, and a
            # later stop() releases them once the thread exits.
            errors = self.__dict__.setdefault(
                "_stop_drain_errors", [])
            for named in (
                    "stop_degraded_checkpoint_thread_alive",
                    "stop_lease_release_refused_"
                    "checkpoint_thread_alive"):
                if named not in errors:
                    errors.append(named)
            self.__dict__["_stop_degraded"] = True
            self.__dict__["_stop_complete"] = False
            self.__dict__["_stop_lease_release_refused"] = True
            log.error(
                "AlertService: stop_degraded_checkpoint_thread_"
                "alive -- checkpoint thread still alive after "
                "the bounded join; stop is incomplete, worker "
                "leases were NOT released and stay held until "
                "TTL expiry or a later stop() after the thread "
                "exits. Do not mark this shutdown graceful.")
            return False
        self.__dict__["_stop_lease_release_refused"] = False
        # Release every held lease so the next owner acquires at
        # once at a higher generation instead of waiting out the
        # TTL.  Per-symbol isolated and best-effort: a release
        # failure leaves that lease to expire, named in owner
        # diagnostics, and never blocks shutdown -- but it is
        # not a complete stop either.
        release_incomplete = False
        try:
            released = self._release_all_worker_leases()
            if released and not all(released.values()):
                release_incomplete = True
        except Exception as _e:
            release_incomplete = True
            log.error(
                "Error releasing worker leases on stop. (%s)",
                type(_e).__name__)
        finally:
            self.__dict__["_worker_lease_live_started"] = False
        if release_incomplete:
            errors = self.__dict__.setdefault(
                "_stop_drain_errors", [])
            named = "stop_lease_release_incomplete"
            if named not in errors:
                errors.append(named)
            log.error(
                "AlertService: %s -- some worker leases were not "
                "released on stop and are left to expire by TTL; "
                "stop is declared degraded/incomplete.", named)
        new_errors = len(
            self.__dict__.get("_stop_drain_errors", ())) \
            > errors_before
        complete = not (release_incomplete or new_errors)
        self.__dict__["_stop_degraded"] = not complete
        self.__dict__["_stop_complete"] = complete
        return complete

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
