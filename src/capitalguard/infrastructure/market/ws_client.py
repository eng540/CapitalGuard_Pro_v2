# File: src/capitalguard/infrastructure/market/ws_client.py
# Version: v4.1.0-UM-AGGTRADE (feed provenance fix, revision 2)
#
# Feed provenance fix (bounded union candidate, revised after independent review):
#   - Venue: Binance USDⓈ-M Futures WebSocket (fstream.binance.com/market/stream).
#   - Stream: aggTrade point ticks (low == high == close == trade price); the
#     aggregate trade id `a` is monotonic per symbol and is the integrity chain.
#   - Integrity: per-symbol dedupe by `a`, gap detection (a > last+1), bounded
#     REST backfill from fapi aggTrades (fromId inclusive, probe-verified),
#     replay flagging, degraded state that never silently resumes: continuity
#     to the live head is VERIFIED at flush time (not inferred from pagination).
#   - Recovery is bounded: one retry timer per symbol, capped consecutive
#     failures (then a cooldown and a fresh budget), capped resync
#     buffers (an overflow is continuity-safe: the next tick re-detects the gap
#     via the id chain and re-backfills from the unchanged watermark), and a
#     total escalation cap per resync episode: after two exhausted budgets
#     (or the episode age bound) the gap is declared UNRECOVERED -- recorded
#     with watermark/observed head/last failure, watermark reset to the
#     newest live agg id seen, in-gap ticks dropped unevaluated, degradation
#     cleared, live evaluation resumed from the next tick only. A recovery
#     is never invented; resync_done still means verified continuity.
#   - `st` is an optional extension: observed live, no documented UM contract,
#     never required, never branched on.

import asyncio
import json
import logging
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Set

import websockets
# websockets 12.0 does not bind the exceptions submodule on a plain
# `import websockets`; the listen loop's except clauses name
# websockets.exceptions.ConnectionClosed, and an AttributeError while
# matching an except clause bypasses even the generic handler, so
# the submodule import must be explicit here, never left to whatever
# else the process happened to import first (CI #8298).
import websockets.exceptions  # noqa: F401

from capitalguard.infrastructure.market.aggtrades_budget import (
    FUTURES_AGGTRADES_WEIGHT, FUTURES_BUDGET_BURST_CALLS,
    FUTURES_BUDGET_CALLS_PER_MINUTE, FUTURES_WEIGHT_LIMIT_PER_MINUTE,
    SPOT_AGGTRADES_WEIGHT, SPOT_BUDGET_BURST_CALLS,
    SPOT_BUDGET_CALLS_PER_MINUTE, SPOT_WEIGHT_LIMIT_PER_MINUTE,
    AggTradesBudgetWaitRefused, aggtrades_budget)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed
from capitalguard.infrastructure.resource_priority import (
    Lane, LaneRefused, governor as _resource_governor)

log = logging.getLogger(__name__)


def _positive_agg_trade_price(raw: Any) -> float:
    price = float(raw)
    if not math.isfinite(price) or price <= 0:
        raise ValueError("aggTrade price must be positive and finite")
    return price


class _BackfillSuperseded(Exception):
    """The symbol was unsubscribed (or the client stopped) while this
    backfill was in flight, so its episode no longer exists: abort
    quietly without recreating or touching any per-symbol sync state.
    Distinct from a continuity failure, which is a real defect of a
    live episode and must stay degraded and counted."""


class _EvidenceMissing(RuntimeError):
    """The venue REST answer itself proves the needed agg ids are absent
    (first row jumps over the expected id, or the page ends before a
    target the live stream already observed). This is the ONLY path that
    may declare a gap unrecovered (owner decision 2026-12-30): elapsed
    time, distance and repeated transport failures never abandon the
    recovery -- CapitalGuard is a proof platform, delay is acceptable,
    an unproven result is not."""


@dataclass(frozen=True)
class BinanceFinalKline:
    symbol: str
    market: str
    interval: str
    open_ms: int
    end_ms: int  # exclusive, unlike Binance k.T
    emitted_at_ms: int
    close: Decimal


_PLAN_INTERVAL_MS = {"1m":60_000, "3m":180_000, "5m":300_000, "15m":900_000,
                     "30m":1_800_000, "1h":3_600_000, "2h":7_200_000, "4h":14_400_000,
                     "6h":21_600_000, "8h":28_800_000, "12h":43_200_000, "1d":86_400_000}


def parse_binance_final_kline(packet, market):
    """Decode final UTC klines delivered by the existing venue socket, not tick prices."""
    if market not in {"Futures", "Spot"} or not isinstance(packet, dict):
        return None
    body = packet.get("data")
    if not isinstance(body, dict) or body.get("e") != "kline":
        return None
    kline = body.get("k")
    if not isinstance(kline, dict) or kline.get("x") is not True:
        return None
    symbol, interval = body.get("s"), kline.get("i")
    if (not isinstance(symbol, str) or not symbol.isascii() or not 5 <= len(symbol) <= 20 or not symbol.isalnum()
            or symbol != symbol.upper() or symbol != kline.get("s") or not isinstance(interval, str)
            or interval not in _PLAN_INTERVAL_MS or packet.get("stream") != f"{symbol.lower()}@kline_{interval}"):
        return None
    opened, closed, emitted = kline.get("t"), kline.get("T"), body.get("E")
    if any(type(value) is not int for value in (opened, closed, emitted)):
        return None
    step = _PLAN_INTERVAL_MS[interval]
    if opened < 0 or opened % step or closed + 1 != opened + step or emitted < closed:
        return None
    try:
        close = Decimal(kline.get("c"))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not close.is_finite() or close <= 0:
        return None
    return BinanceFinalKline(symbol, market, interval, opened, closed + 1, emitted, close)


class BinanceWSClient:
    """
    Persistent WebSocket client for Binance USDⓈ-M Futures aggTrade streams.
    Live SUBSCRIBE/UNSUBSCRIBE without dropping the connection.
    Emits dict payloads through the handler:
      tick:    {"symbol", "price", "venue_ts", "agg_id", "replay"}
      control: {"control": "resync_start"|"resync_done"|"unsubscribed"
                |"resync_gap_unrecovered",
                "symbol", "gap_started_mono"?}
    """

    MARKET = "Futures"
    _PLAN_REQUEST_SPACING = 1.0
    BASE = "wss://fstream.binance.com/market/stream"
    AGGTRADES_REST = "https://fapi.binance.com/fapi/v1/aggTrades"
    _BACKFILL_PAGE_LIMIT = 1000          # request size; the loop follows actual rows returned
    _BACKFILL_MAX_PAGES = 50             # absurd-gap guard: stay degraded beyond this
    # Large gaps: the first pages replay trade-by-trade (exact); later pages are
    # collapsed into one low/high/close WINDOW each, so a long outage cannot
    # outlast the replay throughput. A window keeps the extremes (no touch is
    # lost) and carries its ordered monotonic LEGS (turning points), so the
    # consumer can still tell whether the stop or the target was reached
    # first inside the window (reviewer HOLD 2026-12-29, cause 3).
    _BACKFILL_COLLAPSE_AFTER_PAGES = 5
    # Page cap aligned with the episode age bound below at the paced
    # rate: 300 collapsed pages at one page start per second is the
    # most one episode may page before it must declare the gap
    # unrecovered. The old 2000-page cap let a progressing backfill
    # chase the live head for ~33 min per attempt (live 2026-12-29:
    # BTCUSDT degraded with REST succeeding and a backfill running,
    # /ready red, no failure for the escalation cap to judge).
    _BACKFILL_MAX_PAGES_COLLAPSED = 100000  # no abandonment cap: fixed target bounds paging
    # REST budget arithmetic (Binance docs, re-verified 2026-12-29):
    # fapi aggTrades costs 20 weight/call against a 2400 weight/min IP
    # limit. The pace below is per symbol, so two symbols paging together
    # at one page start per second each would spend the WHOLE 2400/min
    # (429, then 418) -- reviewer HOLD 2026-12-29, cause 2. The shared
    # budget enforcer therefore caps ALL aggTrades REST calls of the
    # venue across symbols AND across callers: the budget is the one
    # process-wide per-venue executor in aggtrades_budget.py, shared
    # with BinancePricing.get_timed_spot_price and
    # BinanceClient.fetch_agg_trades, not a per-client bucket
    # (reviewer HOLD 2026-12-29, cause 2). Sustained 60 calls/min
    # = 1200 weight/min (50% of the venue limit, the other half left to
    # the rest of the bot), burst 5 calls (the exact-replay pages), so
    # the worst rolling minute is 65 calls = 1300 weight, a declared
    # 46% margin under the venue limit. Futures and Spot do NOT share a
    # limit (fapi 2400/min vs api 6000/min, separate products), so each
    # venue has its own budget.
    # The pace is a minimum interval between page STARTS, not a fixed
    # sleep added after REST latency: sleeping pace+latency serially
    # capped throughput below the live agg rate of a busy symbol, so the
    # watermark advanced forever without catching the head.
    _BACKFILL_COLLAPSED_PAGE_PACE = 1.0  # min seconds between collapsed page starts
    # Mirrors of the aggtrades_budget constants (single source there).
    _AGGTRADES_WEIGHT = FUTURES_AGGTRADES_WEIGHT
    _REST_WEIGHT_LIMIT_PER_MINUTE = FUTURES_WEIGHT_LIMIT_PER_MINUTE
    _REST_BUDGET_CALLS_PER_MINUTE = FUTURES_BUDGET_CALLS_PER_MINUTE
    _REST_BUDGET_BURST_CALLS = FUTURES_BUDGET_BURST_CALLS
    # Owner decision 2026-12-30: no episode age/distance bound may abandon
    # recovery. _BACKFILL_EPISODE_MAX_SECONDS is kept only as a diagnostic
    # age marker name for older records; it gates nothing.
    _BACKFILL_EPISODE_MAX_SECONDS = 300.0
    _EVIDENCE_MISSING_PROOFS = 3  # venue-proven absences before declaring
    # A buffered live backlog larger than this flushes as collapsed
    # windows (same low/high/close + ordered-legs semantics as collapsed
    # REST pages) instead of tick-by-tick: tens of thousands of replay
    # ticks into the consumer queues saturate them and spawn fresh
    # saturation resyncs, so the flush itself could never catch the
    # live head.
    _BACKFILL_BUFFER_COLLAPSE_OVER = 1000
    # Fetch backpressure (live 2026-12-30 evening): recovery
    # delivery may not run more than this many agg ids ahead of
    # the consumer's evaluated frontier. Without it the transport
    # watermark raced ~1M ids ahead, replay parked unevaluated in
    # memory, and an hourly platform restart lost the parked
    # replay so the distance regressed by the whole fetched span
    # (BTC 908,929 -> 1,989,821) -- a catch-up longer than the
    # restart period could never land. Bounded ahead-of-frontier
    # delivery bounds parked memory and restart regression alike.
    _REPLAY_UNEVALUATED_MAX_IDS = 60_000
    # Backpressure stall bound (HOLD 19139): if the evaluated
    # frontier does not move at all for this long while delivery
    # waits at the bound, the frontier is stuck behind a failed
    # interval only a re-fetch can re-simulate -- and this fetch
    # is that re-fetch's only producer, so waiting longer is a
    # permanent deadlock. The wait then ends by rewinding the
    # watermark to the frontier and aborting into the paced
    # retry, which re-fetches from the failed interval. Any
    # frontier movement resets the clock: slow evaluation is
    # backpressure, not a stall.
    _REPLAY_FRONTIER_STALL_SECONDS = 30.0
    _BACKFILL_RETRY_SECONDS = 10.0       # min delay between failed backfill attempts per symbol
    _BACKFILL_MAX_FAILURES = 3           # then a cooldown, then a fresh retry budget
    _BACKFILL_EXHAUSTED_COOLDOWN = 60.0  # seconds before an exhausted symbol gets a new budget
    # No failure-count escalation (owner decision 2026-12-30): failed
    # attempts retry with cooldown cycles indefinitely while the symbol
    # stays degraded; other symbols keep evaluating. Only venue-proven
    # missing evidence declares a gap (see _EvidenceMissing).
    _MAX_RESYNC_BUFFER = 50_000          # overflow: drop buffer; the running attempt's next phase REST-fills the dropped span
    _REPLAY_SUBSCRIPTIONS_ON_CONNECT = True
    _WS_MAX_QUEUE = 10_000               # transport-level backpressure bound (synthetic sizing)
    _REQUEST_TIMEOUT = 8.0
    # Bounded wait for Binance's result reply when a caller requires
    # proven acceptance (wait_ack): long enough for a healthy socket,
    # short enough to fail a required handoff inside its own bound.
    _ACK_TIMEOUT = 4.0
    # An unacknowledged request older than this on a still-open socket
    # is treated as lost: the next update/sweep resends it instead of
    # leaving the symbol pending forever behind a half-dead socket.
    _ACK_STALE_SECONDS = 30.0
    # Connection setup bounds (2026-12-27 live outage: a socket that
    # opened but never finished setup, or a finally-emit queued
    # behind a full price queue, could park the listen loop with no
    # ceiling at all while /ready stayed green). Every stage of
    # bringing a socket up -- handshake, subscription-lock wait,
    # SUBSCRIBE send, plan-kline sync -- and the connection-lost
    # emit on the way down is explicitly bounded; a stage that
    # exceeds its bound fails the attempt and the reconnect backoff
    # below owns the retry. open/close timeouts are passed
    # explicitly instead of inheriting the library default silently.
    _WS_OPEN_TIMEOUT = 10.0
    _WS_CLOSE_TIMEOUT = 10.0
    _SETUP_TIMEOUT = 5.0
    _EMIT_TIMEOUT = 5.0
    # Reconnect backoff: first retry after the historical 5s, then
    # doubling to a 60s ceiling, with up to +25% jitter inside the
    # ceiling so the Futures and Spot loops do not retry in lockstep
    # against a dead egress. The consecutive-failure counter resets
    # once a socket completes setup and reaches recv: a drop after a
    # healthy connection is attempt 1 of a new episode, never a
    # continuation of an old one.
    _RECONNECT_BASE_SECONDS = 5.0
    _RECONNECT_MAX_SECONDS = 60.0

    def __init__(self, rest_get: Optional[Callable] = None):
        self.ws = None
        self.current_symbols: Set[str] = set()
        self.handler: Callable = None
        self._listen_task: Optional[asyncio.Task] = None
        self._running = False
        self._connected: bool = False
        self._subscription_lock = asyncio.Lock()
        # Desired symbols whose SUBSCRIBE Binance has not yet ACCEPTED
        # on the current socket (queued while disconnected, a send that
        # failed, sent but unacknowledged, or acknowledged with an
        # error), and removals likewise. A successful socket send alone
        # never clears pending: only Binance's own result reply for
        # that request id (or an eligible live aggTrade tick, below)
        # proves acceptance. update_subscriptions returns True only
        # when nothing is pending; anything pending keeps that result
        # False and is resent on the next update/sweep instead of
        # being forgotten.
        self._pending_subscribe: Set[str] = set()
        self._pending_unsubscribe: Set[str] = set()
        # Symbols for which a tick is NOT proof on this socket: the
        # symbol was removed while connected, so a tick buffered from
        # the earlier subscription can still arrive after a re-add --
        # even after Binance accepted the UNSUBSCRIBE -- and proves
        # nothing about the current intent. Only the current
        # SUBSCRIBE's own result reply clears such a symbol (which
        # also lifts the block); socket loss lifts it too, because a
        # fresh socket holds no earlier subscription a tick could be
        # stale from. A symbol never removed on this socket keeps the
        # tick proof: its tick cannot arrive unsubscribed.
        self._tick_proof_blocked: Set[str] = set()
        # In-flight aggTrade SUBSCRIBE/UNSUBSCRIBE requests by unique
        # request id: id -> (method, {symbol: intent_generation},
        # future[bool], sent_at). The id binds Binance's result reply
        # to the request it answers; the per-symbol intent generation
        # binds that proof to the CURRENT desired state: every
        # add/remove flip bumps the symbol's generation, so a late
        # reply to a superseded command can neither clear a newer
        # pending intent nor suppress sending it. Ids start far above
        # the PLAN kline ids (31+) so the two request families can
        # never be confused on the one socket.
        self._agg_requests: Dict[int, Any] = {}
        self._agg_request_id = 1_000_000
        self._agg_intent_gen: Dict[str, int] = {}
        # Symbols Binance accepted on the CURRENT socket; cleared on
        # disconnect, so a reconnect must re-prove every subscription.
        self._verified_subscribe: Set[str] = set()
        self._plan_kline_scopes = frozenset()
        self._plan_watch_symbols = frozenset()
        self._plan_kline_current = set()
        self._plan_kline_verified = set()
        self._plan_requests = {}
        self._plan_last_request = {}
        self._plan_next_send = 0.0
        self._plan_retry = None
        self._plan_request_id = 30

        # Per-symbol stream integrity state.
        self._last_agg_id: Dict[str, int] = {}
        # Durable watermark seed restored after a restart, per symbol:
        # the saved mark the consumer may keep claiming until its own
        # evaluated frontier passes it (HOLD 19065: the saved mark
        # must never exceed what was evaluated; the transport mark
        # above advances on queue acceptance alone).
        self._restored_watermarks: Dict[str, int] = {}
        # Agg interval starts currently inside _emit per symbol
        # (handler not yet returned: the payload is in no consumer
        # queue yet, so it is unevaluated by construction), counted
        # because emits for one symbol may overlap.
        self._emit_inflight: Dict[str, Dict[int, int]] = {}
        # Minimal durable seed per symbol (first emitted agg id - 1),
        # set at the first emission of an episode (HOLD 19073): a
        # tick accepted into the consumer queue but not yet routed
        # or evaluated still leaves a recovery point a crash can
        # replay from. Never advances; cleared on unsubscribe.
        self._seed_watermarks: Dict[str, int] = {}
        # Consumer evaluated-frontier provider (symbol, market) ->
        # int|None, wired by the alert service; recovery delivery
        # backpressures against it (see _REPLAY_UNEVALUATED_MAX_IDS).
        self._evaluated_frontier_provider = None
        # Recovery attempt generation per symbol (HOLD 19143):
        # every backfill attempt bumps it and stamps its
        # resync_start and replay payloads, so the consumer can
        # drop the previous attempt's parked copy of the span
        # this attempt re-fetches instead of stacking a duplicate
        # span per stall retry behind a slow worker.
        self._recovery_gen: Dict[str, int] = {}
        # Highest agg id EVER seen per symbol (emitted, buffered, or dropped):
        # resync_done may only be emitted once the watermark covers it.
        self._observed_head: Dict[str, int] = {}
        self._degraded: Set[str] = set()
        self._resync_buffers: Dict[str, List[dict]] = {}
        self._backfill_tasks: Set[asyncio.Task] = set()
        self._backfill_running: Set[str] = set()
        # Symbols whose backfill passed the success gate and is emitting
        # resync_done: that episode can no longer cover a new drop, so
        # request_resync must not accept on its behalf.
        self._backfill_finalizing: Set[str] = set()
        self._backfill_not_before: Dict[str, float] = {}
        self._backfill_failures: Dict[str, int] = {}
        # Failed attempts across ALL budgets of the current resync
        # episode (a cooldown or a reconnect grants a fresh per-budget
        # count, never a fresh episode): this is what the escalation
        # cap counts. Cleared on verified resync, on escalation, and
        # on unsubscribe.
        self._resync_total_failures: Dict[str, int] = {}
        self._retry_timers: Dict[str, Any] = {}
        # One coherent guard against the unsubscribe race: a per-symbol
        # sync generation, bumped whenever the symbol's sync state is
        # cleared (unsubscribe) or the client stops. A backfill task
        # and a retry timer capture the generation they were launched
        # under; every continuation after an await re-checks it, so a
        # REST call that completes (success OR failure) after removal
        # -- or after a remove/re-add that already started a fresh
        # episode -- can neither recreate counters/buffer/timer/
        # degraded state for an unwanted symbol nor clobber the new
        # episode's state. Removal also cancels the in-flight task
        # (the generation check covers a completion that raced the
        # cancellation) and tombstones the symbol until it is desired
        # again, so a stale tick buffered from the earlier
        # subscription cannot recreate watermark/observed-head state
        # or be emitted after "unsubscribed". A symbol never removed
        # is never tombstoned and its behaviour is unchanged.
        self._sync_gen: Dict[str, int] = {}
        self._removed_symbols: Set[str] = set()
        self._backfill_task_by_symbol: Dict[str, asyncio.Task] = {}
        self._gap_start_mono: Dict[str, float] = {}
        # Selective-recovery gap sink (evaluation only, owner-only):
        # injected via set_gap_sink; None (default) = no notification
        # and exactly the pre-existing feed behaviour.  The sink only
        # records the detected gap; it never alters degraded/backfill
        # state here and is never emitted to the tick handler.
        self._gap_sink = None
        self._gap_notified: Dict[str, tuple] = {}
        self._last_tick_ts: Dict[str, int] = {}
        self._gap_time_hint: Dict[str, tuple] = {}
        self._rejects: Dict[str, int] = {}
        self._recovery_price_rejects: Dict[str, int] = {}

        # Owner feed diagnosis (read-only snapshot via diagnostics()):
        # the failure LAYER must be nameable from /ops_status when host
        # logs are unavailable. Only the exception type, an HTTP/close
        # code, an allowlisted internal reason code and the wall time
        # are retained -- never the raw message, URL or any secret.
        self._diag_connected_at: Optional[datetime] = None
        self._diag_last_ws_error: Optional[Dict[str, Any]] = None
        self._diag_last_backfill: Optional[Dict[str, Any]] = None
        # Last gap declared unrecovered by escalation (symbol, market,
        # watermark, observed head, attempts, last failure type/time).
        # Retained for the process life, like the last backfill record:
        # it is the checkable record the constitution requires instead
        # of an invented recovery.
        self._diag_last_unrecovered_gap: Optional[Dict[str, Any]] = None
        self._diag_last_subscription_rejection: Optional[Dict[str, Any]] = None
        # Reconnect episode state: consecutive failed attempts (for
        # the backoff and the log/diagnosis counter) and the
        # monotonic start of the current disconnect episode. The
        # disconnect stamp is what lets readiness judge a proven
        # 60s outage instead of 60s since somebody happened to look:
        # it is set when an episode begins (construction/start, or a
        # socket loss), kept across failed retries of the same
        # episode, and cleared only when a socket completes setup
        # and reaches recv -- a handshake whose setup then hangs or
        # fails is still the same outage, and clearing the stamp
        # there would restart readiness's 60s confirmation on
        # every retry of a setup-failure loop, forever.
        self._reconnect_attempts: int = 0
        self._disconnected_since_mono: Optional[float] = time.monotonic()

        # Test hook: injectable REST getter async (symbol, from_id, limit) -> list[dict]
        self._rest_get = rest_get or self._http_get_agg_trades

    async def _acquire_rest_budget(
            self, max_wait: float | None = None) -> None:
        """Admit one aggTrades REST call under the venue budget.

        The budget is the ONE process-wide executor for this venue
        (aggtrades_budget.py), shared across symbols and with the
        non-WS aggTrades callers (timed Spot price, historical
        fetch_agg_trades) -- never a per-client bucket. With
        ``max_wait`` set, a longer queue refuses admission (nothing
        reserved, AggTradesBudgetWaitRefused) instead of parking the
        caller behind backfill paging: the window-expansion refetch
        is an exactness optimisation with an ordered-legs fallback,
        never a reason to stall a symbol worker or burn a token on
        a timeout cancellation."""
        admitted = await aggtrades_budget(self.MARKET).acquire(
            max_wait=max_wait)
        if not admitted:
            raise AggTradesBudgetWaitRefused(
                "aggTrades budget wait exceeds the caller bound")

    def __getattr__(self, name: str) -> Any:
        # The sync-guard state above is also lazily created for a
        # client constructed without __init__ (existing tests build
        # partial clients with __new__ and drive _parse_agg_trade /
        # _route_tick directly): a missing guard must mean "nothing
        # removed, generation zero", never an AttributeError on a
        # live tick path. Normal construction sets these in __init__
        # and never reaches here.
        if name == "_removed_symbols":
            value: Any = set()
        elif name in ("_sync_gen", "_backfill_task_by_symbol",
                      "_restored_watermarks", "_emit_inflight",
                      "_seed_watermarks", "_recovery_gen",
                      "_gap_notified", "_last_tick_ts", "_gap_time_hint"):
            value = {}
        elif name == "_gap_sink":
            value = None
        else:
            raise AttributeError(name)
        self.__dict__[name] = value
        return value

    # ─────────────────────────────────────────────────────────────
    # Lifecycle
    # ─────────────────────────────────────────────────────────────

    async def start(self, handler: Callable[[dict], Any]) -> None:
        """Start the persistent background listener."""
        self.handler = handler
        self._running = True
        if not self._connected:
            self._disconnected_since_mono = time.monotonic()
        self._listen_task = asyncio.create_task(self._listen_loop())
        log.info("BinanceWSClient: background listener started.")

    async def stop(self) -> None:
        """Stop the connection and cancel every task and timer this client owns."""
        self._running = False
        self._connected = False
        # Supersede every in-flight backfill before cancelling it: a
        # REST completion that races the cancellation must not mutate
        # sync state during or after stop.
        for key in list(self._backfill_running):
            self._sync_gen[key] = self._sync_gen.get(key, 0) + 1
        self._fail_agg_requests()
        for handle in self._retry_timers.values():
            try:
                handle.cancel()
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop_timer", _exc, level=logging.DEBUG)
        self._retry_timers.clear()
        tasks = [self._listen_task] if self._listen_task else []
        tasks.extend(self._backfill_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError as _exc:
                _log_swallowed(log, "ws_client:stop", _exc, level=logging.DEBUG)
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop", _exc, level=logging.DEBUG)
        self._listen_task = None
        self._backfill_tasks.clear()
        self._backfill_task_by_symbol.clear()
        self._backfill_running.clear()
        self.__dict__.setdefault("_backfill_finalizing", set()).clear()
        self._resync_buffers.clear()
        if self.ws:
            try:
                await self.ws.close()
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop_close", _exc, level=logging.WARNING)
            self.ws = None
        rest_client = getattr(self, "_rest_client", None)
        if rest_client is not None:
            self._rest_client = None
            try:
                await rest_client.aclose()
            except Exception as _exc:
                _log_swallowed(log, "ws_client:stop_rest", _exc, level=logging.DEBUG)
        log.info("BinanceWSClient: stopped.")

    def is_degraded(self, symbol: str) -> bool:
        return symbol.upper() in self._degraded

    # ─────────────────────────────────────────────────────────────
    # Owner feed diagnosis (type/code/time only, never raw text)
    # ─────────────────────────────────────────────────────────────

    # Internal backfill failures raised by this module carry fixed
    # messages; map them to stable reason codes so the owner face can
    # tell a continuity break from a REST transport failure without
    # ever echoing exception text.
    _BACKFILL_REASON_CODES = {
        "continuity": "CONTINUITY",
        "backfill page guard exceeded": "PAGE_GUARD",
        "evidence missing at venue": "EVIDENCE_MISSING",
        "invalid recovery sequence": "INVALID_SEQUENCE",
        "invalid recovery timestamp": "INVALID_TIMESTAMP",
        "unexpected aggTrades response shape": "UNEXPECTED_RESPONSE_SHAPE",
        "spot REST paused until Retry-After has passed": "REST_PAUSED_RETRY_AFTER",
    }

    @staticmethod
    def _error_facts(exc: BaseException) -> Dict[str, Any]:
        """Exception type + HTTP/close code only. The raw message may
        carry a URL or credential and is never retained."""
        facts: Dict[str, Any] = {"error_type": type(exc).__name__}
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        if type(status) is not int:
            status = getattr(exc, "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            facts["http_status"] = status
        close_code = getattr(exc, "code", None)
        if type(close_code) is int and 1000 <= close_code <= 4999:
            facts["close_code"] = close_code
        # Binance REST errors carry a venue code in the JSON body
        # (e.g. -1003 rate limit): name it beside the HTTP status so
        # a 429 layer is separable from host egress without raw text.
        try:
            body = response.json() if response is not None else None
        except Exception:
            body = None
        if isinstance(body, dict) and type(body.get("code")) is int:
            facts["venue_code"] = body["code"]
        return facts

    def _record_ws_error(self, exc: BaseException,
                         phase: Optional[str] = None) -> None:
        record = {**self._error_facts(exc),
                  "at": datetime.now(timezone.utc)}
        # Which stage of bringing/keeping the socket up failed: a
        # handshake timeout and a setup hang are different layers
        # and must not read as one unnamed drop. An unnamed stage is
        # recorded as unknown, never silently absent.
        record["phase"] = phase if phase in (
            "handshake", "subscribe", "recv") else "unknown"
        self._diag_last_ws_error = record

    @property
    def disconnected_since_mono(self) -> Optional[float]:
        """Monotonic start of the current disconnect episode, or
        None while a socket is up (setup completed). Readiness
        confirms blindness from this proven duration, not from when
        an observer first happened to look."""
        if getattr(self, "_connected", False):
            return None
        return getattr(self, "_disconnected_since_mono", None)

    @classmethod
    def _reconnect_delay(cls, attempt: int) -> float:
        """Backoff before retry ``attempt`` (1-based): 5s doubling
        to the 60s ceiling, +0-25% jitter inside the ceiling."""
        base = cls._RECONNECT_BASE_SECONDS * (2 ** max(0, attempt - 1))
        return min(cls._RECONNECT_MAX_SECONDS,
                   base * (1.0 + random.uniform(0.0, 0.25)))

    def _record_backfill_result(self, symbol: str, outcome: str,
                                exc: Optional[BaseException] = None) -> None:
        record: Dict[str, Any] = {
            "symbol": symbol, "outcome": outcome,
            "at": datetime.now(timezone.utc)}
        if exc is not None:
            record.update(self._error_facts(exc))
            reason = self._BACKFILL_REASON_CODES.get(str(exc))
            if isinstance(exc, _EvidenceMissing):
                # A single discontinuity is a continuity break; only the
                # repeated-proof declaration is EVIDENCE_MISSING.
                reason = "CONTINUITY"
            if reason is not None:
                record["reason_code"] = reason
        self._diag_last_backfill = record

    def diagnostics(self) -> Dict[str, Any]:
        """Read-only feed snapshot for the owner face: connection,
        subscription proof, degradation and the last WS/backfill
        outcome of THIS process. Plain copied data; no raw error
        text, URL or secret can appear in it."""
        def _copy(record):
            return dict(record) if isinstance(record, dict) else None

        return {
            "market": self.MARKET,
            "connected": bool(self.connected),
            "connected_at": getattr(self, "_diag_connected_at", None),
            "reconnect_attempts": int(
                getattr(self, "_reconnect_attempts", 0) or 0),
            "disconnected_seconds": (
                round(time.monotonic() - since, 1)
                if (since := self.disconnected_since_mono) is not None
                else None),
            "last_ws_error": _copy(getattr(self, "_diag_last_ws_error", None)),
            "desired_symbols": sorted(s.upper() for s in self.current_symbols),
            "verified_symbols": sorted(s.upper() for s in self._verified_subscribe),
            "pending_subscribe": sorted(s.upper() for s in self._pending_subscribe),
            "pending_unsubscribe": sorted(s.upper() for s in self._pending_unsubscribe),
            "degraded_symbols": sorted(self._degraded),
            "watermarks": {k: int(v) for k, v in sorted(self._last_agg_id.items())},
            "restored_watermarks": {
                k: int(v) for k, v in sorted(
                    getattr(self, "_restored_watermarks", {}).items())},
            "emit_inflight": {
                k: int(min(v)) for k, v in sorted(
                    getattr(self, "_emit_inflight", {}).items()) if v},
            "seed_watermarks": {
                k: int(v) for k, v in sorted(
                    getattr(self, "_seed_watermarks", {}).items())},
            "observed_heads": {k: int(v) for k, v in sorted(self._observed_head.items())},
            "backfill_running": sorted(self._backfill_running),
            "backfill_failures": dict(sorted(self._backfill_failures.items())),
            "resync_total_failures": dict(sorted(
                getattr(self, "_resync_total_failures", {}).items())),
            "last_backfill": _copy(getattr(self, "_diag_last_backfill", None)),
            "last_unrecovered_gap": _copy(
                getattr(self, "_diag_last_unrecovered_gap", None)),
            "last_subscription_rejection": _copy(
                getattr(self, "_diag_last_subscription_rejection", None)),
        }

    def request_resync(self, symbol: str, from_agg_id: int):
        """External gap report (e.g. a locally dropped tick): lower the
        watermark to just before the dropped id and resync from there.
        Never raises the watermark.

        Explicit acceptance, never inferred from the absence of an
        exception: "running" when an already-started cycle covers
        ``from_agg_id`` (its resync_start is already routed, its
        resync_done is the covering one), "launched"/"scheduled" when a
        fresh cycle will cover it (the caller keeps the drop pending
        until that cycle's resync_start is routed, so an older queued
        resync_done cannot lift degraded first), and False when no
        cycle covers it (removed symbol, no watermark, exhausted retry
        budget, or a finishing episode) — the caller keeps the drop
        pending and retries."""
        key = symbol.upper()
        if key in self._removed_symbols:
            return False  # unsubscribed: never recreate sync state for it
        current = self._last_agg_id.get(key)
        if current is None:
            return False
        if from_agg_id - 1 < current:
            self._last_agg_id[key] = from_agg_id - 1
        self._gap_start_mono.setdefault(key, time.monotonic())
        self._notify_gap(key, "local_drop")
        return self._start_resync(key)

    def restore_watermarks(self, watermarks, degraded=()) -> int:
        """Seed durable watermarks after a process restart.

        A symbol that was degraded (or whose watermark trails the live
        head) re-enters resync on its first tick instead of silently
        seeding from the post-restart price -- the restart must not
        erase an outage (owner decision 2026-12-30). Returns count."""
        restored = 0
        for symbol, watermark in (watermarks or {}).items():
            key = str(symbol).upper()
            if type(watermark) is not int or watermark < 0:
                continue
            if key in self._removed_symbols or key in self._last_agg_id:
                continue
            self._last_agg_id[key] = watermark
            self._restored_watermarks[key] = watermark
            self._seed_watermarks.pop(key, None)
            self._observed_head.setdefault(key, watermark)
            if key in {str(s).upper() for s in (degraded or ())}:
                self._degraded.add(key)
                self._resync_buffers.setdefault(key, [])
                self._gap_start_mono.setdefault(key, time.monotonic())
                self._notify_gap(key, "restart")
            restored += 1
        return restored

    # ─────────────────────────────────────────────────────────────
    # Subscriptions
    # ─────────────────────────────────────────────────────────────

    async def _send_json_control(self, ws, message) -> None:
        await ws.send(json.dumps(message))

    @property
    def connected(self) -> bool:
        """True only while a live socket is held; nothing is subscribed
        on a socket that does not exist, whatever the desired set says."""
        return self.ws is not None and self._connected

    async def _send_subscription(self, ws, method: str, symbols: Set[str], request_id: int) -> None:
        await self._send_json_control(ws, {
            "method": method,
            "params": [f"{symbol}@aggTrade" for symbol in sorted(symbols)],
            "id": request_id,
        })

    def _retire_agg_symbols(self, symbols: Set[str]) -> None:
        """Retire superseded requests for these symbols: drop each
        symbol from every older in-flight request, unregistering (and
        failing the waiter of) a request left with nothing current.
        A late reply to a retired request id is then unknown and
        ignored, and it can no longer suppress sending the current
        intent. The command itself was already sent on the socket;
        venue order on that one socket is what the newer command,
        sent after it, relies on."""
        for request_id, (_method, req_symbols, future, _sent_at) in \
                list(self._agg_requests.items()):
            stale = symbols & req_symbols.keys()
            if not stale:
                continue
            for symbol in stale:
                del req_symbols[symbol]
            if not req_symbols:
                del self._agg_requests[request_id]
                if not future.done():
                    future.set_result(False)

    async def _send_agg_request(self, ws, method: str, symbols: Set[str]):
        """Send one aggTrade SUBSCRIBE/UNSUBSCRIBE and register it for
        Binance's result reply under a unique request id, stamped with
        each symbol's current intent generation. Returns the future
        that reply resolves (True = accepted, False = error reply,
        superseded, or socket loss). Registration happens BEFORE the
        send so a fast reply can never arrive unbound; a failed send
        unregisters and raises, leaving the symbols pending."""
        self._retire_agg_symbols(set(symbols))
        self._agg_request_id += 1
        request_id = self._agg_request_id
        future = asyncio.get_running_loop().create_future()
        self._agg_requests[request_id] = (
            method,
            {symbol: self._agg_intent_gen.get(symbol, 0)
             for symbol in symbols},
            future, time.monotonic())
        try:
            await self._send_subscription(ws, method, symbols, request_id)
        except Exception:
            self._agg_requests.pop(request_id, None)
            future.cancel()
            raise
        return future

    def _unacked_symbols(self, method: str) -> Set[str]:
        # Only a fresh request for the symbol's CURRENT intent
        # generation suppresses a resend; a superseded request (older
        # generation, opposite intent) never does, and a stale
        # unacknowledged request is presumed lost and resent.
        symbols: Set[str] = set()
        now = time.monotonic()
        for req_method, req_symbols, _future, sent_at in \
                self._agg_requests.values():
            if (req_method == method
                    and now - sent_at < self._ACK_STALE_SECONDS):
                symbols |= {
                    symbol for symbol, gen in req_symbols.items()
                    if gen == self._agg_intent_gen.get(symbol, 0)}
        return symbols

    def _handle_agg_subscription_result(self, data) -> None:
        """Bind Binance's result reply to its aggTrade request by id.

        Acceptance is exactly the documented success shape
        (``{"result": null, "id": ...}`` with no error code), the same
        shape the PLAN kline path requires. Only then does pending
        clear -- and only for symbols whose intent generation this
        request still carries and whose current desired state matches
        the method: a late reply to a superseded command proves
        nothing about the newer intent. An error reply leaves (or
        restores) the symbols pending for the next update/sweep to
        resend and resolves the waiter False -- a rejected
        subscription is never reported as subscribed."""
        request = self._agg_requests.pop(data["id"], None)
        if request is None:
            return  # retired/superseded request: its reply proves nothing
        method, req_symbols, future, _sent_at = request
        symbols = {
            symbol for symbol, gen in req_symbols.items()
            if gen == self._agg_intent_gen.get(symbol, 0)
            and (symbol in self.current_symbols) == (method == "SUBSCRIBE")}
        accepted = "result" in data and data["result"] is None and "code" not in data
        if accepted:
            if method == "SUBSCRIBE":
                self._pending_subscribe -= symbols
                self._verified_subscribe |= symbols
                # The current intent is proven by its own reply; a
                # later tick is again unambiguous for these symbols.
                self._tick_proof_blocked -= symbols
            else:
                self._pending_unsubscribe -= symbols
                self._verified_subscribe -= symbols
        else:
            log.warning("BinanceWSClient: %s rejected by venue (code=%s); "
                        "symbols stay pending for retry.",
                        method, data.get("code"))
            venue_code = data.get("code")
            self._diag_last_subscription_rejection = {
                "method": method,
                "symbols": sorted(s.upper() for s in symbols),
                "venue_code": venue_code if type(venue_code) is int else None,
                "at": datetime.now(timezone.utc),
            }
            if method == "SUBSCRIBE":
                self._verified_subscribe -= symbols
                # A tick may already have cleared pending for this
                # generation; the venue's rejection of the current
                # command re-pends it instead of leaving a claimed
                # subscription the venue refused.
                self._pending_subscribe |= symbols
            else:
                self._pending_unsubscribe |= symbols
        if not future.done():
            future.set_result(accepted and bool(symbols))

    def _mark_symbol_accepted(self, symbol_lower: str) -> None:
        """A live aggTrade tick for a pending symbol is itself proof
        Binance accepted its subscription (ticks do not arrive
        unsubscribed), covering a lost/delayed result reply -- but
        only when the tick is bound to the current intent: a symbol
        removed on this socket and re-added may still receive ticks
        buffered from its earlier subscription, even after the
        UNSUBSCRIBE was accepted, so its tick proves nothing and only
        the current SUBSCRIBE's reply can clear it."""
        if (symbol_lower not in self._pending_subscribe
                or symbol_lower not in self.current_symbols
                or symbol_lower in self._tick_proof_blocked):
            return
        self._pending_subscribe.discard(symbol_lower)
        self._verified_subscribe.add(symbol_lower)
        for method, req_symbols, future, _sent_at in list(
                self._agg_requests.values()):
            if (method == "SUBSCRIBE" and symbol_lower in req_symbols
                    and all(gen == self._agg_intent_gen.get(symbol, 0)
                            for symbol, gen in req_symbols.items())
                    and not (req_symbols.keys() & self._pending_subscribe)
                    and not future.done()):
                future.set_result(True)

    def _fail_agg_requests(self) -> None:
        """Socket lost/stopped: every unacknowledged request fails, so
        no waiter can claim acceptance from a dead socket."""
        requests = list(self._agg_requests.values())
        self._agg_requests.clear()
        self._verified_subscribe.clear()
        # The dead socket's buffered ticks die with it; on the next
        # socket a tick can only come from a subscription accepted
        # there, so tick proof is eligible again.
        self._tick_proof_blocked.clear()
        for _method, _symbols, future, _sent_at in requests:
            if not future.done():
                future.set_result(False)

    async def update_plan_kline_scopes(self, scopes, *, watched_symbols=None) -> None:
        desired = frozenset((symbol.lower(), interval) for symbol, interval in scopes)
        watched = frozenset(symbol.lower() for symbol in watched_symbols) if watched_symbols is not None else frozenset(
            symbol for symbol, _ in desired)
        if (len(watched) > 4 or len(desired) > 4
                or any(symbol not in watched or interval not in _PLAN_INTERVAL_MS for symbol, interval in desired)):
            raise ValueError('PLAN kline request exceeds the bounded venue scope')
        async with self._subscription_lock:
            self._plan_kline_scopes = desired
            self._plan_watch_symbols = watched
            if self.ws is not None and self._connected:
                await self._sync_plan_kline(self.ws)

    async def _sync_plan_kline(self, ws, *, fresh: bool = False) -> None:
        if fresh:
            self._plan_kline_current.clear()
            self._plan_kline_verified.clear()
            self._plan_requests.clear()
            self._plan_last_request.clear()
            self._plan_next_send = 0.0
        wanted = {(symbol, interval) for symbol, interval in self._plan_kline_scopes if symbol in self.current_symbols}
        for add, delta in ((False, self._plan_kline_current - wanted), (True, wanted - self._plan_kline_current)):
            if not delta:
                continue
            if len(self._plan_requests) >= 8:
                await self._mark_plan_socket_lost(delta)
                return  # No unbounded unacknowledged requests.
            now = time.monotonic()
            if now < self._plan_next_send:
                if self._plan_retry is None:
                    self._plan_retry = asyncio.get_running_loop().call_later(
                        self._plan_next_send - now, lambda: asyncio.create_task(self._retry_plan_sync(ws)))
                return
            self._plan_next_send = now + self._PLAN_REQUEST_SPACING
            self._plan_request_id += 1
            req_id = self._plan_request_id
            self._plan_requests[req_id] = add, delta
            self._plan_last_request.update((key, req_id) for key in delta)
            self._plan_kline_verified.difference_update(delta)
            self._plan_kline_current = self._plan_kline_current | delta if add else self._plan_kline_current - delta
            try:
                await self._send_json_control(ws, {"method": "SUBSCRIBE" if add else "UNSUBSCRIBE",
                                                  "params": [f"{symbol}@kline_{interval}" for symbol, interval in sorted(delta)],
                                                  "id": req_id})
            except Exception as exc:
                self._plan_requests.pop(req_id, None)
                self._plan_kline_current = self._plan_kline_current - delta if add else self._plan_kline_current | delta
                log.warning("PLAN kline sync failed (%s)", type(exc).__name__)
                await self._mark_plan_socket_lost(delta)
                return
            finally:
                if self.MARKET == 'Spot':
                    self._plan_next_send = time.monotonic() + self._PLAN_REQUEST_SPACING

    async def _retry_plan_sync(self, ws):
        self._plan_retry = None
        async with self._subscription_lock:
            if ws is self.ws and self._connected:
                await self._sync_plan_kline(ws)

    async def _mark_plan_socket_lost(self, scopes):
        for symbol in {symbol for symbol, _ in scopes}:
            await self._emit({"control": "plan_connection_lost", "symbol": symbol.upper(), "market": self.MARKET})

    async def _handle_plan_subscription_result(self, data):
        add, delta = self._plan_requests.pop(data['id'])
        delta = {key for key in delta if self._plan_last_request.get(key) == data['id']}
        for key in delta:
            self._plan_last_request.pop(key)
        if 'result' in data and data['result'] is None and 'code' not in data:
            if add:
                self._plan_kline_verified.update(delta & self._plan_kline_current)
            return
        self._plan_kline_verified.difference_update(delta)
        await self._mark_plan_socket_lost(delta)

    async def update_subscriptions(self, new_symbols_list: List[str],
                                   *, wait_ack: bool = False) -> bool:
        """Diff and apply live SUBSCRIBE/UNSUBSCRIBE without reconnecting.

        Returns True only when the socket is connected and Binance has
        ACCEPTED every desired symbol's SUBSCRIBE (and every removal's
        UNSUBSCRIBE) on this socket: its result reply for that request
        id arrived, or an eligible live aggTrade tick proved the
        subscription (never for a symbol removed and re-added on this
        socket, whose tick may be buffered from the earlier
        subscription; only its current reply proves it).
        A successful socket send alone is NOT acceptance and never
        returns True by itself. With ``wait_ack`` the call awaits that
        proof (bounded by _ACK_TIMEOUT) -- the required-handoff path;
        without it the call returns immediately, False while acceptance
        is still outstanding, and the pending symbols are resent by
        the next update/sweep if Binance rejects or never answers.
        Queued-while-disconnected and failed sends likewise return
        False and stay pending.
        """
        new_symbols = {s.lower() for s in new_symbols_list}
        async with self._subscription_lock:
            previous = self.current_symbols
            removed = previous - new_symbols
            # Every intent flip bumps the symbol's generation and
            # retires its superseded in-flight requests, so neither
            # their late replies nor their send-suppression can bind
            # the new intent: remove-then-quickly-re-add sends a fresh
            # SUBSCRIBE, and only that command's reply proves it --
            # a tick after the removal may be buffered from the
            # earlier subscription on this socket, so tick proof is
            # blocked for removed symbols until that reply (or socket
            # loss) -- never a stale tick clearing the new intent
            # while the last accepted command is the UNSUBSCRIBE.
            flipped = removed | (new_symbols - previous)
            for sym in flipped:
                self._agg_intent_gen[sym] = \
                    self._agg_intent_gen.get(sym, 0) + 1
            if flipped:
                self._retire_agg_symbols(flipped)
            for sym in new_symbols - previous:
                # Desired again: ticks and resyncs for it are live
                # behaviour from this moment, not stale leftovers.
                self._removed_symbols.discard(sym.upper())
            for sym in removed:
                if self.connected:
                    self._tick_proof_blocked.add(sym)
                self._verified_subscribe.discard(sym)
                self._clear_symbol_state(sym)
                await self._emit({"control": "unsubscribed", "symbol": sym.upper()})
            self.current_symbols = new_symbols
            self._pending_subscribe = (
                (self._pending_subscribe | (new_symbols - previous))
                & new_symbols)
            self._pending_unsubscribe = (
                (self._pending_unsubscribe | removed) - new_symbols)

            ws = self.ws
            if ws is None or not self._connected:
                # Nothing is subscribed on a socket that does not exist:
                # every desired symbol is pending until the connect
                # replay (or a later update) actually sends it.
                self._pending_subscribe = set(new_symbols)
                self._pending_unsubscribe.clear()
                log.debug("BinanceWSClient: not connected yet — queued %d symbols.", len(new_symbols))
                return False

            # Symbols already sent and awaiting Binance's reply are not
            # resent (duplicate controls would burn the Spot JSON
            # budget); they stay pending until that reply -- or an
            # eligible live tick -- proves acceptance, or an error
            # reply frees them for the next update/sweep to resend.
            to_add = self._pending_subscribe - self._unacked_symbols("SUBSCRIBE")
            to_remove = (self._pending_unsubscribe
                         - self._unacked_symbols("UNSUBSCRIBE"))
            for method, symbols in (("SUBSCRIBE", to_add),
                                    ("UNSUBSCRIBE", to_remove)):
                if symbols:
                    try:
                        await self._send_agg_request(ws, method, symbols)
                    except Exception as exc:
                        self._record_ws_error(exc, phase="subscribe")
                        log.warning("%s send failed (%s)", method, type(exc).__name__)
            await self._sync_plan_kline(ws)
            if wait_ack and (self._pending_subscribe
                             or self._pending_unsubscribe):
                # Await Binance's own reply for every request covering
                # still-pending symbols. The listen loop resolves these
                # futures without needing this lock, so holding it here
                # cannot deadlock acceptance; a timeout or an error
                # reply leaves pending set and returns False below.
                pending = self._pending_subscribe | self._pending_unsubscribe
                futures = [
                    future for _method, req_symbols, future, _sent_at
                    in self._agg_requests.values()
                    if any(symbol in pending
                           and gen == self._agg_intent_gen.get(symbol, 0)
                           for symbol, gen in req_symbols.items())]
                if futures:
                    await asyncio.wait(futures, timeout=self._ACK_TIMEOUT)
            return bool(self.connected and not self._pending_subscribe
                        and not self._pending_unsubscribe)

    def _clear_symbol_state(self, symbol_lower: str) -> None:
        key = symbol_lower.upper()
        # Supersede the whole sync episode first: any backfill or
        # retry timer launched under the old generation becomes a
        # no-op whenever it next runs, and the tombstone stops a
        # stale tick or a fresh resync recreating state until the
        # symbol is desired again.
        self._sync_gen[key] = self._sync_gen.get(key, 0) + 1
        self._removed_symbols.add(key)
        self._last_agg_id.pop(key, None)
        self._restored_watermarks.pop(key, None)
        self._seed_watermarks.pop(key, None)
        self._observed_head.pop(key, None)
        self._degraded.discard(key)
        self._resync_buffers.pop(key, None)
        self._backfill_not_before.pop(key, None)
        self._backfill_failures.pop(key, None)
        self._resync_total_failures.pop(key, None)
        self._gap_start_mono.pop(key, None)
        self._gap_notified.pop(key, None)
        self._gap_time_hint.pop(key, None)
        self._last_tick_ts.pop(key, None)
        self._rejects.pop(key, None)
        self._recovery_price_rejects.pop(key, None)
        handle = self._retry_timers.pop(key, None)
        if handle is not None:
            try:
                handle.cancel()
            except Exception as _exc:
                _log_swallowed(log, "ws_client:clear_timer", _exc, level=logging.DEBUG)
        # Cancel the in-flight backfill itself, not only its timer:
        # left running, its late REST failure would recreate the
        # counters/buffer/timer just cleared above (and a late success
        # could emit replay/resync_done for an unwanted symbol). The
        # generation bump above makes any completion that races this
        # cancellation harmless; clearing the running flag here lets a
        # quick re-add launch its own backfill immediately, and the
        # old task's finally must not clear that new episode's flag
        # (it only clears state it still owns).
        self._backfill_running.discard(key)
        self.__dict__.setdefault("_backfill_finalizing", set()).discard(key)
        task = self._backfill_task_by_symbol.pop(key, None)
        if task is not None and not task.done():
            task.cancel()

    # ─────────────────────────────────────────────────────────────
    # Main loop
    # ─────────────────────────────────────────────────────────────

    async def _listen_loop(self) -> None:
        """Persistent listen loop with automatic reconnect and gap backfill."""
        while self._running:
            # Failure phase of THIS attempt, named in the log and the
            # diagnosis record: handshake (socket never opened),
            # subscribe (opened, setup did not complete), recv (was
            # live). Without it a setup hang and a dead egress read
            # as the same unnamed drop.
            phase = "handshake"
            delay = self._RECONNECT_BASE_SECONDS
            try:
                log.info("BinanceWSClient: connecting to Binance UM Futures WS...")
                async with websockets.connect(
                    self.BASE,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=self._WS_OPEN_TIMEOUT,
                    close_timeout=self._WS_CLOSE_TIMEOUT,
                    max_queue=self._WS_MAX_QUEUE,
                ) as ws:
                    # Handshake completed: connected_at means the
                    # socket opened, not that setup later finished --
                    # stamping it after setup hid exactly the stage
                    # that hung in the 2026-12-27 outage. The
                    # disconnect episode does NOT end here: it ends
                    # when setup completes below, so a setup-failure
                    # retry loop keeps its original proven start.
                    self._diag_connected_at = datetime.now(timezone.utc)
                    phase = "subscribe"

                    async def _setup() -> None:
                        async with self._subscription_lock:
                            # A fresh socket has no subscriptions, regardless of the
                            # desired set kept across reconnects for gap recovery.
                            replay = self.current_symbols if self._REPLAY_SUBSCRIPTIONS_ON_CONNECT else (
                                self.current_symbols & self._plan_watch_symbols)
                            if replay:
                                # Pending clears only when Binance's result
                                # reply (or a live tick) proves acceptance
                                # on this fresh socket -- not on the send.
                                self._pending_subscribe |= replay
                                await self._send_agg_request(ws, "SUBSCRIBE", replay)
                            self._pending_unsubscribe.clear()
                            await self._sync_plan_kline(ws, fresh=True)
                            self.ws = ws
                            self._connected = True

                    # One ceiling over the whole setup window: the
                    # subscription-lock wait, the SUBSCRIBE send and
                    # the plan-kline sync each used to be able to
                    # park this loop forever on a half-dead socket.
                    await asyncio.wait_for(
                        _setup(), timeout=self._SETUP_TIMEOUT)
                    phase = "recv"
                    # Setup completed on a live socket: the failure
                    # episode is over, so a later drop is attempt 1
                    # of a new episode with the base delay, and the
                    # disconnect stamp clears here -- not at the
                    # handshake, which a failing setup would abuse
                    # to restart the outage clock every retry.
                    self._reconnect_attempts = 0
                    self._disconnected_since_mono = None
                    log.info("BinanceWSClient: connected (UM Futures aggTrade).")

                    # Reconnect: any symbol with a known watermark has a gap
                    # window starting at the disconnect. Failure budget resets:
                    # a reconnect is a fresh chance to recover.
                    for sym in list(self.current_symbols):
                        key = sym.upper()
                        if key in self._last_agg_id:
                            self._backfill_failures.pop(key, None)
                            self._gap_start_mono.setdefault(key, time.monotonic())
                            self._gap_time_hint.setdefault(
                                key, (self._last_tick_ts.get(key), None))
                            self._notify_gap(key, "disconnect")
                            self._start_resync(key)

                    while self._running:
                        try:
                            message = await ws.recv()
                        except websockets.exceptions.ConnectionClosed:
                            raise  # handled by the outer except

                        try:
                            data = json.loads(message)
                        except (json.JSONDecodeError, TypeError) as _exc:
                            _log_swallowed(log, "ws_client:parse", _exc, level=logging.DEBUG)
                            continue

                        if not isinstance(data, dict):
                            continue
                        if type(data.get("id")) is int and data["id"] in self._plan_requests:
                            await self._handle_plan_subscription_result(data)
                            continue
                        if type(data.get("id")) is int and data["id"] in self._agg_requests:
                            # Binance's reply to an aggTrade SUBSCRIBE/
                            # UNSUBSCRIBE, bound to its request by id:
                            # this -- not the send -- proves acceptance.
                            self._handle_agg_subscription_result(data)
                            continue
                        if "result" in data and "id" in data:
                            continue  # stale/unknown confirmation

                        kline = parse_binance_final_kline(data, self.MARKET)
                        if kline is not None:
                            if ((kline.symbol.lower(), kline.interval) in self._plan_kline_verified
                                    and (kline.symbol.lower(), kline.interval) in self._plan_kline_scopes
                                    and kline.symbol.lower() in self.current_symbols):
                                await self._emit({"symbol": kline.symbol, "market": self.MARKET, "plan_kline": kline})
                            continue
                        body = data.get("data", {})
                        if isinstance(body, dict) and body.get("e") == "kline":
                            continue  # Valid or not, a candle is never an aggregate trade.
                        tick = self._parse_agg_trade(body)
                        if tick is None:
                            continue
                        # A live tick on this socket proves Binance
                        # accepted the symbol's subscription even if
                        # its result reply was lost or delayed --
                        # unless the symbol was removed and re-added
                        # on this socket, when the tick may be stale
                        # from the earlier subscription (see
                        # _mark_symbol_accepted).
                        self._mark_symbol_accepted(tick["symbol"].lower())
                        if (data.get("stream") == f"{tick['symbol'].lower()}@aggTrade"
                                and body.get("s") == tick["symbol"] and isinstance(body.get("p"), str)
                                and type(body.get("a")) is int and type(body.get("T")) is int):
                            tick["plan_price"] = body["p"]
                            if type(body.get("f")) is int and type(body.get("l")) is int:
                                tick["plan_first_trade_id"], tick["plan_last_trade_id"] = body["f"], body["l"]
                        await self._route_tick(tick)

            except websockets.exceptions.ConnectionClosed as e:
                self._reconnect_attempts += 1
                delay = self._reconnect_delay(self._reconnect_attempts)
                self._record_ws_error(e, phase=phase)
                close_code = self._error_facts(e).get("close_code")
                log.warning(
                    "BinanceWSClient: connection dropped (%s, phase=%s, "
                    "close_code=%s, attempt=%d). Reconnecting in %.1fs...",
                    type(e).__name__, phase, close_code,
                    self._reconnect_attempts, delay)
            except asyncio.CancelledError:
                log.info("BinanceWSClient: listen loop cancelled.")
                break
            except Exception as e:
                self._reconnect_attempts += 1
                delay = self._reconnect_delay(self._reconnect_attempts)
                self._record_ws_error(e, phase=phase)
                close_code = self._error_facts(e).get("close_code")
                log.error(
                    "BinanceWSClient: unexpected error (%s, phase=%s, "
                    "close_code=%s, attempt=%d). Restarting in %.1fs...",
                    type(e).__name__, phase, close_code,
                    self._reconnect_attempts, delay)
            finally:
                self._connected = False
                self.ws = None
                if getattr(self, "_disconnected_since_mono", None) is None:
                    # A socket that was up is now down: the disconnect
                    # episode starts at this loss. Failed retries of
                    # the same episode keep the original stamp (only
                    # completed setup clears it), so the proven
                    # outage duration only grows until a socket
                    # actually completes setup again.
                    self._disconnected_since_mono = time.monotonic()
                # The dead socket held every subscription: all desired
                # symbols are pending again until a replay re-proves
                # acceptance on the next socket, and every waiter on
                # the dead socket's replies fails instead of hanging.
                self._fail_agg_requests()
                self._pending_subscribe = set(self.current_symbols)
                self._pending_unsubscribe.clear()
                watched_plan_symbols = self._plan_watch_symbols & self.current_symbols
                self._plan_kline_current.clear()
                self._plan_kline_verified.clear()
                self._plan_requests.clear()
                self._plan_last_request.clear()
                if self._plan_retry is not None:
                    self._plan_retry.cancel()
                    self._plan_retry = None
                # One ceiling over ALL the notices, not per symbol:
                # this emit queues behind the price queue, and a
                # full queue must not park the reconnect loop in its
                # own finally for symbols x timeout. A timed-out or
                # skipped notice is logged, never silently
                # swallowed, and the next socket's plan sync
                # re-proves state.
                emit_deadline = time.monotonic() + self._EMIT_TIMEOUT
                for symbol in watched_plan_symbols:
                    remaining = emit_deadline - time.monotonic()
                    if remaining <= 0:
                        log.warning(
                            "BinanceWSClient: plan_connection_lost emit "
                            "for %s skipped past the %.1fs ceiling; "
                            "continuing reconnect.",
                            symbol.upper(), self._EMIT_TIMEOUT)
                        continue
                    try:
                        await asyncio.wait_for(
                            self._emit({"control": "plan_connection_lost",
                                        "symbol": symbol.upper(),
                                        "market": self.MARKET}),
                            timeout=remaining)
                    except (asyncio.TimeoutError, TimeoutError):
                        log.warning(
                            "BinanceWSClient: plan_connection_lost emit "
                            "for %s exceeded %.1fs; continuing reconnect.",
                            symbol.upper(), self._EMIT_TIMEOUT)
                # The gap starts at disconnect time for every subscribed symbol
                # with a watermark; triggers created after this moment are
                # outside the replay horizon.
                now = time.monotonic()
                for sym in self.current_symbols:
                    key = sym.upper()
                    if key in self._last_agg_id:
                        self._gap_start_mono.setdefault(key, now)

            if self._running:
                await asyncio.sleep(delay)

    # ─────────────────────────────────────────────────────────────
    # Parsing (aggTrade)
    # ─────────────────────────────────────────────────────────────

    def _parse_agg_trade(self, payload: dict) -> Optional[dict]:
        """
        Validate an aggTrade payload. Required: e == "aggTrade", s, p, T, a.
        `st` and other extension fields are tolerated but never required.
        Rejects are counted per symbol and logged once per symbol.
        Returns a normalized tick dict or None.
        """
        if not isinstance(payload, dict):
            return None
        symbol = str(payload.get("s") or "").upper()
        if symbol in self._removed_symbols:
            return None  # stale tick for an unsubscribed symbol: count nothing
        reason = None
        if payload.get("e") != "aggTrade":
            reason = "event_type"
        elif not symbol:
            reason = "symbol"
        elif payload.get("a") is None or payload.get("T") is None:
            reason = "id_or_time"
        else:
            try:
                price = _positive_agg_trade_price(payload.get("p"))
                return {
                    "symbol": symbol,
                    "price": price,
                    "venue_ts": int(payload["T"]),
                    "agg_id": int(payload["a"]),
                }
            except (TypeError, ValueError, OverflowError):
                reason = "price"
        count = self._rejects.get(symbol or "?", 0) + 1
        self._rejects[symbol or "?"] = count
        if count == 1:
            log.warning(
                "BinanceWSClient: rejecting malformed aggTrade payloads for %s (reason=%s). Further rejects counted silently.",
                symbol or "?", reason,
            )
        return None

    # ─────────────────────────────────────────────────────────────
    # Integrity routing: dedupe, gap detection, resync
    # ─────────────────────────────────────────────────────────────

    def _buffer_tick(self, symbol: str, tick: dict) -> None:
        if symbol in self._removed_symbols:
            return  # never recreate a resync buffer for an unwanted symbol
        buffer = self._resync_buffers.setdefault(symbol, [])
        if len(buffer) >= self._MAX_RESYNC_BUFFER:
            # Overflow: drop the buffer and stay degraded. This never loses
            # data silently: the watermark is untouched, later ticks start
            # a fresh buffer past the dropped span, and the running
            # attempt's next phase pages REST up to that buffer start
            # (2026-12-31: treating the span as a continuity failure made
            # every long catch-up fail and cool down while the head ran).
            self._resync_buffers[symbol] = []
            log.warning(
                "BinanceWSClient: resync buffer overflow for %s; buffer dropped, dropped span REST-filled by the running attempt.",
                symbol,
            )
            return
        buffer.append(tick)

    async def _route_tick(self, tick: dict) -> None:
        symbol = tick["symbol"]
        if symbol in self._removed_symbols:
            # Buffered from the earlier subscription on this socket:
            # it must not recreate watermark/observed-head state, be
            # buffered, or be emitted after "unsubscribed".
            return
        head = self._observed_head.get(symbol, 0)
        if tick["agg_id"] > head:
            self._observed_head[symbol] = tick["agg_id"]
        if symbol in self._resync_buffers:
            self._buffer_tick(symbol, tick)
            if (symbol not in self._backfill_running
                    and symbol not in self._retry_timers):
                # Restored-after-restart episode (or a dropped buffer):
                # buffering alone would strand the symbol forever.
                self._start_resync(symbol)
            return
        last = self._last_agg_id.get(symbol)
        agg_id = tick["agg_id"]
        if last is not None:
            if agg_id <= last:
                return  # duplicate or out-of-order: dropped, never evaluated twice
            if agg_id > last + 1:
                # Live-stream gap while connected: buffer this tick and resync
                # from last+1. The gap starts now.
                self._gap_start_mono.setdefault(symbol, time.monotonic())
                self._gap_time_hint[symbol] = (
                    self._last_tick_ts.get(symbol), tick.get("venue_ts"))
                self._notify_gap(symbol, "id_jump")
                self._start_resync(symbol)
                self._buffer_tick(symbol, tick)
                return
        self._last_agg_id[symbol] = agg_id
        if type(tick.get("venue_ts")) is int:
            self._last_tick_ts[symbol] = tick["venue_ts"]
        out = {"symbol": symbol, "price": tick["price"], "venue_ts": tick["venue_ts"],
               "agg_id": agg_id, "replay": False}
        for key in ("plan_price", "plan_first_trade_id", "plan_last_trade_id"):
            if key in tick:
                out[key] = tick[key]  # Preserve venue price precision and the individual ID interval.
        await self._emit(out)

    def _start_resync(self, symbol: str):
        """Enter resync state for a symbol and launch one bounded backfill
        task. Returns "running"/"launched"/"scheduled" when a cycle
        covering the current watermark is in flight, newly launched, or
        timer-scheduled; False when none is (removed symbol, exhausted
        retry budget, or a finishing episode)."""
        if symbol in self._removed_symbols:
            return False  # unwanted symbol: no buffer, degraded flag, timer or task
        if symbol in self._backfill_running:
            # A backfill task is already in flight. It covers the current
            # watermark: delivery is chain-checked against it and the
            # success gate requires it to reach the observed head, so a
            # watermark lowered mid-flight forces a continuity failure
            # and a retry cycle from the lowered point instead of a
            # silent pass. The one exception is a finishing episode
            # (buffer already popped after resync_done): it cannot cover
            # a new drop, and recreating its buffer here would strand
            # live ticks with no task to flush them — report no coverage
            # and let the caller's retry (or the id chain on the next
            # live tick) start a fresh cycle. The same applies after
            # the success gate, while resync_done is still being
            # emitted (finalizing): the gate was judged on the old
            # watermark, so a drop lowering it now is outside this
            # episode and must stay pending for a fresh cycle.
            if (symbol in self._resync_buffers
                    and symbol not in self.__dict__.setdefault("_backfill_finalizing", set())):
                return "running"
            return False
        self._resync_buffers.setdefault(symbol, [])
        if self._backfill_failures.get(symbol, 0) >= self._BACKFILL_MAX_FAILURES:
            # Bounded recovery: retries exhausted; the symbol stays degraded
            # (and /ready stays red) until a reconnect re-attempts.
            return False
        now = time.monotonic()
        delay = self._backfill_not_before.get(symbol, 0.0) - now
        if delay > 0:
            # Backoff after a failed attempt; at most ONE pending retry timer
            # per symbol; ticks keep buffering until it fires. The
            # scheduled cycle covers the current watermark.
            if symbol not in self._retry_timers:
                self._retry_timers[symbol] = asyncio.get_running_loop().call_later(
                    delay, self._retry_backfill, symbol,
                    self._sync_gen.get(symbol, 0),
                )
            return "scheduled"
        if symbol not in self._degraded:
            self._degraded.add(symbol)
            log.warning("BinanceWSClient: %s degraded — gap detected, starting backfill.", symbol)
        self._launch_backfill(symbol)
        return "launched"

    def force_resync_from(self, symbol: str, agg_id: int) -> bool:
        """Rewind the transport cursor to a consumer's retained tail and
        backfill from there (the consumer rejected a later aggregate the
        transport had already emitted). Bounded by the same retry budget.

        True only when a covering resync cycle actually started
        (launched/scheduled/running): the caller spends one of its
        bounded recovery attempts on this answer, so a refused start
        must never report acceptance. Every refusal is decided before
        the cursor moves — rewinding first and then refusing would
        leave the cursor at the tail, and every later retry from that
        same tail would refuse on ``agg_id >= last`` forever."""
        symbol = symbol.upper()
        if symbol in self._removed_symbols:
            return False
        last = self._last_agg_id.get(symbol)
        if last is None or type(agg_id) is not int or agg_id >= last:
            return False
        if symbol in self._backfill_running or symbol in self._resync_buffers:
            return False
        if self._backfill_failures.get(symbol, 0) >= self._BACKFILL_MAX_FAILURES:
            return False
        self._last_agg_id[symbol] = agg_id
        self._gap_start_mono.setdefault(symbol, time.monotonic())
        self._notify_gap(symbol, "local_drop")
        return self._start_resync(symbol) in ('launched', 'scheduled', 'running')

    def _retry_backfill(self, symbol: str, gen: Optional[int] = None) -> None:
        """Timer callback: the backoff window elapsed; start the retry."""
        if gen is not None and gen != self._sync_gen.get(symbol, 0):
            return  # superseded episode: touch nothing of the current one
        self._retry_timers.pop(symbol, None)
        self._backfill_not_before.pop(symbol, None)
        # stop() cancels every pending timer, so a fired timer is always live.
        if symbol in self._resync_buffers:
            self._start_resync(symbol)

    def _retry_exhausted(self, symbol: str, gen: Optional[int] = None) -> None:
        """Cooldown elapsed after the retry budget ran out: grant a fresh budget."""
        if gen is not None and gen != self._sync_gen.get(symbol, 0):
            return  # superseded episode: touch nothing of the current one
        self._retry_timers.pop(symbol, None)
        if symbol not in self._degraded or symbol not in self._last_agg_id:
            return  # recovered or unsubscribed meanwhile
        self._backfill_failures.pop(symbol, None)
        self._backfill_not_before.pop(symbol, None)
        self._start_resync(symbol)

    async def _escalate_unrecovered_gap(self, symbol: str, exc: BaseException,
                                        total_failures: int,
                                        gen: Optional[int] = None) -> None:
        """Declare this episode's gap unrecovered and resume live-only.

        The record names the symbol, market, the covered watermark, the
        newest live agg id actually seen, the failed-attempt count, the
        time and the last failure's type/code -- never raw error text.
        The watermark resets to that observed head; buffered in-gap
        ticks were already dropped by the failure path and are never
        emitted or evaluated retroactively. Degradation clears and the
        consumer is told with a distinct control (never resync_done:
        no recovery is claimed), so evaluation resumes from the next
        live tick and /ready can go green again if nothing else is red.
        A later tick that jumps past head+1 is a new gap and starts a
        fresh episode through the normal chain check."""
        if gen is not None and gen != self._sync_gen.get(symbol, 0):
            return  # episode superseded by unsubscribe: declare nothing
        watermark = self._last_agg_id.get(symbol)
        head = self._observed_head.get(symbol, watermark)
        record: Dict[str, Any] = {
            "symbol": symbol,
            "market": self.MARKET,
            "watermark_agg_id": watermark,
            "observed_head_agg_id": head,
            "attempts": total_failures,
            "at": datetime.now(timezone.utc),
            **self._error_facts(exc),
        }
        reason = self._BACKFILL_REASON_CODES.get(str(exc))
        if reason is not None:
            record["reason_code"] = reason
        self._diag_last_unrecovered_gap = record
        log.error(
            "BinanceWSClient: %s (%s) resync gap declared UNRECOVERED after "
            "%d failed attempts (%s): covered through agg_id %s, newest live "
            "agg_id seen %s; watermark reset to the observed head, in-gap "
            "ticks dropped unevaluated, live evaluation resumes from the "
            "next tick. No recovery is claimed.",
            symbol, self.MARKET, total_failures, type(exc).__name__,
            watermark, head,
        )
        if watermark is not None and head is not None and head > watermark:
            self._last_agg_id[symbol] = head
        self._resync_buffers.pop(symbol, None)
        self._degraded.discard(symbol)
        self._backfill_failures.pop(symbol, None)
        self._resync_total_failures.pop(symbol, None)
        self._backfill_not_before.pop(symbol, None)
        self._gap_start_mono.pop(symbol, None)
        handle = self._retry_timers.pop(symbol, None)
        if handle is not None:
            handle.cancel()
        await self._emit({
            "control": "resync_gap_unrecovered",
            "symbol": symbol,
            "watermark_agg_id": watermark,
            "observed_head_agg_id": head,
            "attempts": total_failures,
            "error_type": record["error_type"],
            **({"reason_code": reason} if reason is not None else {}),
        })

    def _check_backfill_current(self, symbol: str,
                                gen: Optional[int]) -> None:
        """Raise _BackfillSuperseded if this backfill's episode was
        cleared (unsubscribe/stop) after it was launched."""
        if gen is not None and gen != self._sync_gen.get(symbol, 0):
            raise _BackfillSuperseded(symbol)

    def _launch_backfill(self, symbol: str) -> None:
        task = asyncio.ensure_future(self._backfill_symbol(symbol))
        self._backfill_running.add(symbol)
        self._backfill_task_by_symbol[symbol] = task
        self._backfill_tasks.add(task)
        task.add_done_callback(self._backfill_tasks.discard)

    def _plan_replay_payload(self, symbol, row, *, from_wire=False):
        """Preserve exact IDs and Decimal text only on the non-collapsed plan recovery path (both venues)."""
        if symbol.lower() not in self._plan_watch_symbols:
            return {}
        if from_wire:
            price, first, last = row.get('plan_price'), row.get('plan_first_trade_id'), row.get('plan_last_trade_id')
        else:
            if type(row.get('a')) is not int or type(row.get('T')) is not int:
                return {}
            price, first, last = row.get('p'), row.get('f'), row.get('l')
        if not isinstance(price, str) or type(first) is not int or type(last) is not int or not 0 <= first <= last:
            return {}
        return {'plan_price': price, 'plan_first_trade_id': first, 'plan_last_trade_id': last, 'plan_exact_replay': True}

    def set_evaluated_frontier_provider(self, provider) -> None:
        self._evaluated_frontier_provider = provider

    def set_gap_sink(self, sink) -> None:
        """Wire the selective-recovery gap recorder (owner-only).

        ``sink(payload)`` receives one dict per newly detected /
        newly extended gap episode.  Unset (default) changes nothing:
        degraded/backfill behaviour is identical with or without it,
        and a sink failure is logged by type and swallowed -- gap
        recording must never break the live feed.  The dedupe key is
        retained only after the sink succeeds (it is cleared on
        failure), so a transient sink failure leaves the episode
        unrecorded and the next detection re-notifies it instead of
        losing the gap record silently.
        """
        self._gap_sink = sink

    def _notify_gap(self, symbol: str, cause: str) -> None:
        sink = getattr(self, "_gap_sink", None)
        if sink is None or symbol in self._removed_symbols:
            return
        watermark = self._last_agg_id.get(symbol)
        if watermark is None:
            return  # no proven bound: nothing honest to record yet
        start_id = watermark + 1
        head = self._observed_head.get(symbol)
        end_id = head if head is not None and head > start_id else None
        start_ms, end_ms = self._gap_time_hint.get(symbol, (None, None))
        key = (start_id, end_id, start_ms, end_ms, cause)
        if self._gap_notified.get(symbol) == key:
            return  # same episode already recorded; retries stay quiet
        # Mark before the sink runs so a re-entrant detection of the
        # same episode cannot double-notify; cleared below if the
        # sink fails, so dedupe is retained only on success.
        self._gap_notified[symbol] = key
        payload = {
            "owner_only": True,
            "venue": "binance",
            "market": self.MARKET.lower(),
            "symbol": symbol,
            "cause": cause,
            "start_agg_id": start_id,
            "end_agg_id_exclusive": end_id,
            "start_time_ms": start_ms,
            "end_time_ms_exclusive": end_ms,
            "detected_at_ms": int(time.time() * 1000),
        }
        try:
            sink(payload)
        except Exception as exc:  # recording never breaks the feed
            # No dedupe key retained on failure: clear the marker
            # (only if it is still this episode's) so the next
            # detection of this same episode re-notifies, or one
            # transient sink failure would silence the gap record
            # permanently.
            if self._gap_notified.get(symbol) == key:
                self._gap_notified.pop(symbol, None)
            log.warning(
                "BinanceWSClient: gap sink failed for %s (%s); "
                "feed state unchanged, gap left unrecorded for "
                "re-notification.", symbol, type(exc).__name__)
            return

    async def _await_evaluation_headroom(self, symbol: str,
                                         agg_id: int,
                                         gen: Optional[int] = None,
                                         prior: Optional[int] = None) -> None:
        """Wait until delivering ``agg_id`` stays within the bounded
        unevaluated span ahead of the consumer's evaluated frontier.
        No provider / no frontier yet: no wait (nothing evaluated
        this process; the seed/restored mark governs durability).

        The wait must never be the deadlock (HOLD 19139): if the
        frontier is stuck behind a failed interval, only a
        re-fetch from that interval can advance it, and this
        fetch is the re-fetch's only producer. So the wait ends
        -- aborting into the paced backfill retry, symbol still
        degraded for the owner, frontier never jumped -- when
        either the watermark was rewound under the wait (the
        consumer's resync request for the failed interval) or
        the frontier has not moved at all for the stall bound
        (a repeat failure records no new request, so the rewind
        here is to the frontier itself, whose next id is the
        failed interval's start)."""
        provider = getattr(self, "_evaluated_frontier_provider", None)
        if provider is None:
            return
        bound = self._REPLAY_UNEVALUATED_MAX_IDS
        stall = float(getattr(
            self, "_REPLAY_FRONTIER_STALL_SECONDS", 30.0) or 0.0)
        last_frontier = None
        last_move = time.monotonic()
        while True:
            self._check_backfill_current(symbol, gen)
            if prior is not None \
                    and self._last_agg_id.get(symbol) != prior:
                # Rewound by a resync request while waiting: the
                # continuity check after the wait would abort
                # this delivery, but the wait itself was the only
                # thing keeping it from ever being reached.
                raise RuntimeError("continuity")
            try:
                frontier = provider(symbol, self.MARKET)
            except Exception as _exc:
                _log_swallowed(log, "ws_client:frontier_provider", _exc,
                               level=logging.WARNING)
                return
            if type(frontier) is not int or agg_id - frontier <= bound:
                return
            now = time.monotonic()
            if frontier != last_frontier:
                last_frontier = frontier
                last_move = now
            elif stall > 0 and now - last_move >= stall:
                current = self._last_agg_id.get(symbol)
                if current is not None and current > frontier:
                    self._last_agg_id[symbol] = frontier
                log.warning(
                    "BinanceWSClient: %s evaluated frontier stuck "
                    "at %d for %.0fs while recovery delivery waits "
                    "at agg_id %d; rewinding to the frontier so "
                    "the retry re-fetches the failed interval "
                    "instead of waiting forever.",
                    symbol, frontier, stall, agg_id,
                )
                raise RuntimeError("continuity")
            await asyncio.sleep(0.2)

    async def _deliver_recovery(self, symbol: str, prior: int, payload: dict,
                                gen: Optional[int] = None) -> None:
        """Advance only after enqueueing; preserve any concurrent rewind.
        A superseded episode (unsubscribed mid-delivery, possibly
        already re-added with a fresh watermark that happens to equal
        ``prior``) must not advance the current watermark."""
        attempt_gen = self.__dict__.setdefault(
            "_recovery_gen", {}).get(symbol)
        if attempt_gen is not None and payload.get("replay"):
            payload["replay_gen"] = attempt_gen
        await self._await_evaluation_headroom(
            symbol, payload["agg_id"], gen, prior=prior)
        self._check_backfill_current(symbol, gen)
        if self._last_agg_id.get(symbol) != prior:
            raise RuntimeError("continuity")
        await self._emit(payload)
        self._check_backfill_current(symbol, gen)
        if self._last_agg_id.get(symbol) != prior:
            raise RuntimeError("continuity")
        self._last_agg_id[symbol] = payload["agg_id"]

    @staticmethod
    def _window_add(window: Optional[dict], price: float, ts: int,
                    agg_id: int) -> dict:
        """Add one trade to a collapsed window, preserving level order.

        Besides low/high/close, the window carries ordered monotonic
        LEGS between turning points: each leg is
        (low, high, close, venue_ts_start, venue_ts_end, last_agg_id, n)
        and the price path inside a leg never reverses, so evaluating
        the legs in order decides stop-vs-target exactly as the trades
        did, while the window still travels as ONE queue payload (the
        collapse exists to protect the consumer queues, not to skip
        evaluation). A leg's range includes the turning extreme it
        starts from, so a level jumped over between the extreme and
        the first reversing trade is still crossed in that leg."""
        if window is None:
            window = {"low": price, "high": price, "close": price,
                       "t0": ts, "t1": ts, "first_id": agg_id,
                       "last_id": agg_id, "n": 0, "legs": [],
                       "_leg_dir": 0}
        leg = window["legs"][-1] if window["legs"] else None
        if leg is not None:
            prev = leg[2]
            direction = window["_leg_dir"]
            if (direction > 0 and price < prev) or \
                    (direction < 0 and price > prev):
                # Turning point at prev: close the leg there (already
                # recorded) and start the reversing leg from it.
                leg = None
                window["_leg_dir"] = 1 if price > prev else -1
            elif direction == 0 and price != prev:
                window["_leg_dir"] = 1 if price > prev else -1
        if leg is None:
            start = window["close"] if window["n"] else price
            start_ts = window["t1"] if window["n"] else ts
            leg = [min(start, price), max(start, price), price,
                   start_ts, ts, agg_id, 0]
            window["legs"].append(leg)
        leg[0] = min(leg[0], price)
        leg[1] = max(leg[1], price)
        leg[2] = price
        leg[4] = ts
        leg[5] = agg_id
        leg[6] += 1
        window["low"] = min(window["low"], price)
        window["high"] = max(window["high"], price)
        window.update(close=price, t1=ts, last_id=agg_id)
        window["n"] += 1
        return window

    async def _flush_recovery_window(self, symbol: str, window: dict,
                                     gen: Optional[int] = None) -> None:
        await self._deliver_recovery(symbol, window["first_id"] - 1, {
            "symbol": symbol,
            "price": window["close"],
            "low": window["low"],
            "high": window["high"],
            "close": window["close"],
            "venue_ts": window["t0"],
            "venue_ts_end": window["t1"],
            "agg_id": window["last_id"],
            "replay": True,
            "window": window["n"],
            "legs": [tuple(leg) for leg in window["legs"]],
        }, gen)

    async def verified_restart_prefix(self, symbol, anchor, first):
        """Read bounded exact pages; no emission or changes to the transport watermark."""
        pages = self._BACKFILL_COLLAPSE_AFTER_PAGES
        distance = first['a'] - anchor['a']
        if distance < 0 or distance > pages * self._BACKFILL_PAGE_LIMIT:
            return None
        if not distance:
            return [] if first == anchor else None
        next_id, previous_ts = anchor['a'], anchor['T']
        exact = []
        for _ in range(pages):
            async with _resource_governor.queued_lane(Lane.RECOVERY):
                await self._acquire_rest_budget()
                rows = await self._rest_get(symbol, next_id, self._BACKFILL_PAGE_LIMIT)
            if not isinstance(rows, list) or len(rows) > self._BACKFILL_PAGE_LIMIT:
                return None
            for row in rows:
                if (not isinstance(row, dict) or type(row.get('a')) is not int or type(row.get('T')) is not int
                        or row['T'] < previous_ts or row['a'] != next_id):
                    return None
                try:
                    price = _positive_agg_trade_price(row.get('p'))
                except (TypeError, ValueError, OverflowError):
                    return None
                point = {'a': row['a'], 'T': row['T'], 'p': price}
                if next_id == anchor['a'] and point != anchor:
                    return None
                if next_id == first['a']:
                    return exact[1:] if point == first else None
                exact.append(point)
                next_id += 1
                previous_ts = row['T']
            if next_id == first['a']:
                return exact[1:] if previous_ts <= first['T'] else None
            if len(rows) < self._BACKFILL_PAGE_LIMIT:
                return None
        return None

    async def _backfill_symbol(self, symbol: str) -> None:
        """
        Fill the gap [watermark+1 .. head] via fapi aggTrades (fromId inclusive),
        then flush buffered live ticks with STRICT continuity verification, then
        report resync_done. On any failure the symbol stays degraded; retry is
        bounded by the backoff timer and the consecutive-failure cap.

        The episode generation is captured at entry and re-checked
        after every await (and in the failure handler): if the symbol
        was unsubscribed -- or unsubscribed and re-added into a fresh
        episode -- while REST was in flight, this task aborts quietly
        and recreates/touches no counters, buffer, timer, degraded
        flag, watermark or observed head, whatever REST returned.
        """
        gen = self._sync_gen.get(symbol, 0)
        retry_armed = False
        # This attempt supersedes every earlier attempt's parked
        # copy of the span it re-fetches (HOLD 19143).
        attempt_gen = self.__dict__.setdefault(
            "_recovery_gen", {}).get(symbol, 0) + 1
        self._recovery_gen[symbol] = attempt_gen
        try:
            # First, in order: the consumer snapshots its per-id horizon from
            # this point (FIFO) before any replay tick for this symbol.
            _watermark = self._last_agg_id.get(symbol)
            await self._emit({
                "control": "resync_start",
                "symbol": symbol,
                "gap_started_mono": self._gap_start_mono.get(symbol) or time.monotonic(),
                "replay_gen": attempt_gen,
                "replay_from": (_watermark + 1
                                if type(_watermark) is int else None),
            })
            self._check_backfill_current(symbol, gen)

            # Phased REST target: the buffered live ticks cover
            # [first_buffered .. head], so REST only fills up to the
            # buffer start -- never the moving REST head. With no
            # buffer yet, the observed head is the target; ticks
            # arriving meanwhile buffer and flush below. The old
            # loop paged until a short page (the live REST head), so
            # at a busy symbol's agg rate the watermark advanced
            # page by page without ever catching up.
            #
            # One phase is not enough for a long catch-up (live
            # 2026-12-31): paging a million-id distance takes far
            # longer than the live stream needs to fill the
            # 50,000-tick resync buffer, the buffer overflows and
            # is dropped whole, and later ticks start a fresh
            # buffer far past the phase target. Flushing it then
            # had to jump the dropped span, so every long attempt
            # manufactured a continuity failure, counted toward
            # the failure budget, and after three the symbol sat
            # in the exhausted cooldown while the head advanced --
            # the recovery distance regressed net. The dropped
            # span is ordinary REST-recoverable evidence, so the
            # attempt now runs in phases inside the same episode:
            # page to the buffer start, flush what is contiguous,
            # and if a gap or a still-ahead observed head remains,
            # page again to the new buffer start (or the observed
            # head) until the watermark covers it. No phase jumps
            # an id, and a gap is never a failure by itself.
            last = self._last_agg_id.get(symbol)
            if last is None:
                return  # no watermark (never seeded) — abort quietly
            pages = 0
            last_page_start = None
            while True:
                self._check_backfill_current(symbol, gen)
                last = self._last_agg_id.get(symbol)
                if last is None:
                    return  # state cleared between phases
                phase_start = last
                buffer_now = self._resync_buffers.get(symbol) or []
                if buffer_now and int(buffer_now[0]["agg_id"]) > last:
                    target = int(buffer_now[0]["agg_id"]) - 1
                else:
                    target = self._observed_head.get(symbol, last)
                while True:
                    self._check_backfill_current(symbol, gen)
                    last = self._last_agg_id.get(symbol)
                    if last is None:
                        return  # no watermark (never seeded) — abort quietly
                    if pages and last >= target:
                        break  # phase target covered; buffer flush below
                    if pages > self._BACKFILL_COLLAPSE_AFTER_PAGES and self._BACKFILL_COLLAPSED_PAGE_PACE > 0:
                        # Minimum interval between page starts: REST
                        # latency counts toward the pace instead of being
                        # added after a fixed sleep.
                        wait = self._BACKFILL_COLLAPSED_PAGE_PACE
                        if last_page_start is not None:
                            wait -= time.monotonic() - last_page_start
                        if wait > 0:
                            await asyncio.sleep(wait)
                        self._check_backfill_current(symbol, gen)
                        last = self._last_agg_id.get(symbol)
                        if last is None:
                            return  # state cleared while pacing
                    # Shared weight budget across symbols: admission may
                    # wait when another symbol is paging; waiting never
                    # abandons this symbol's recovery.
                    # Recovery lane (blueprint 3.5): at most two backfill
                    # page fetches run at a time process-wide; waiting
                    # never abandons this symbol's recovery.
                    async with _resource_governor.queued_lane(Lane.RECOVERY):
                        await self._acquire_rest_budget()
                        self._check_backfill_current(symbol, gen)
                        last = self._last_agg_id.get(symbol)
                        if last is None:
                            return  # state cleared while waiting for budget
                        last_page_start = time.monotonic()
                        rows = await self._rest_get(symbol, last + 1, self._BACKFILL_PAGE_LIMIT)
                    # A late REST success after unsubscribe (or into a
                    # fresh re-added episode) ends here: no replay tick,
                    # no watermark move, no resync_done for a dead episode.
                    self._check_backfill_current(symbol, gen)
                    pages += 1
                    # Venue-proven absence: the page starts after the expected
                    # id, or ends (short/empty) before a target the live
                    # stream already observed. Transport errors are NOT this.
                    _expected = (self._last_agg_id.get(symbol) or 0) + 1
                    if rows:
                        _first = rows[0].get("a") if isinstance(rows[0], dict) else None
                        if type(_first) is int and _first > _expected:
                            raise _EvidenceMissing("evidence missing at venue")
                    elif _expected <= target:
                        raise _EvidenceMissing("evidence missing at venue")
                    collapse = pages > self._BACKFILL_COLLAPSE_AFTER_PAGES
                    window = None
                    for row in rows:
                        self._check_backfill_current(symbol, gen)
                        last = self._last_agg_id.get(symbol)
                        if last is None:
                            return  # unsubscribed while waiting for the provider
                        agg_id = row["a"]
                        if type(agg_id) is not int or agg_id < 0:
                            raise RuntimeError("invalid recovery sequence")
                        previous = window["last_id"] if window is not None else last
                        if agg_id <= previous:
                            continue
                        if agg_id != previous + 1:
                            raise RuntimeError("continuity")  # do not jump over an absent ID
                        ts = row["T"]
                        if type(ts) is not int or ts <= 0:
                            raise RuntimeError("invalid recovery timestamp")
                        try:
                            price = _positive_agg_trade_price(row.get("p"))
                        except (TypeError, ValueError, OverflowError):
                            # End the preceding priced window before consuming this
                            # identified reject. Never bridge it with a price range.
                            if window is not None:
                                await self._flush_recovery_window(symbol, window, gen)
                                window = None
                            if self._last_agg_id.get(symbol) != agg_id - 1:
                                raise RuntimeError("continuity")
                            count = self._recovery_price_rejects.get(symbol, 0) + 1
                            self._recovery_price_rejects[symbol] = count
                            log.warning(
                                "BinanceWSClient: rejected recovery price market=%s symbol=%s agg_id=%d venue_ts=%d total=%d",
                                self.MARKET, symbol, agg_id, ts, count,
                            )
                            # Reviewer HOLD 2026-12-30: that print may be the
                            # one that crossed the stop. Never advance the
                            # watermark past it or claim resync_done; the
                            # period stays unresolved until valid evidence
                            # from the same source arrives, and repeated
                            # venue proof declares the gap and holds the
                            # affected recommendations instead.
                            raise _EvidenceMissing("evidence missing at venue")
                        if collapse:
                            window = self._window_add(window, price, ts, agg_id)
                            continue
                        await self._deliver_recovery(symbol, last, {
                            "symbol": symbol,
                            "price": price,
                            "venue_ts": ts,
                            "agg_id": agg_id,
                            "replay": True,
                            **self._plan_replay_payload(symbol, row),
                        }, gen)
                    if window is not None:
                        await self._flush_recovery_window(symbol, window, gen)
                    self._check_backfill_current(symbol, gen)
                    if len(rows) < self._BACKFILL_PAGE_LIMIT:
                        if (self._last_agg_id.get(symbol, -1) < target
                                and not self._resync_buffers.get(symbol)):
                            # Server has nothing more, yet the observed head
                            # is beyond the watermark: ids are absent.
                            raise _EvidenceMissing("evidence missing at venue")
                        break  # server returned everything it has up to the head
                    if self._last_agg_id.get(symbol, -1) >= target:
                        break  # phase target covered, full page or not
                    # No page-count abandonment: the phase target bounds
                    # the loop; a long outage simply pages longer (proof
                    # first), then the next phase re-aims at whatever
                    # the live buffer holds by then.

                # Flush live ticks buffered during the backfill. The drain loop
                # follows list growth (ticks appended concurrently are consumed in
                # the same pass), and every emitted id must extend the chain by
                # exactly one: continuity is verified, never inferred from paging.
                buffer = self._resync_buffers.get(symbol)
                buffer_gap = False
                if buffer is not None:
                    i = 0
                    while i < len(buffer):
                        self._check_backfill_current(symbol, gen)
                        last = self._last_agg_id.get(symbol)
                        if last is None:
                            break  # state cleared mid-flush (unsubscribed)
                        if len(buffer) - i > self._BACKFILL_BUFFER_COLLAPSE_OVER:
                            # Large backlog: collapse up to one page of
                            # buffered ticks into ONE window (extremes and
                            # ordered legs kept -- the same representation
                            # collapsed REST pages make), so the flush
                            # emits ~1 payload per 1000 ticks and catches
                            # the head instead of flooding the consumer
                            # queues tick-by-tick. Chain is verified id by
                            # id before the window emits.
                            window = None
                            chunk_end = min(len(buffer),
                                            i + self._BACKFILL_PAGE_LIMIT)
                            j = i
                            while j < chunk_end:
                                tick = buffer[j]
                                agg_id = tick["agg_id"]
                                if agg_id <= last:
                                    j += 1
                                    continue
                                if agg_id != last + 1:
                                    # Dropped span (buffer overflow or a
                                    # socket drop while buffering): keep
                                    # this tick buffered; the next phase
                                    # pages REST up to it. Never jump it.
                                    buffer_gap = True
                                    break
                                window = self._window_add(
                                    window, tick["price"], tick["venue_ts"],
                                    agg_id)
                                last = agg_id
                                j += 1
                            i = j
                            if window is not None:
                                await self._flush_recovery_window(
                                    symbol, window, gen)
                            if buffer_gap:
                                break
                            continue
                        tick = buffer[i]
                        agg_id = tick["agg_id"]
                        if agg_id <= last:
                            i += 1
                            continue
                        if agg_id != last + 1:
                            # As above: REST fills the span next phase.
                            buffer_gap = True
                            break
                        i += 1
                        await self._deliver_recovery(symbol, last, {
                            "symbol": symbol,
                            "price": tick["price"],
                            "venue_ts": tick["venue_ts"],
                            "agg_id": agg_id,
                            "replay": True,  # streamed while degraded: snapshot-bounded
                            **self._plan_replay_payload(symbol, tick, from_wire=True),
                        }, gen)
                    self._check_backfill_current(symbol, gen)
                    # No await between the drain ending and this deletion.
                    del buffer[:i]
                    if buffer and not buffer_gap:
                        # Cannot happen (the loop follows growth), but never leave
                        # an unverified remainder: treat as a continuity failure.
                        raise RuntimeError("continuity")

                self._check_backfill_current(symbol, gen)
                last = self._last_agg_id.get(symbol)
                if last is None:
                    break  # state cleared mid-flush; gate below judges
                if not buffer_gap and \
                        last >= self._observed_head.get(symbol, 0):
                    break  # watermark covers every observed id
                if last == phase_start:
                    # A whole phase without progress (REST still
                    # lagging the live head on a short page): pace
                    # the next phase like a retry instead of
                    # burning the shared budget re-asking at once.
                    log.warning(
                        "BinanceWSClient: %s backfill phase made no "
                        "progress at agg_id %d (target %d, observed "
                        "head %d); pacing the next phase, symbol "
                        "stays degraded.",
                        symbol, last, target,
                        self._observed_head.get(symbol, 0),
                    )
                    await asyncio.sleep(self._BACKFILL_RETRY_SECONDS)
                    self._check_backfill_current(symbol, gen)

            self._check_backfill_current(symbol, gen)
            # Strict success gate: the watermark must cover every agg id ever
            # observed — including ticks dropped by a failed earlier cycle.
            # A short page or an absent buffer is never proof on its own.
            if self._last_agg_id.get(symbol, -1) < self._observed_head.get(symbol, 0):
                raise RuntimeError("continuity")

            # Success: clear the retry budget and the gap marker, then report.
            self._backfill_failures.pop(symbol, None)
            self.__dict__.get("_missing_proofs", {}).pop(symbol, None)
            self._resync_total_failures.pop(symbol, None)
            self._backfill_not_before.pop(symbol, None)
            self._gap_start_mono.pop(symbol, None)
            handle = self._retry_timers.pop(symbol, None)
            if handle is not None:
                handle.cancel()
            self._degraded.discard(symbol)
            # Past the success gate: from here this episode covers
            # nothing new, even while the resync_done emit below is
            # still waiting on a full consumer queue.
            self.__dict__.setdefault("_backfill_finalizing", set()).add(symbol)
            complete = {"control": "resync_done", "symbol": symbol,
                        "replay_gen": attempt_gen}
            if symbol.lower() in self._plan_watch_symbols:
                complete['plan_resync_through'] = self._last_agg_id.get(symbol)
            await self._emit(complete)
            self._check_backfill_current(symbol, gen)

            # Stragglers that arrived during the resync_done emit: emit them in
            # order (still chain-checked). The buffer key is gone afterwards.
            stragglers = self._resync_buffers.pop(symbol, [])
            for tick in stragglers:
                self._check_backfill_current(symbol, gen)
                last = self._last_agg_id.get(symbol)
                if last is None:
                    break
                agg_id = tick["agg_id"]
                if agg_id <= last:
                    continue
                if agg_id != last + 1:
                    self._resync_buffers.setdefault(symbol, []).append(tick)
                    self._gap_start_mono.setdefault(symbol, time.monotonic())
                    self._start_resync(symbol)
                    return
                await self._deliver_recovery(symbol, last, {
                    "symbol": symbol,
                    "price": tick["price"],
                    "venue_ts": tick["venue_ts"],
                    "agg_id": agg_id,
                    "replay": True,
                    **self._plan_replay_payload(symbol, tick, from_wire=True),
                }, gen)
            self._check_backfill_current(symbol, gen)
            self._record_backfill_result(symbol, "success")
            log.info("BinanceWSClient: %s resync complete.", symbol)
        except _BackfillSuperseded:
            # Unsubscribed (or stopped) mid-flight, possibly already
            # re-added into a fresh episode: this dead episode
            # recreates and touches nothing -- no counters, buffer,
            # timer, degraded flag or diagnostic record.
            log.debug(
                "BinanceWSClient: %s backfill superseded by unsubscribe; "
                "aborting quietly.", symbol)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if gen != self._sync_gen.get(symbol, 0):
                # REST failed after unsubscribe (the reviewer's race):
                # counting it would recreate the failure counters and
                # re-arm a resync buffer with no watermark, stalling
                # the symbol's first tick after a re-subscribe. A
                # fresh episode's buffer/counters are likewise not
                # this dead episode's to pop or increment.
                log.debug(
                    "BinanceWSClient: %s backfill failed after "
                    "unsubscribe (%s); not counted, no retry armed.",
                    symbol, type(e).__name__)
                return
            self._record_backfill_result(symbol, "failure", e)
            self._resync_buffers.pop(symbol, None)
            failures = self._backfill_failures.get(symbol, 0) + 1
            self._backfill_failures[symbol] = failures
            total_failures = self._resync_total_failures.get(symbol, 0) + 1
            self._resync_total_failures[symbol] = total_failures
            self._backfill_not_before[symbol] = time.monotonic() + self._BACKFILL_RETRY_SECONDS
            if isinstance(e, _EvidenceMissing):
                proofs = self.__dict__.setdefault("_missing_proofs", {})
                proofs[symbol] = proofs.get(symbol, 0) + 1
                if proofs[symbol] >= self._EVIDENCE_MISSING_PROOFS:
                    # The venue itself proved the ids absent repeatedly:
                    # declare the gap, invent nothing. The consumer holds
                    # affected recommendations; live ticks after the
                    # declaration never close them on a post-return price.
                    proofs.pop(symbol, None)
                    await self._escalate_unrecovered_gap(symbol, e, total_failures, gen)
                else:
                    retry_armed = True
            elif failures >= self._BACKFILL_MAX_FAILURES:
                log.error(
                    "BinanceWSClient: backfill for %s failed %d times (%s); retries exhausted, symbol stays degraded, fresh attempt in %.0fs.",
                    symbol, failures, type(e).__name__, self._BACKFILL_EXHAUSTED_COOLDOWN,
                )
                # A live connection never reconnects, so exhaustion must not be
                # terminal: after a cooldown the budget resets and one bounded
                # retry cycle starts. The symbol stays degraded (fail-closed)
                # until a verified resync_done.
                if symbol not in self._retry_timers:
                    self._retry_timers[symbol] = asyncio.get_running_loop().call_later(
                        self._BACKFILL_EXHAUSTED_COOLDOWN, self._retry_exhausted,
                        symbol, gen,
                    )
            else:
                retry_armed = True
                log.warning(
                    "BinanceWSClient: backfill for %s failed (%s); symbol stays degraded, retry scheduled.",
                    symbol, type(e).__name__,
                )
        finally:
            # Clear the running flag only if this task still owns it:
            # after a remove/re-add a fresh episode's backfill may
            # already be running under the same symbol, and this dead
            # task must not clear its flag (a duplicate backfill for
            # the live episode could then launch beside it). Removal
            # itself already cleared the flag for the dead episode.
            if self._backfill_task_by_symbol.get(symbol) is asyncio.current_task():
                del self._backfill_task_by_symbol[symbol]
                self._backfill_running.discard(symbol)
                self.__dict__.setdefault("_backfill_finalizing", set()).discard(symbol)
        if retry_armed and gen == self._sync_gen.get(symbol, 0):
            # Re-arm AFTER the running flag is cleared, else the resync start
            # short-circuits as "already in flight" and no retry ever happens.
            self._start_resync(symbol)

    async def _emit(self, payload: dict) -> None:
        # Track the oldest in-flight agg interval per symbol: while
        # the handler has not returned, the payload sits in no
        # consumer queue and is unevaluated, so the durable saved
        # watermark must stay below it (HOLD 19065). A collapsed
        # window's interval starts at agg_id - window + 1.
        symbol = str(payload.get("symbol") or "").upper()
        agg_id = payload.get("agg_id")
        start = None
        if symbol and type(agg_id) is int:
            window = payload.get("window")
            start = agg_id - window + 1 if type(window) is int \
                and window > 0 else agg_id
            starts = self._emit_inflight.setdefault(symbol, {})
            starts[start] = starts.get(start, 0) + 1
            # Minimal seed from the first emission (HOLD 19073),
            # before the handler accepts the payload: even if the
            # process dies with it queued and unrouted, the saved
            # mark claims first-id - 1 and replay covers it.
            if symbol not in self._seed_watermarks \
                    and symbol not in self._restored_watermarks:
                self._seed_watermarks[symbol] = start - 1
        try:
            if self.handler:
                await self.handler(payload)
        finally:
            if start is not None:
                starts = self._emit_inflight.get(symbol) or {}
                if starts.get(start, 0) > 1:
                    starts[start] -= 1
                else:
                    starts.pop(start, None)
                if not starts:
                    self._emit_inflight.pop(symbol, None)

    # Venue hooks. Futures keeps today's behaviour (no gate, payloads unchanged).
    async def _rest_gate(self) -> None:
        return None

    def _note_rest_response(self, response: Any) -> None:
        return None

    # ─────────────────────────────────────────────────────────────
    # REST backfill transport (fapi aggTrades; public market data)
    # ─────────────────────────────────────────────────────────────

    async def fetch_agg_trades_from(self, symbol: str, from_id: int,
                                    limit: int = 1000,
                                    max_wait: float | None = None
                                    ) -> List[dict]:
        """Budget-admitted aggTrades page from an agg id (held replay).

        Held replay is recovery work: it takes the same single
        recovery lane as backfill paging, bounded by the caller's
        wait bound so a busy lane refuses like a busy budget instead
        of parking the caller behind another symbol's recovery.
        """
        try:
            async with _resource_governor.queued_lane(
                    Lane.RECOVERY, timeout=max_wait):
                await self._acquire_rest_budget(max_wait=max_wait)
                return await self._rest_get(symbol, from_id, limit)
        except LaneRefused:
            raise AggTradesBudgetWaitRefused(
                "recovery lane wait exceeds the caller bound")

    async def fetch_timed_agg_trades(self, symbol: str, start_ms: int,
                                     end_ms: int,
                                     limit: int = 1000,
                                     max_wait: float | None = None
                                     ) -> List[dict]:
        """Budget-admitted timed aggTrades page.

        Binance documented bounds: Futures aggTrades retention is
        48h (developer changelog 2026-08-11, effective 2026-08-13,
        extended from 24h) and a startTime/endTime window must be
        < 1h; callers
        page in <1h windows and treat anything older as unproven
        (held), never invented."""
        if type(start_ms) is not int or type(end_ms) is not int \
                or end_ms < start_ms or end_ms - start_ms >= 3_600_000:
            raise ValueError("timed aggTrades window must be < 1h")
        try:
            async with _resource_governor.queued_lane(
                    Lane.RECOVERY, timeout=max_wait):
                await self._acquire_rest_budget(max_wait=max_wait)
                getter = getattr(self, "_rest_get_timed", None)
                if getter is not None:
                    return await getter(symbol, start_ms, end_ms, limit)
                return await self._http_get_agg_trades_timed(
                    symbol, start_ms, end_ms, limit)
        except LaneRefused:
            raise AggTradesBudgetWaitRefused(
                "recovery lane wait exceeds the caller bound")

    async def _http_get_agg_trades_timed(self, symbol: str, start_ms: int,
                                         end_ms: int,
                                         limit: int) -> List[dict]:
        await self._rest_gate()
        url = (
            f"{self.AGGTRADES_REST}?symbol={symbol}"
            f"&startTime={start_ms}&endTime={end_ms}&limit={limit}"
        )
        return await self._http_get_agg_url(url)

    async def _http_get_agg_trades(self, symbol: str, from_id: int, limit: int) -> List[dict]:
        await self._rest_gate()
        url = (
            f"{self.AGGTRADES_REST}?symbol={symbol}"
            f"&fromId={from_id}&limit={limit}"
        )
        return await self._http_get_agg_url(url)

    async def _http_get_agg_url(self, url: str) -> List[dict]:
        import httpx  # local import: keeps the module importable without httpx in minimal envs
        # One keep-alive client per venue client, not TCP+TLS per page
        # (a collapsed gap can page thousands of times), and at most
        # two concurrent page fetches across symbols so a reconnect
        # resync storm cannot saturate the loop/egress. Per-symbol
        # order is untouched: each symbol still pages sequentially.
        client = getattr(self, "_rest_client", None)
        if client is None or client.is_closed:
            client = self._rest_client = httpx.AsyncClient(
                timeout=self._REQUEST_TIMEOUT,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2))
        gate = getattr(self, "_rest_fetch_gate", None)
        if gate is None:
            gate = self._rest_fetch_gate = asyncio.Semaphore(2)
        async with gate:
            response = await client.get(url)
            self._note_rest_response(response)
            response.raise_for_status()
            rows = response.json()
        if not isinstance(rows, list):
            raise RuntimeError("unexpected aggTrades response shape")
        return rows


class BinanceSpotWSClient(BinanceWSClient):
    """Binance Spot aggTrade stream. Same integrity machinery as the Futures client, separate state
    (agg ids are a separate sequence per market). Every payload it emits carries market="Spot".

    REST budget (Binance Spot docs: GET /api/v3/aggTrades weight 4; 429 = back off, 418 = IP ban,
    Retry-After gives the seconds): Spot shares one per-IP budget with price lookups on execution paths,
    so backfill is paced hard and a 429/418 stops ALL Spot backfill until Retry-After has passed.
    """

    MARKET = "Spot"
    _REPLAY_SUBSCRIPTIONS_ON_CONNECT = False  # Keep Spot behavior outside this Futures fix.
    BASE = "wss://stream.binance.com:9443/stream"
    AGGTRADES_REST = "https://api.binance.com/api/v3/aggTrades"
    _BACKFILL_PAGE_LIMIT = 1000
    _BACKFILL_COLLAPSE_AFTER_PAGES = 3
    _BACKFILL_MAX_PAGES = 20
    # 100 collapsed pages at one page start per 3s aligns with the
    # same 300s episode bound as Futures (distance bound 100,000 ids).
    _BACKFILL_MAX_PAGES_COLLAPSED = 100000  # no abandonment cap (2026-12-30)
    _BACKFILL_COLLAPSED_PAGE_PACE = 3.0   # <= 20 calls/min = 80 weight/min, ~1.3% of the 6000/min budget
    # Shared Spot budget across symbols (same enforcer as Futures, own
    # venue limit: api aggTrades weight 4, 6000 weight/min IP limit --
    # separate from fapi's 2400, so no cross-venue sharing). Sustained
    # cap matches the admission spacing below (40 calls/min = 160
    # weight/min, 2.7% of the venue limit; the rest stays for price
    # lookups on execution paths), burst 3 (the exact pages), worst
    # rolling minute 43 calls = 172 weight.
    _AGGTRADES_WEIGHT = SPOT_AGGTRADES_WEIGHT
    _REST_WEIGHT_LIMIT_PER_MINUTE = SPOT_WEIGHT_LIMIT_PER_MINUTE
    _REST_BUDGET_CALLS_PER_MINUTE = SPOT_BUDGET_CALLS_PER_MINUTE
    _REST_BUDGET_BURST_CALLS = SPOT_BUDGET_BURST_CALLS
    _MIN_CALL_SPACING = 1.5               # seconds between admissions (<= 40 requests/min sustained)
    _JSON_CONTROL_SPACING = 0.36          # <= 3 JSON/rolling second, reserves 2 for regular ping/pong
    _DEFAULT_BAN_SECONDS = 120.0

    def __init__(self, rest_get: Optional[Callable] = None):
        super().__init__(rest_get=rest_get)
        self._rest_not_before: float = 0.0
        self._last_rest_call: float = 0.0
        self._spot_rest_lock = asyncio.Lock()
        self._spot_json_lock = asyncio.Lock()
        self._spot_next_json = 0.0

    async def _send_json_control(self, ws, message) -> None:
        # Both aggTrade and kline controls use this one queue. Protocol ping and
        # pong still belong to websockets; their normal cadence is unchanged.
        async with self._spot_json_lock:
            wait = self._spot_next_json - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                await super()._send_json_control(ws, message)
            finally:
                self._spot_next_json = time.monotonic() + self._JSON_CONTROL_SPACING

    async def _emit(self, payload: dict) -> None:
        out = dict(payload)
        out["market"] = self.MARKET
        await super()._emit(out)

    async def _rest_gate(self) -> None:
        async with self._spot_rest_lock:
            while True:
                now = time.monotonic()
                if now < self._rest_not_before:
                    raise RuntimeError("spot REST paused until Retry-After has passed")
                wait = self._MIN_CALL_SPACING - (now - self._last_rest_call)
                if wait <= 0:
                    self._last_rest_call = now
                    return
                # A concurrent response may extend Retry-After during this wait.
                await asyncio.sleep(wait)

    def _note_rest_response(self, response: Any) -> None:
        status = getattr(response, "status_code", 200)
        if status in (418, 429):
            try:
                wait = float(response.headers.get("Retry-After", self._DEFAULT_BAN_SECONDS))
            except (TypeError, ValueError):
                wait = self._DEFAULT_BAN_SECONDS
            self._rest_not_before = max(self._rest_not_before, time.monotonic() + max(wait, 1.0))
            log.critical("BinanceSpotWSClient: HTTP %s from Spot REST; all Spot backfill paused for %.0fs.", status, wait)
