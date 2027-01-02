"""Shadow writer for the durable market event log (architecture phase 1).

Beside the live path only: offer() never blocks the router and never
raises into it; overflow and write failure degrade to the owner face and
stop nothing live. No decision reads the log in this phase. The kill
switch (set_enabled, or the live enabled_provider the streamer wires
to the environment) stops intake and writing immediately without a
deploy; the writer is OFF by default.  A failed flush never loses
its batch silently: events stay pending for the next flush and the
failure is owner-visible.  Queue bytes and total retained bytes are
hard-capped; hitting the retention cap stops the shadow and degrades
the owner face instead of deleting raw events (no automatic deletion).

Resource bound (2026-12-31 live slowness): no per-flush or per-report
work may scan the whole log.  The writer enabled that morning grew
the table for ~12 hours while every 1s flush re-read every covered
interval of its scope twice, re-aggregated the whole table for the
retention cap, and report() re-verified (re-hashed) the entire chain
synchronously on the API event loop once a minute via the
feed-evidence snapshot -- /live and the bot waited tens of seconds
behind work proportional to total log size.  Coverage checks are now
bounded to the batch range, open gaps are maintained incrementally
(full SQL snapshot at most once a minute per scope, in the writer
thread), the retention aggregate is cached for a minute plus local
writes since, and chain verification for the owner report runs in a
background thread in bounded, duty-capped chunks cycling the whole
chain; report() itself never verifies.  verify_chain() remains the
explicit full check for callers that ask for it.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import hashlib
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from capitalguard.domain.market_event import (
    MarketEvent, batch_fingerprint, event_from_payload)

log = logging.getLogger(__name__)

# Bounds for the formerly whole-log scans (see module docstring).
_GAP_SNAPSHOT_SECONDS = 60.0
_RETENTION_CACHE_SECONDS = 60.0
_CHAIN_VERIFY_INTERVAL_SECONDS = 60.0
_CHAIN_VERIFY_CHUNK_HEADS = 20
_CHAIN_VERIFY_CHUNK_EVENTS = 10_000

# Same-process writers on non-PostgreSQL dialects serialize per scope
# here; PostgreSQL writers (the production dialect, possibly several
# processes) serialize on a transaction advisory lock instead.
_SCOPE_LOCKS: dict = {}
_SCOPE_LOCKS_GUARD = threading.Lock()


def _scope_lock(scope: tuple) -> threading.Lock:
    with _SCOPE_LOCKS_GUARD:
        return _SCOPE_LOCKS.setdefault(scope, threading.Lock())


def anchor_fingerprint(scope: tuple, *, batch_seq: int,
                       head_fingerprint: str, id_max: int,
                       event_total: int,
                       prev_anchor_fingerprint: str) -> str:
    """Canonical fingerprint of one tail-anchor state."""
    canonical = "|".join([
        "event_log_anchor", *scope, str(batch_seq), head_fingerprint,
        str(id_max), str(event_total), prev_anchor_fingerprint])
    return hashlib.sha256(canonical.encode()).hexdigest()


def upsert_tail_anchor(session, scope: tuple, *, batch_seq: int,
                       head_fingerprint: str, id_max: int,
                       event_count: int) -> None:
    """Advance the scope tail anchor inside the batch transaction.

    Called by the writer in the same session/transaction that adds
    the batch head and its events, so anchor and batch commit or
    roll back together: the anchor can never name a batch that did
    not land, and a landed batch is never left unanchored.  Only
    flushes; the caller commits.  Idempotent for a replayed batch:
    re-anchoring the identical tail state changes nothing.

    Honest adoption of a pre-anchor log: the first anchored write
    over batches written before the anchor existed (no anchor row,
    the production state at migration) counts every existing head
    up to this batch into ``anchored_event_total`` -- never just
    the current batch, which made ``tail_anchor_problems`` report
    a false ``anchored_event_total_mismatch`` on the first write
    after migration and block a healthy live scope.  The same
    recount applies when the anchor lags the heads by more than
    this batch (heads landed while no anchored writer ran), so
    re-adoption is cumulative and exact, not incremental-blind."""
    from datetime import datetime, timezone

    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventBatchHead, MarketEventLogAnchor)
    row = (session.query(MarketEventLogAnchor)
           .filter_by(venue=scope[0], market=scope[1], symbol=scope[2])
           .first())
    if row is not None and row.anchored_batch_seq >= batch_seq:
        if row.anchored_batch_seq == batch_seq and \
                row.anchored_head_fingerprint != head_fingerprint:
            raise ValueError(
                f"event_log_anchor_conflict:{':'.join(scope)}:{batch_seq}")
        return
    prev_anchor_fp = row.anchor_fingerprint if row is not None else ""
    if row is not None and row.anchored_batch_seq == batch_seq - 1:
        # Normal contiguous advance: the adopted total is already
        # exact, so no recount scan on every write.
        event_total = row.anchored_event_total + int(event_count)
    else:
        # Adoption / re-adoption: sum the event counts of all heads
        # up to this batch.  The caller has added this batch's head
        # in this transaction (autoflush makes it visible); if a
        # caller anchors before adding the head, its declared count
        # is added instead -- either way the total names every
        # event in every head up to the anchored tail, legacy
        # heads included.
        heads = (session.query(MarketEventBatchHead.batch_seq,
                               MarketEventBatchHead.event_count,
                               MarketEventBatchHead.id_max)
                 .filter_by(venue=scope[0], market=scope[1],
                            symbol=scope[2])
                 .filter(MarketEventBatchHead.batch_seq <= batch_seq)
                 .all())
        event_total = sum(int(head.event_count) for head in heads)
        if heads:
            id_max = max(int(id_max),
                         max(int(head.id_max) for head in heads))
        if all(head.batch_seq != batch_seq for head in heads):
            event_total += int(event_count)
    # anchored_id_max is the cumulative running maximum: a
    # late-refill batch below the covered max advances seq/total
    # without regressing the anchored bound.
    if row is not None:
        id_max = max(int(id_max), int(row.anchored_id_max))
    fingerprint = anchor_fingerprint(
        scope, batch_seq=batch_seq, head_fingerprint=head_fingerprint,
        id_max=id_max, event_total=event_total,
        prev_anchor_fingerprint=prev_anchor_fp)
    if row is None:
        session.add(MarketEventLogAnchor(
            venue=scope[0], market=scope[1], symbol=scope[2],
            anchored_batch_seq=batch_seq,
            anchored_head_fingerprint=head_fingerprint,
            anchored_id_max=id_max, anchored_event_total=event_total,
            anchor_fingerprint=fingerprint,
            prev_anchor_fingerprint=prev_anchor_fp,
            updated_at=datetime.now(timezone.utc)))
    else:
        row.anchored_batch_seq = batch_seq
        row.anchored_head_fingerprint = head_fingerprint
        row.anchored_id_max = id_max
        row.anchored_event_total = event_total
        row.anchor_fingerprint = fingerprint
        row.prev_anchor_fingerprint = prev_anchor_fp
        row.updated_at = datetime.now(timezone.utc)
    session.flush()


def tail_anchor_problems(session, scope: tuple, heads: list) -> list:
    """Anchor-vs-chain problems for one scope (verify-before-use).

    ``heads`` is the scope's batch heads in batch_seq order.  Heads
    with no anchor row are the pre-anchor legacy state (batches
    written before the anchor existed, e.g. every production scope
    at migration): that is the named blocker
    ``tail_anchor_missing``, never a silently consumable chain --
    a truncated unanchored tail would otherwise look like a
    shorter valid chain and be consumed with no named barrier.
    Consumption stays blocked until the next anchored write adopts
    the legacy heads (see ``upsert_tail_anchor``) or the scope is
    otherwise verified; an empty scope has nothing to anchor and
    is not blocked.  With an anchor, the anchored batch must still
    exist with its anchored fingerprint, the anchor fingerprint
    must recompute, the cumulative event total must match, and no
    head may sit beyond the anchored tail unanchored."""
    from capitalguard.infrastructure.db.models.event_log import (
        MarketEventLogAnchor)
    row = (session.query(MarketEventLogAnchor)
           .filter_by(venue=scope[0], market=scope[1], symbol=scope[2])
           .first())
    if row is None:
        return ["tail_anchor_missing"] if heads else []
    problems = []
    if anchor_fingerprint(
            scope, batch_seq=row.anchored_batch_seq,
            head_fingerprint=row.anchored_head_fingerprint,
            id_max=row.anchored_id_max,
            event_total=row.anchored_event_total,
            prev_anchor_fingerprint=row.prev_anchor_fingerprint) \
            != row.anchor_fingerprint:
        problems.append("anchor_tampered")
    by_seq = {head.batch_seq: head for head in heads}
    anchored = by_seq.get(row.anchored_batch_seq)
    if anchored is None:
        problems.append(
            f"tail_batch_deleted:{row.anchored_batch_seq}")
    elif anchored.fingerprint != row.anchored_head_fingerprint \
            or anchored.id_max > row.anchored_id_max:
        problems.append(
            f"anchored_head_mismatch:{row.anchored_batch_seq}")
    total = sum(head.event_count for head in heads
                if head.batch_seq <= row.anchored_batch_seq)
    if total != row.anchored_event_total:
        problems.append(
            f"anchored_event_total_mismatch:{total}"
            f"!={row.anchored_event_total}")
    # Heads beyond the anchored tail are unanchored data (landed
    # while no anchored writer ran): named and blocking, exactly
    # like a missing anchor row, until an anchored write adopts
    # them -- never consumed on the strength of an older anchor.
    for head in heads:
        if head.batch_seq > row.anchored_batch_seq:
            problems.append(f"unanchored_tail_batch:{head.batch_seq}")
    return problems


class EventLogShadowWriter:
    def __init__(self, session_factory: Callable, *, enabled: bool = False,
                 enabled_provider: Optional[Callable[[], bool]] = None,
                 max_queue: int = 20000, batch_size: int = 500,
                 flush_seconds: float = 1.0,
                 max_queue_bytes: int = 16 * 1024 * 1024,
                 max_total_bytes: int = 256 * 1024 * 1024):
        self._session_factory = session_factory
        self._enabled = bool(enabled)
        self._enabled_provider = enabled_provider
        self._max_queue_bytes = max(1024, int(max_queue_bytes))
        self._max_total_bytes = max(1024, int(max_total_bytes))
        self._queued_bytes = 0
        self._pending: list = []
        self._retention_blocked = 0
        self._dropped_disabled = 0
        self._enabled_provider_failures = 0
        self._sequence_gaps = 0
        self._open_gaps: dict = {}
        self._gap_scopes: set = set()
        self._late_refills = 0
        self._out_of_order_rejected = 0
        self._chain_problems: dict = {}
        self._chain_verified_mono = 0.0
        self._chain_state: dict = {}
        self._chain_verify_thread: Optional[threading.Thread] = None
        # Two locks, never one: the run lock serializes background
        # and explicit verification cycles (held across chunk IO and
        # duty-cap sleeps, so report() must never touch it), while
        # the state lock only guards the thread reference and chain
        # state table for the atomic check/start in report() and is
        # never held across IO or sleep (reviewer 19932: one lock
        # for both parked the API loop behind a full background
        # scan whenever report() arrived mid-verification).
        self._chain_verify_run_lock = threading.RLock()
        self._chain_verify_state_lock = threading.Lock()
        self._gap_state: dict = {}
        self._retention_cache: Optional[tuple] = None
        self._retention_local_added = 0
        self._retention_refreshing = False
        self._retention_lock = threading.Lock()
        self._known_scopes: set = set()
        self._enabled_provider_failed = False
        self._batch_size = max(1, int(batch_size))
        self._flush_seconds = max(0.05, float(flush_seconds))
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self._task: Optional[asyncio.Task] = None
        # RLock: report() holds it while reading self.enabled, whose
        # provider-failure accounting takes the same lock.
        self._lock = threading.RLock()
        self._offered = 0
        self._written = 0
        self._duplicates_merged = 0
        self._conflicts = 0
        self._overflow_dropped = 0
        self._write_failures = 0
        self._last_write_error = None
        self._degraded_scopes: set = set()
        self._latencies: deque = deque(maxlen=200)
        self._started_mono = time.monotonic()
        self._approx_bytes = 0

    # -- kill switch -------------------------------------------------
    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    @property
    def enabled(self) -> bool:
        if self._enabled_provider is not None:
            try:
                enabled = bool(self._enabled_provider())
            except Exception as exc:
                # Fail closed, but never silently: count every failure
                # for the owner report and log the first of a streak
                # (this property is read on every offer/flush).
                with self._lock:
                    self._enabled_provider_failures += 1
                    first = not self._enabled_provider_failed
                    self._enabled_provider_failed = True
                if first:
                    log.warning(
                        "event_log_shadow enabled_provider failed, "
                        "shadow off: %s", type(exc).__name__)
                return False
            with self._lock:
                self._enabled_provider_failed = False
            return enabled
        return self._enabled

    # -- intake: never blocks, never raises --------------------------
    def offer(self, payload: dict, *, market: str) -> bool:
        if not self.enabled:
            return False
        try:
            event = event_from_payload(
                payload, market=market,
                receive_time_ms=int(time.time() * 1000))
            if event is None:
                return False
            size = len(event.canonical()) + 64
            with self._lock:
                if self._queued_bytes + size > self._max_queue_bytes:
                    self._overflow_dropped += 1
                    return False
                self._queued_bytes += size
            try:
                self._queue.put_nowait(event)
            except BaseException:
                with self._lock:
                    self._queued_bytes -= size
                raise
        except asyncio.QueueFull:
            with self._lock:
                self._overflow_dropped += 1
            return False
        except Exception as exc:  # shadow must never break the live path
            log.warning("event_log_shadow offer failed: %s",
                        type(exc).__name__)
            return False
        with self._lock:
            self._offered += 1
        return True

    # -- lifecycle ---------------------------------------------------
    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        if self._task is not None and not self._task.done():
            return
        loop = loop or asyncio.get_running_loop()
        self._task = loop.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            task = self._task
            self._task = None
            task.cancel()
            # Gather instead of except/pass: the writer task's own
            # cancellation is expected, any other failure is named.
            results = await asyncio.gather(task, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException) and not isinstance(
                        result, asyncio.CancelledError):
                    log.warning("event_log_shadow writer task failed: %s",
                                type(result).__name__)
        if self.enabled:
            await self.flush_once()
        else:
            # Disabled means disabled: stop() must not write.  Queued
            # events are dropped declared, never flushed behind the
            # kill switch.
            dropped = len(self._pending)
            self._pending = []
            while True:
                try:
                    self._queue.get_nowait()
                    dropped += 1
                except asyncio.QueueEmpty:
                    break
            with self._lock:
                self._dropped_disabled += dropped
                self._queued_bytes = 0

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._flush_seconds)
            if self.enabled:
                await self.flush_once()

    async def flush_once(self) -> int:
        if not self.enabled:
            return 0
        events = self._pending
        self._pending = []
        while len(events) < self._batch_size * 4:
            try:
                events.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        if not events:
            return 0
        started = time.monotonic()
        try:
            written = await asyncio.to_thread(self.write_events, events)
        except BaseException as exc:
            # No silent loss: the whole batch stays pending for the
            # next flush (re-write is idempotent per agg_id, including
            # scopes that committed before a later scope failed).
            self._pending = events + self._pending
            with self._lock:
                self._write_failures += 1
                self._last_write_error = type(exc).__name__
                self._degraded_scopes.update(
                    ":".join(e.scope) for e in events)
            log.warning("event_log_shadow write failed, batch retained: %s",
                        type(exc).__name__)
            if not isinstance(exc, Exception):
                raise
            return 0
        with self._lock:
            self._latencies.append(time.monotonic() - started)
            self._queued_bytes = max(0, self._queued_bytes - sum(
                len(e.canonical()) + 64 for e in events))
        return written

    # -- durable write (sync, one transaction per scope) -------------
    def write_events(self, events: list) -> int:
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead, MarketEventLog)

        by_scope: dict = {}
        for event in events:
            by_scope.setdefault(event.scope, []).append(event)
        total_written = 0
        for scope, scoped in by_scope.items():
            # Counters are applied only after this scope's commit:
            # a commit failure rolls back and flush_once retries the
            # retained batch, so bumping before commit counted the
            # same rejected window twice (reviewer, 2026-12-31).
            pending = {"duplicates_merged": 0, "conflicts": 0,
                       "retention_blocked": 0, "out_of_order_rejected": 0,
                       "late_refills": 0, "approx_bytes": 0,
                       "retention_bytes": 0,
                       "degraded": False, "known": False}
            accepted_intervals: list = []
            # Dedupe inside the batch, preserving delivery order; a
            # conflicting copy of the same id is named, never chosen.
            unique: dict = {}
            order: list = []
            for event in scoped:
                prior = unique.get(event.agg_id)
                if prior is None:
                    unique[event.agg_id] = event
                    order.append(event)
                elif prior.conflicts_with(event):
                    pending["conflicts"] += 1
                    pending["degraded"] = True
                    log.warning(
                        "event_log_shadow source conflict in %s", scope)
                else:
                    pending["duplicates_merged"] += 1
            local_lock = _scope_lock(scope)
            local_lock.acquire()
            session = self._session_factory()
            try:
                self._acquire_db_scope_lock(session, scope)
                existing = {
                    row.agg_id: row for row in session.query(MarketEventLog)
                    .filter_by(venue=scope[0], market=scope[1],
                               symbol=scope[2])
                    .filter(MarketEventLog.agg_id.in_(
                        [e.agg_id for e in order])).all()
                }
                fresh = []
                merged_events = []
                retention_blocked_events = []
                batch_seq = None
                for event in order:
                    row = existing.get(event.agg_id)
                    if row is None:
                        fresh.append(event)
                        continue
                    stored = MarketEvent(
                        venue=row.venue, market=row.market,
                        symbol=row.symbol, agg_id=row.agg_id,
                        price=row.price, qty=row.qty,
                        event_time_ms=row.event_time_ms,
                        receive_time_ms=row.receive_time_ms,
                        source=event.source,
                        sequence_state=row.sequence_state,
                        window_n=row.window_n, low=row.low, high=row.high,
                        event_time_end_ms=row.event_time_end_ms,
                        legs_json=row.legs_json)
                    if stored.conflicts_with(event):
                        pending["conflicts"] += 1
                        pending["degraded"] = True
                        log.warning(
                            "event_log_shadow source conflict in %s",
                            scope)
                        continue
                    sources = set(row.sources.split("+"))
                    if event.source not in sources:
                        sources.add(event.source)
                        row.sources = "+".join(sorted(sources))
                    pending["duplicates_merged"] += 1
                    merged_events.append(event)
                if fresh and self._retention_exceeded(session, fresh):
                    pending["retention_blocked"] += len(fresh)
                    retention_blocked_events = list(fresh)
                    pending["degraded"] = True
                    log.warning(
                        "event_log_shadow retention cap reached in %s; "
                        "shadow writes stopped, nothing deleted", scope)
                    fresh = []
                if fresh:
                    last_head = (session.query(MarketEventBatchHead)
                                 .filter_by(venue=scope[0], market=scope[1],
                                            symbol=scope[2])
                                 .order_by(MarketEventBatchHead.batch_seq.desc())
                                 .first())
                    # Order between batches is enforced, not assumed:
                    # a fresh interval overlapping already-covered ids
                    # (other than an exact duplicate, merged above) is
                    # rejected and named, and so is a fresh interval
                    # overlapping another fresh interval in this batch
                    # (exact ticks win over a folded window covering
                    # them).  Rejection is per event, never whole
                    # batch: raising here retained the whole batch in
                    # flush_once, so one overlapping replay window
                    # poisoned every later flush with the same
                    # ValueError and stopped the log writing at all
                    # (live, 2026-12-31).  A fresh interval landing in
                    # an open gap or below the covered minimum is a
                    # late refill, accepted and named.  Open gaps are
                    # recomputed from covered intervals after the
                    # write, so a refill that closes the last gap
                    # clears the gap degradation instead of leaving a
                    # stale marker behind; ids a rejected window
                    # would have covered stay a named open gap.
                    # Bounded coverage: only stored intervals that
                    # intersect this batch's id range can reject an
                    # event in it, so only those are read (index
                    # range on the unique key), never the whole
                    # scope.  Covered intervals are merged/disjoint,
                    # so the one interval starting at or before the
                    # event's end is the only possible overlap.
                    batch_lo = min(e.first_agg_id for e in fresh)
                    batch_hi = max(e.agg_id for e in fresh)
                    covered = self._covered_intervals(
                        session, scope, lo=batch_lo, hi=batch_hi)
                    covered_starts = [start for start, _ in covered]
                    accepted = []
                    accepted_point_ids: list = []
                    accepted_window_max_end: Optional[int] = None
                    rejected = 0
                    for event in sorted(
                            fresh,
                            key=lambda e: ((e.window_n or 1) > 1,
                                           e.first_agg_id, e.agg_id)):
                        lo, hi = event.first_agg_id, event.agg_id
                        idx = bisect.bisect_right(covered_starts, hi) - 1
                        overlaps = idx >= 0 and covered[idx][1] >= lo
                        if not overlaps and (event.window_n or 1) > 1:
                            # Windows sort after exact ticks and by
                            # start: overlap with an accepted tick is
                            # a bisect, with an accepted window the
                            # running max end decides (its start is
                            # at or before this window's start).
                            pos = bisect.bisect_left(
                                accepted_point_ids, lo)
                            overlaps = (
                                pos < len(accepted_point_ids)
                                and accepted_point_ids[pos] <= hi) or (
                                accepted_window_max_end is not None
                                and accepted_window_max_end >= lo)
                        if overlaps:
                            rejected += 1
                            continue
                        accepted.append(event)
                        accepted_intervals.append((lo, hi))
                        if (event.window_n or 1) > 1:
                            accepted_window_max_end = max(
                                accepted_window_max_end or hi, hi)
                        else:
                            # Exact ticks arrive in agg_id order.
                            accepted_point_ids.append(hi)
                    if rejected:
                        pending["out_of_order_rejected"] += rejected
                        pending["degraded"] = True
                        log.warning(
                            "event_log_shadow out-of-order intervals "
                            "rejected in %s: %s event(s) overlap "
                            "covered ids, rest of batch written",
                            scope, rejected)
                    fresh = sorted(
                        accepted,
                        key=lambda e: (e.first_agg_id, e.agg_id))
                if fresh:
                    covered_max_end = (session.query(
                        MarketEventLog.agg_id)
                        .filter_by(venue=scope[0], market=scope[1],
                                   symbol=scope[2])
                        .order_by(MarketEventLog.agg_id.desc())
                        .limit(1).scalar())
                    if covered_max_end is not None and \
                            fresh[0].first_agg_id <= covered_max_end:
                        pending["late_refills"] += 1
                        log.warning(
                            "event_log_shadow late refill in %s: "
                            "ids %s..%s", scope,
                            fresh[0].first_agg_id, fresh[-1].agg_id)
                    pending["known"] = True
                    batch_seq = (last_head.batch_seq + 1) if last_head else 1
                    prev_fp = last_head.fingerprint if last_head else ""
                    fingerprints = [e.fingerprint() for e in fresh]
                    id_min = min(e.first_agg_id for e in fresh)
                    id_max = max(e.agg_id for e in fresh)
                    for position, (event, fingerprint) in enumerate(
                            zip(fresh, fingerprints)):
                        session.add(MarketEventLog(
                            venue=event.venue, market=event.market,
                            symbol=event.symbol, agg_id=event.agg_id,
                            price=event.price, qty=event.qty,
                            event_time_ms=event.event_time_ms,
                            receive_time_ms=event.receive_time_ms,
                            sources=event.source,
                            sequence_state=event.sequence_state,
                            window_n=event.window_n, low=event.low,
                            high=event.high,
                            event_time_end_ms=event.event_time_end_ms,
                            legs_json=event.legs_json,
                            fingerprint=fingerprint,
                            batch_seq=batch_seq, position=position))
                    head_fp = batch_fingerprint(
                        scope=scope, batch_seq=batch_seq,
                        id_min=id_min, id_max=id_max,
                        event_fingerprints=fingerprints,
                        prev_fingerprint=prev_fp)
                    session.add(MarketEventBatchHead(
                        venue=scope[0], market=scope[1], symbol=scope[2],
                        batch_seq=batch_seq, id_min=id_min, id_max=id_max,
                        event_count=len(fresh),
                        fingerprint=head_fp,
                        prev_fingerprint=prev_fp))
                    # Tail anchor in the SAME transaction: batch and
                    # anchor commit or roll back together, so a later
                    # tail-batch deletion is detectable instead of
                    # leaving a shorter valid-looking chain.
                    upsert_tail_anchor(
                        session, scope, batch_seq=batch_seq,
                        head_fingerprint=head_fp, id_max=id_max,
                        event_count=len(fresh))
                    total_written += len(fresh)
                    pending["approx_bytes"] += sum(
                        len(e.canonical()) + 64 for e in fresh)
                    pending["retention_bytes"] += sum(
                        192 + len(e.legs_json or "") for e in fresh)
                # Five progress points (final audit section 5.1) in
                # this same transaction: durable Received receipts
                # for every accepted observation (merged duplicates
                # and retention-blocked events were still received;
                # overlap-rejected/conflicting copies are excluded
                # and already named degraded above), then Persisted
                # coverage for the batch just landed with its head
                # and tail anchor.  A crash keeps receipts, batch,
                # anchor and progress together or none of them.
                receipt_events = merged_events + retention_blocked_events \
                    + list(fresh)
                if receipt_events:
                    from capitalguard.application.services.\
                        evaluation_checkpoint import CheckpointKey
                    from capitalguard.application.services.\
                        progress_checkpoints import (
                            ProgressCheckpointStore, ReceiptInput)
                    progress = ProgressCheckpointStore()
                    progress_key = CheckpointKey(*scope)
                    progress.record_received(session, progress_key, [
                        ReceiptInput(
                            first_agg_id=e.first_agg_id, agg_id=e.agg_id,
                            fingerprint=e.fingerprint(),
                            source=e.source,
                            receive_time_ms=e.receive_time_ms)
                        for e in receipt_events])
                    if fresh:
                        progress.record_persisted_intervals(
                            session, progress_key,
                            [(e.first_agg_id, e.agg_id) for e in fresh],
                            batch_seq=batch_seq)
                session.commit()
                with self._lock:
                    self._duplicates_merged += pending["duplicates_merged"]
                    self._conflicts += pending["conflicts"]
                    self._retention_blocked += pending["retention_blocked"]
                    self._out_of_order_rejected += pending[
                        "out_of_order_rejected"]
                    self._late_refills += pending["late_refills"]
                    self._approx_bytes += pending["approx_bytes"]
                    if pending["degraded"]:
                        self._degraded_scopes.add(":".join(scope))
                    if pending["known"]:
                        self._known_scopes.add(scope)
                if pending["retention_bytes"]:
                    with self._retention_lock:
                        self._retention_local_added += pending[
                            "retention_bytes"]
                # Gap bookkeeping after commit must never fail the
                # committed write (a raise here would retain and
                # retry an already-landed batch as duplicates).
                try:
                    self._update_open_gaps(
                        scope, session, accepted_intervals)
                except Exception as exc:
                    log.warning(
                        "event_log_shadow gap update failed in %s: %s",
                        scope, type(exc).__name__)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
                local_lock.release()
        with self._lock:
            self._written += total_written
        return total_written

    @staticmethod
    def _covered_intervals(session, scope: tuple, *,
                           lo: Optional[int] = None,
                           hi: Optional[int] = None) -> list:
        """Merged stored intervals, bounded to [lo, hi] when given.

        Only intervals intersecting the range can overlap a batch in
        it: rows ending inside the range, plus folded windows ending
        above hi whose start reaches back into it.  The unbounded
        form remains for explicit callers; the write path always
        passes its batch range, so per-flush cost follows batch size,
        never total log size.
        """
        from sqlalchemy import and_, or_

        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLog)
        query = (session.query(MarketEventLog.agg_id,
                               MarketEventLog.window_n)
                 .filter_by(venue=scope[0], market=scope[1],
                            symbol=scope[2]))
        if lo is not None and hi is not None:
            query = query.filter(or_(
                and_(MarketEventLog.agg_id >= lo,
                     MarketEventLog.agg_id <= hi),
                and_(MarketEventLog.window_n > 1,
                     MarketEventLog.agg_id > hi,
                     MarketEventLog.agg_id
                     - MarketEventLog.window_n + 1 <= hi),
            ))
        rows = query.all()
        intervals = sorted(
            (agg_id - (window_n - 1 if type(window_n) is int
                       and window_n > 1 else 0), agg_id)
            for agg_id, window_n in rows)
        merged: list = []
        for start, end in intervals:
            if merged and start <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return merged

    @staticmethod
    def _gap_snapshot(session, scope: tuple) -> tuple:
        """(bounds, gaps) from SQL: only gap rows cross the wire.

        Stored intervals are non-overlapping by the writer's own
        acceptance invariant, so ordering by agg_id (the unique
        index) and comparing each start with the running max end
        names exactly the merged-coverage gaps.
        """
        from sqlalchemy import case, func, select

        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLog)
        start = case(
            (MarketEventLog.window_n > 1,
             MarketEventLog.agg_id - MarketEventLog.window_n + 1),
            else_=MarketEventLog.agg_id)
        scoped = (MarketEventLog.venue == scope[0],
                  MarketEventLog.market == scope[1],
                  MarketEventLog.symbol == scope[2])
        inner = select(
            start.label("start"),
            func.max(MarketEventLog.agg_id).over(
                order_by=MarketEventLog.agg_id,
                rows=(None, -1)).label("prev_max"),
        ).where(*scoped).subquery()
        gaps = [[int(prev_max) + 1, int(row_start) - 1]
                for prev_max, row_start in session.execute(
                    select(inner.c.prev_max, inner.c.start).where(
                        inner.c.prev_max.is_not(None),
                        inner.c.start > inner.c.prev_max + 1,
                    ).order_by(inner.c.start))]
        lo, hi = session.execute(
            select(func.min(start), func.max(MarketEventLog.agg_id))
            .where(*scoped)).one()
        bounds = [int(lo), int(hi)] if lo is not None else None
        return bounds, gaps

    def _publish_gaps(self, scope: tuple, gaps: list) -> None:
        previous = self._open_gaps.get(scope)
        with self._lock:
            if gaps:
                self._open_gaps[scope] = [tuple(g) for g in gaps]
                self._gap_scopes.add(":".join(scope))
            else:
                self._open_gaps.pop(scope, None)
                self._gap_scopes.discard(":".join(scope))
            self._sequence_gaps = sum(
                len(v) for v in self._open_gaps.values())
        if [tuple(g) for g in gaps] != (previous or []):
            for gap_start, gap_end in gaps:
                log.warning(
                    "event_log_shadow sequence gap in %s: ids %s..%s "
                    "not in log", scope, gap_start, gap_end)

    def _update_open_gaps(self, scope: tuple, session,
                          accepted_intervals: list) -> None:
        """Maintain open gaps without scanning the scope per flush.

        First write for a scope (and at most once a minute after,
        bounding staleness from another writer) takes the SQL gap
        snapshot in this writer thread; every other write applies
        only its own accepted intervals to the cached bounds/gaps,
        so a refill still clears its gap marker immediately.
        """
        state = self._gap_state.get(scope)
        now = time.monotonic()
        if state is None or now - state["refreshed_mono"] \
                >= _GAP_SNAPSHOT_SECONDS:
            bounds, gaps = self._gap_snapshot(session, scope)
            state = {"bounds": bounds, "gaps": gaps,
                     "refreshed_mono": now}
            self._gap_state[scope] = state
            self._publish_gaps(scope, gaps)
            return
        bounds, gaps = state["bounds"], state["gaps"]
        for lo, hi in sorted(accepted_intervals):
            if bounds is None:
                bounds = [lo, hi]
                continue
            if hi < bounds[0]:
                if hi + 1 < bounds[0]:
                    gaps.insert(0, [hi + 1, bounds[0] - 1])
                bounds[0] = lo
                continue
            if lo > bounds[1]:
                if lo > bounds[1] + 1:
                    gaps.append([bounds[1] + 1, lo - 1])
                bounds[1] = hi
                continue
            bounds[0] = min(bounds[0], lo)
            bounds[1] = max(bounds[1], hi)
            kept = []
            for gap_lo, gap_hi in gaps:
                if gap_hi < lo or gap_lo > hi:
                    kept.append([gap_lo, gap_hi])
                    continue
                if gap_lo < lo:
                    kept.append([gap_lo, lo - 1])
                if gap_hi > hi:
                    kept.append([hi + 1, gap_hi])
            gaps = kept
        state["bounds"], state["gaps"] = bounds, gaps
        self._publish_gaps(scope, gaps)

    def _refresh_open_gaps(self, scope: tuple, session) -> None:
        """Force a full SQL gap snapshot for one scope."""
        bounds, gaps = self._gap_snapshot(session, scope)
        self._gap_state[scope] = {
            "bounds": bounds, "gaps": gaps,
            "refreshed_mono": time.monotonic()}
        self._publish_gaps(scope, gaps)

    @staticmethod
    def _acquire_db_scope_lock(session, scope: tuple) -> None:
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            from sqlalchemy import text
            digest = hashlib.sha256(
                "event_log_shadow|".encode()
                + "|".join(scope).encode()).digest()
            key1 = int.from_bytes(digest[:4], "big", signed=True)
            key2 = int.from_bytes(digest[4:8], "big", signed=True)
            session.execute(
                text("SELECT pg_advisory_xact_lock(:k1, :k2)"),
                {"k1": key1, "k2": key2})

    def _retention_exceeded(self, session, fresh: list) -> bool:
        """Retention cap without aggregating the whole table per flush.

        The table aggregate is cached for a minute; bytes this
        process writes after the aggregate are added locally, so
        enforcement stays monotonic within the process and exact at
        each refresh.  Another writer's bytes inside the cache
        minute are the declared staleness bound.

        The aggregate query itself runs outside the retention lock
        (one refresher at a time; concurrent callers use the stale
        cache plus local bytes, or fail closed before the first
        aggregate lands), so no writer ever waits on a lock held
        across that IO (reviewer 19932, same defect class).
        """
        from sqlalchemy import func
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLog)
        refresh = False
        captured_local = 0
        with self._retention_lock:
            now = time.monotonic()
            stale = self._retention_cache is None or \
                now - self._retention_cache[0] \
                >= _RETENTION_CACHE_SECONDS
            if stale and not self._retention_refreshing:
                self._retention_refreshing = True
                captured_local = self._retention_local_added
                refresh = True
            elif self._retention_cache is None:
                # First aggregate still in flight elsewhere: fail
                # closed for this batch rather than wait or guess.
                return True
            else:
                retained = self._retention_cache[1] \
                    + self._retention_local_added
        if refresh:
            try:
                row = session.query(
                    func.count(MarketEventLog.id),
                    func.coalesce(func.sum(func.length(
                        func.coalesce(MarketEventLog.legs_json, ""))), 0),
                ).one()
            except BaseException:
                with self._retention_lock:
                    self._retention_refreshing = False
                raise
            total = int(row[0]) * 192 + int(row[1])
            with self._retention_lock:
                self._retention_cache = (time.monotonic(), total)
                # Bytes counted locally before the query started are
                # inside the aggregate; bytes added during it stay
                # counted (conservative if the snapshot caught them,
                # exact if it did not) until the next refresh.
                self._retention_local_added = max(
                    0, self._retention_local_added - captured_local)
                self._retention_refreshing = False
                retained = total + self._retention_local_added
        incoming = sum(len(e.canonical()) + 64 for e in fresh)
        return retained + incoming > self._max_total_bytes

    # -- chain verification ------------------------------------------
    def verify_chain(self, scope: tuple) -> dict:
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead, MarketEventLog)

        session = self._session_factory()
        try:
            heads = (session.query(MarketEventBatchHead)
                     .filter_by(venue=scope[0], market=scope[1],
                                symbol=scope[2])
                     .order_by(MarketEventBatchHead.batch_seq).all())
            problems = []
            prev_fp = ""
            expected_seq = 1
            prev_id_max = None
            out_of_order_batches = []
            for head in heads:
                if head.batch_seq != expected_seq:
                    problems.append(
                        f"missing_batch_seq:{expected_seq}")
                    expected_seq = head.batch_seq
                expected_seq += 1
                if head.prev_fingerprint != prev_fp:
                    problems.append(f"prev_link_broken:{head.batch_seq}")
                if prev_id_max is not None and head.id_min <= prev_id_max:
                    if head.id_max > prev_id_max:
                        problems.append(
                            f"batch_range_overlaps_previous:{head.batch_seq}")
                    else:
                        # Wholly below the previous head: a late
                        # refill batch, named but not a chain break.
                        out_of_order_batches.append(head.batch_seq)
                prev_id_max = max(prev_id_max or head.id_max, head.id_max)
                rows = (session.query(MarketEventLog)
                        .filter_by(venue=scope[0], market=scope[1],
                                   symbol=scope[2],
                                   batch_seq=head.batch_seq)
                        .order_by(MarketEventLog.position).all())
                if len(rows) != head.event_count:
                    problems.append(f"count_mismatch:{head.batch_seq}")
                fingerprints = []
                for row in rows:
                    event = MarketEvent(
                        venue=row.venue, market=row.market,
                        symbol=row.symbol, agg_id=row.agg_id,
                        price=row.price, qty=row.qty,
                        event_time_ms=row.event_time_ms,
                        receive_time_ms=row.receive_time_ms,
                        source="live", sequence_state=row.sequence_state,
                        window_n=row.window_n, low=row.low, high=row.high,
                        event_time_end_ms=row.event_time_end_ms,
                        legs_json=row.legs_json)
                    if event.fingerprint() != row.fingerprint:
                        problems.append(
                            f"event_tampered:{head.batch_seq}:{row.agg_id}")
                    fingerprints.append(row.fingerprint)
                recomputed = batch_fingerprint(
                    scope=scope, batch_seq=head.batch_seq,
                    id_min=head.id_min, id_max=head.id_max,
                    event_fingerprints=fingerprints,
                    prev_fingerprint=head.prev_fingerprint)
                if recomputed != head.fingerprint:
                    problems.append(f"batch_tampered:{head.batch_seq}")
                prev_fp = head.fingerprint
            problems.extend(tail_anchor_problems(session, scope, heads))
            from capitalguard.infrastructure.db.models.event_log import (
                MarketEventLogAnchor)
            anchor_row = session.query(MarketEventLogAnchor).filter_by(
                venue=scope[0], market=scope[1],
                symbol=scope[2]).first()
            # Anchored means an anchor row naming the actual tail:
            # a missing row, or heads beyond the anchored batch,
            # is unanchored data (blocked above), never claimed
            # anchored on the strength of an older row.
            anchored = anchor_row is not None and all(
                head.batch_seq <= anchor_row.anchored_batch_seq
                for head in heads)
            return {"scope": ":".join(scope), "batches": len(heads),
                    "out_of_order_batches": out_of_order_batches,
                    "ok": not problems, "problems": problems,
                    "tail_anchored": anchored,
                    # Recorded limits: a pre-anchor tail is blocked
                    # (tail_anchor_missing) until the next anchored
                    # write adopts it with its cumulative total;
                    # truncation that already happened before that
                    # adoption cannot be detected without an
                    # external reference; and whole-database write
                    # access can rewrite the anchor too -- external
                    # publication of the anchor fingerprint is the
                    # owner-decision step in the blueprint.
                    "limitations": [
                        "pre_anchor_tail_blocked_until_adopted_by_"
                        "next_anchored_write",
                        "pre_anchor_truncation_before_adoption_not_"
                        "detectable_without_external_anchor",
                        "anchor_rewritable_with_whole_database_write_"
                        "access_without_external_publication"]}
        finally:
            session.close()

    # -- background chain verification for the owner report -----------
    def _chain_state_locked(self, scope: tuple) -> dict:
        """State dict for scope; caller holds the state lock."""
        return self._chain_state.setdefault(scope, {
            "next_seq": 1, "prev_fp": "", "prev_id_max": None,
            "through_seq": 0, "problems_by_seq": {},
            "anchor_problems": [], "cycle_complete_mono": None,
            # None until a full cycle completes: unknown is never
            # rendered as anchored (owner-face anchor naming).
            "tail_anchored": None,
            "partial": None, "out_of_order_seqs": set(),
            "verify_error": None,
        })

    def _chain_state_for(self, scope: tuple) -> dict:
        with self._chain_verify_state_lock:
            return self._chain_state_locked(scope)

    @staticmethod
    def _problems_for_state(state: dict) -> list:
        problems = [problem
                    for seq in sorted(state["problems_by_seq"])
                    for problem in state["problems_by_seq"][seq]]
        problems.extend(state["anchor_problems"])
        if state["verify_error"]:
            problems.append(state["verify_error"])
        return problems

    def _publish_chain_problems(self, scope: tuple) -> None:
        # Snapshot under the short state lock (the worker publishes
        # every state-field update under the same lock, so problems
        # and progress can never be read torn or mixed across
        # heads), then publish the copy under the counters lock.
        # Locks are never nested here: state first, released, then
        # counters -- the one order every path follows.
        with self._chain_verify_state_lock:
            problems = self._problems_for_state(
                self._chain_state_locked(scope))
        with self._lock:
            if problems:
                self._chain_problems[":".join(scope)] = problems
                self._degraded_scopes.add(":".join(scope))
            else:
                self._chain_problems.pop(":".join(scope), None)

    def _record_chain_verify_failure(self, scope: tuple,
                                     exc: Exception) -> None:
        with self._chain_verify_state_lock:
            self._chain_state_locked(scope)["verify_error"] = \
                f"verify_failed:{type(exc).__name__}"
        self._publish_chain_problems(scope)

    @staticmethod
    def _chain_verify_duty_sleep(chunk_seconds: float) -> float:
        """Sleep after a chunk so verification stays at most ~5%
        of one core: sleep >= 19x the chunk's own duration, with a
        1s floor for tiny chunks (which only lowers the duty).
        No upper cap: capping the sleep at 30s silently broke the
        declared ratio for any chunk over 7.5s (reviewer 19944).
        20% of one core was two-thirds of the compact deployment's
        whole CPU quota, so background re-hashing competed with the
        live path it only audits (live 2027-01-01 slowness); the
        cycle still completes, it just yields."""
        return max(1.0, 19.0 * max(0.0, chunk_seconds))

    @staticmethod
    def _tail_anchor_problems_bounded(
            session, scope: tuple, *,
            trusted_through_batch_seq=None,
            trusted_event_total=None) -> tuple:
        """tail_anchor_problems semantics with bounded queries only.

        Returns ``(problems, tail_anchored)`` where tail_anchored
        matches verify_chain: an anchor row exists and no head sits
        beyond the anchored batch.  A tampered/mismatched anchor is
        still named in problems; anchored only states the tail is
        covered by the row, never that the row is sound."""
        from sqlalchemy import func

        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead, MarketEventLogAnchor)
        # Bound verification to the tail captured FIRST (reviewer
        # 20937, same race as count_mismatch): reading the anchor
        # first and the heads in later statements let a batch +
        # anchor committed between the reads appear as a false
        # fatal unanchored_tail_batch:N+1.  A batch committed after
        # the capture is outside this verification (the next boot /
        # cycle verifies it); a genuinely unanchored batch at or
        # below the captured tail stays named.
        captured_tail = (session.query(
            func.max(MarketEventBatchHead.batch_seq))
            .filter_by(venue=scope[0], market=scope[1],
                       symbol=scope[2]).scalar())
        row = (session.query(MarketEventLogAnchor)
               .filter_by(venue=scope[0], market=scope[1],
                          symbol=scope[2]).first())
        heads = (session.query(MarketEventBatchHead)
                 .filter_by(venue=scope[0], market=scope[1],
                            symbol=scope[2]))
        if row is None:
            return (["tail_anchor_missing"]
                    if captured_tail is not None else []), False
        problems = []
        if anchor_fingerprint(
                scope, batch_seq=row.anchored_batch_seq,
                head_fingerprint=row.anchored_head_fingerprint,
                id_max=row.anchored_id_max,
                event_total=row.anchored_event_total,
                prev_anchor_fingerprint=row.prev_anchor_fingerprint) \
                != row.anchor_fingerprint:
            problems.append("anchor_tampered")
        anchored = heads.filter(
            MarketEventBatchHead.batch_seq
            == row.anchored_batch_seq).first()
        if anchored is None:
            problems.append(
                f"tail_batch_deleted:{row.anchored_batch_seq}")
        elif anchored.fingerprint != row.anchored_head_fingerprint \
                or anchored.id_max > row.anchored_id_max:
            problems.append(
                f"anchored_head_mismatch:{row.anchored_batch_seq}")
        # Cumulative total without rescanning settled heads: a
        # caller-validated trusted horizon supplies the settled
        # total, so only heads after it sum.  Without one (first
        # boot / standalone audit) the full aggregate runs once.
        total_query = session.query(
            func.coalesce(func.sum(
                MarketEventBatchHead.event_count), 0)).filter_by(
            venue=scope[0], market=scope[1], symbol=scope[2]).filter(
            MarketEventBatchHead.batch_seq
            <= row.anchored_batch_seq)
        base_total = 0
        if trusted_through_batch_seq is not None \
                and trusted_event_total is not None \
                and trusted_through_batch_seq <= row.anchored_batch_seq:
            base_total = int(trusted_event_total)
            total_query = total_query.filter(
                MarketEventBatchHead.batch_seq
                > trusted_through_batch_seq)
        total = base_total + int(total_query.scalar() or 0)
        if total != row.anchored_event_total:
            problems.append(
                f"anchored_event_total_mismatch:{total}"
                f"!={row.anchored_event_total}")
        unanchored_query = session.query(
            MarketEventBatchHead.batch_seq).filter_by(
            venue=scope[0], market=scope[1], symbol=scope[2]).filter(
            MarketEventBatchHead.batch_seq
            > row.anchored_batch_seq)
        if captured_tail is not None:
            unanchored_query = unanchored_query.filter(
                MarketEventBatchHead.batch_seq <= captured_tail)
        unanchored = [seq for (seq,) in unanchored_query.order_by(
            MarketEventBatchHead.batch_seq).limit(101)]
        problems.extend(
            f"unanchored_tail_batch:{seq}" for seq in unanchored[:100])
        if len(unanchored) > 100:
            problems.append("unanchored_tail_batch:+more")
        return problems, not unanchored

    def _verify_chain_chunk(self, scope: tuple) -> bool:
        """Verify one bounded chunk; True when a full cycle completed.

        Same checks as verify_chain (missing seq, prev link, batch
        id-range overlap vs late refill, count, event and batch
        fingerprints, tail anchor at cycle end), spread over chunks
        so no caller or loop ever pays for the whole log at once.
        The event bound is strict: each head query fetches at most
        the chunk's remaining budget + 1 row (the +1 only proves
        more rows exist), at most _CHAIN_VERIFY_CHUNK_EVENTS rows
        are hashed per chunk, and a single head larger than the
        budget is verified across chunks from a saved partial
        offset instead of being fetched whole or skipped.  Problems
        are kept per batch_seq and replaced when a later cycle
        re-verifies that batch, so a repaired batch clears and a
        newly tampered old batch is found on the next cycle.

        All state-field updates are published under the short state
        lock in one critical section per head (or per partial /
        cycle completion); IO and hashing happen outside it, on
        local copies, so report()'s snapshot under the same lock
        is never torn or mixed across heads (reviewer 19945).
        """
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventBatchHead, MarketEventLog)
        with self._chain_verify_state_lock:
            state = self._chain_state_locked(scope)
            next_seq = state["next_seq"]
            prev_fp = state["prev_fp"]
            prev_id_max = state["prev_id_max"]
            partial = None
            if state["partial"] is not None:
                partial = {
                    "seq": state["partial"]["seq"],
                    "offset": state["partial"]["offset"],
                    "fingerprints": list(
                        state["partial"]["fingerprints"]),
                    "problems": list(state["partial"]["problems"]),
                    "out_of_order": state["partial"]["out_of_order"],
                    # Identity of the head the partial belongs to;
                    # absent on a partial saved before this field
                    # existed, which then simply restarts the head.
                    "head_fingerprint": state["partial"].get(
                        "head_fingerprint"),
                    "prev_fingerprint": state["partial"].get(
                        "prev_fingerprint"),
                    "id_min": state["partial"].get("id_min"),
                    "id_max": state["partial"].get("id_max"),
                    "event_count": state["partial"].get(
                        "event_count"),
                }
        session = self._session_factory()
        try:
            heads = (session.query(MarketEventBatchHead)
                     .filter_by(venue=scope[0], market=scope[1],
                                symbol=scope[2])
                     .filter(MarketEventBatchHead.batch_seq
                             >= next_seq)
                     .order_by(MarketEventBatchHead.batch_seq)
                     .limit(_CHAIN_VERIFY_CHUNK_HEADS).all())
            if partial is not None and (
                    not heads
                    or heads[0].batch_seq > partial["seq"]):
                # The head being verified across chunks vanished
                # (deleted after its partial was saved).  Keeping
                # the stale partial would return False here forever
                # -- the for loop never runs to clear it when no
                # later head exists -- so the cycle never reaches
                # the tail-anchor check and a deleted tail stays
                # unnamed behind eternal pending (reviewer
                # 19963/19964).  Clear it and fall through: a later
                # head names the gap as missing_batch_seq in the
                # loop below, and with no later head the anchor
                # check at cycle end runs (tail_batch_deleted when
                # the anchor covered it), while the observed
                # deletion itself is recorded as missing so an
                # unanchored tail deletion is not silently clean.
                vanished_seq = partial["seq"]
                partial = None
                with self._chain_verify_state_lock:
                    state = self._chain_state_locked(scope)
                    state["partial"] = None
                    if not heads and vanished_seq >= next_seq:
                        state["problems_by_seq"][vanished_seq] = [
                            f"missing_batch_seq:{vanished_seq}"]
                        state["out_of_order_seqs"].discard(
                            vanished_seq)
            events_done = 0
            for head in heads:
                if events_done >= _CHAIN_VERIFY_CHUNK_EVENTS:
                    break
                remaining = _CHAIN_VERIFY_CHUNK_EVENTS - events_done
                if partial is not None \
                        and partial["seq"] == head.batch_seq \
                        and partial.get("head_fingerprint") \
                        == head.fingerprint \
                        and partial.get("prev_fingerprint") \
                        == head.prev_fingerprint \
                        and partial.get("id_min") == head.id_min \
                        and partial.get("id_max") == head.id_max \
                        and partial.get("event_count") \
                        == head.event_count:
                    # Resume only the exact head the partial was
                    # saved for.  A replaced head (same seq, new
                    # identity) falls into the fresh branch below,
                    # so its prev-link/overlap checks run and its
                    # rows are re-hashed from position 0 instead of
                    # trusting the old head's prefix fingerprints.
                    problems = partial["problems"]
                    fingerprints = partial["fingerprints"]
                    offset = partial["offset"]
                    out_of_order = partial["out_of_order"]
                else:
                    partial = None
                    problems = []
                    fingerprints = []
                    offset = 0
                    out_of_order = False
                    if head.batch_seq != next_seq:
                        problems.append(
                            f"missing_batch_seq:{next_seq}")
                    if head.prev_fingerprint != prev_fp:
                        problems.append(
                            f"prev_link_broken:{head.batch_seq}")
                    if prev_id_max is not None \
                            and head.id_min <= prev_id_max:
                        if head.id_max > prev_id_max:
                            problems.append(
                                "batch_range_overlaps_previous:"
                                f"{head.batch_seq}")
                        else:
                            # Wholly below the previous head: a
                            # late refill batch, named in the
                            # report but not a chain break --
                            # exactly verify_chain's semantics.
                            out_of_order = True
                rows = (session.query(MarketEventLog)
                        .filter_by(venue=scope[0], market=scope[1],
                                   symbol=scope[2],
                                   batch_seq=head.batch_seq)
                        .order_by(MarketEventLog.position)
                        .offset(offset).limit(remaining + 1).all())
                overflow = len(rows) > remaining
                rows = rows[:remaining]
                for row in rows:
                    event = MarketEvent(
                        venue=row.venue, market=row.market,
                        symbol=row.symbol, agg_id=row.agg_id,
                        price=row.price, qty=row.qty,
                        event_time_ms=row.event_time_ms,
                        receive_time_ms=row.receive_time_ms,
                        source="live", sequence_state=row.sequence_state,
                        window_n=row.window_n, low=row.low,
                        high=row.high,
                        event_time_end_ms=row.event_time_end_ms,
                        legs_json=row.legs_json)
                    if event.fingerprint() != row.fingerprint:
                        problems.append(
                            f"event_tampered:{head.batch_seq}"
                            f":{row.agg_id}")
                    fingerprints.append(row.fingerprint)
                events_done += len(rows)
                if overflow:
                    # Budget spent mid-head: save the partial so
                    # the next chunk resumes this head at the next
                    # row; progress (through_seq) does not advance
                    # past an unverified head.  Declared limit: the
                    # partial holds this one head's fingerprints
                    # (the batch fingerprint needs them all); writer
                    # batches are at most batch_size*4 events, so a
                    # head past the chunk budget is corrupt/direct
                    # data, still verified rather than skipped.
                    partial = {
                        "seq": head.batch_seq,
                        "offset": offset + len(rows),
                        "fingerprints": fingerprints,
                        "problems": problems,
                        "out_of_order": out_of_order,
                        "head_fingerprint": head.fingerprint,
                        "prev_fingerprint": head.prev_fingerprint,
                        "id_min": head.id_min,
                        "id_max": head.id_max,
                        "event_count": head.event_count,
                    }
                    with self._chain_verify_state_lock:
                        self._chain_state_locked(scope)["partial"] = {
                            **partial,
                            "fingerprints": list(fingerprints),
                            "problems": list(problems),
                        }
                    break
                if offset + len(rows) != head.event_count:
                    problems.append(
                        f"count_mismatch:{head.batch_seq}")
                if batch_fingerprint(
                        scope=scope, batch_seq=head.batch_seq,
                        id_min=head.id_min, id_max=head.id_max,
                        event_fingerprints=fingerprints,
                        prev_fingerprint=head.prev_fingerprint) \
                        != head.fingerprint:
                    problems.append(f"batch_tampered:{head.batch_seq}")
                prev_fp = head.fingerprint
                prev_id_max = max(prev_id_max or head.id_max,
                                  head.id_max)
                next_seq = head.batch_seq + 1
                partial = None
                with self._chain_verify_state_lock:
                    state = self._chain_state_locked(scope)
                    if problems:
                        state["problems_by_seq"][head.batch_seq] = \
                            list(problems)
                    else:
                        state["problems_by_seq"].pop(
                            head.batch_seq, None)
                    if out_of_order:
                        state["out_of_order_seqs"].add(head.batch_seq)
                    else:
                        state["out_of_order_seqs"].discard(
                            head.batch_seq)
                    state["prev_fp"] = prev_fp
                    state["prev_id_max"] = prev_id_max
                    state["through_seq"] = head.batch_seq
                    state["next_seq"] = next_seq
                    state["partial"] = None
                    state["verify_error"] = None
            self._publish_chain_problems(scope)
            if partial is not None:
                return False
            if len(heads) == _CHAIN_VERIFY_CHUNK_HEADS and \
                    events_done < _CHAIN_VERIFY_CHUNK_EVENTS:
                return False
            # Chunk drained the heads visible at its start; the cycle
            # is complete only if no head sits beyond the cursor.
            beyond = (session.query(MarketEventBatchHead.batch_seq)
                      .filter_by(venue=scope[0], market=scope[1],
                                 symbol=scope[2])
                      .filter(MarketEventBatchHead.batch_seq
                              >= next_seq)
                      .limit(1).first())
            if beyond is not None:
                return False
            anchor_problems, tail_anchored = \
                self._tail_anchor_problems_bounded(session, scope)
            complete_mono = time.monotonic()
            with self._chain_verify_state_lock:
                state = self._chain_state_locked(scope)
                state["anchor_problems"] = anchor_problems
                state["tail_anchored"] = tail_anchored
                state["cycle_complete_mono"] = complete_mono
                state["verify_error"] = None
                # Next cycle re-verifies from the first batch.
                state["next_seq"] = 1
                state["prev_fp"] = ""
                state["prev_id_max"] = None
                state["partial"] = None
                self._chain_verified_mono = complete_mono
            self._publish_chain_problems(scope)
            return True
        finally:
            session.close()

    def run_chain_verification_once(self) -> None:
        """One full verification cycle per known scope, synchronously.

        For explicit callers and tests only; report() never calls
        this -- it starts the duty-capped background thread instead.
        """
        with self._lock:
            scopes = sorted(self._known_scopes)
        with self._chain_verify_run_lock:
            for scope in scopes:
                try:
                    while not self._verify_chain_chunk(scope):
                        pass
                except Exception as exc:
                    self._record_chain_verify_failure(scope, exc)

    def _chain_verification_worker(self, scopes: list) -> None:
        # The run lock is held across chunk IO and duty-cap sleeps;
        # only verification cycles ever wait on it, never report().
        with self._chain_verify_run_lock:
            self._chain_verification_worker_locked(scopes)

    def _chain_verification_worker_locked(self, scopes: list) -> None:
        try:
            for scope in scopes:
                while True:
                    started = time.monotonic()
                    try:
                        complete = self._verify_chain_chunk(scope)
                    except Exception as exc:
                        self._record_chain_verify_failure(scope, exc)
                        break
                    if complete:
                        break
                    # Duty cap: verification may use at most ~5%
                    # of one core, however large the log grows or
                    # however long one chunk takes (no sleep cap
                    # that would break the ratio, reviewer 19944).
                    chunk_seconds = time.monotonic() - started
                    time.sleep(
                        self._chain_verify_duty_sleep(chunk_seconds))
        finally:
            # Short state lock only, and only clear our own
            # reference: a successor thread must never be erased.
            with self._chain_verify_state_lock:
                if self._chain_verify_thread is \
                        threading.current_thread():
                    self._chain_verify_thread = None

    def _maybe_start_chain_verification(self) -> None:
        """Atomic non-blocking check/start for report().

        Takes only the short state lock, which no verification
        cycle holds across IO or sleep, so a report arriving
        mid-scan returns at once instead of parking the API loop
        behind the whole scan (reviewer 19932).  Exactly one
        worker: the thread reference is assigned and started
        inside the same critical section that checks it.
        """
        with self._lock:
            scopes = sorted(self._known_scopes)
        if not scopes:
            return
        with self._chain_verify_state_lock:
            if self._chain_verify_thread is not None and \
                    self._chain_verify_thread.is_alive():
                return
            now = time.monotonic()
            if now - self._chain_verified_mono \
                    < _CHAIN_VERIFY_INTERVAL_SECONDS and \
                    self._chain_state:
                return
            self._chain_verified_mono = now
            thread = threading.Thread(
                target=self._chain_verification_worker,
                args=(scopes,),
                name="event-log-chain-verify", daemon=True)
            self._chain_verify_thread = thread
            thread.start()

    # -- owner report --------------------------------------------------
    def report(self) -> dict:
        # Chain verification is wired, not dead code, but it never
        # runs on the caller's thread: report() is called from the
        # API event loop (feed-evidence snapshot) and /ops_status,
        # and re-hashing the whole log there parked both for tens of
        # seconds (2026-12-31).  It starts the bounded background
        # verifier at most once a minute and names the last known
        # problems plus verification progress (tail deletion remains
        # the recorded limitation).
        self._maybe_start_chain_verification()
        # Snapshot verification progress under the short state lock
        # (never the run lock a scan holds across IO/sleep), and
        # read the enabled provider outside the counters lock so a
        # slow provider cannot park offer()/report() behind it.
        # One coherent snapshot: pending, progress, problems and
        # late-refill batches all derive from the same state under
        # the same lock acquisition, so a report mid-cycle can
        # never mix one head's progress with another's problems.
        with self._chain_verify_state_lock:
            verify_pending = bool(
                self._chain_verify_thread is not None
                and self._chain_verify_thread.is_alive())
            chain_progress = [
                (":".join(scope), state["through_seq"],
                 state["cycle_complete_mono"],
                 sorted(state["out_of_order_seqs"]),
                 state.get("tail_anchored"))
                for scope, state in self._chain_state.items()]
            chain_problems = {
                ":".join(scope): problems
                for scope, state in self._chain_state.items()
                if (problems := self._problems_for_state(state))}
        enabled = self.enabled
        with self._lock:
            latencies = sorted(self._latencies)
            p95 = (latencies[min(len(latencies) - 1,
                                 int(len(latencies) * 0.95))]
                   if latencies else None)
            elapsed = max(1.0, time.monotonic() - self._started_mono)
            return {
                "enabled": enabled,
                "offered": self._offered,
                "written": self._written,
                "queued": self._queue.qsize(),
                "duplicates_merged": self._duplicates_merged,
                "conflicts": self._conflicts,
                "overflow_dropped": self._overflow_dropped,
                "pending_retained": len(self._pending),
                "queued_bytes": self._queued_bytes,
                "max_queue_bytes": self._max_queue_bytes,
                "max_total_bytes": self._max_total_bytes,
                "retention_blocked": self._retention_blocked,
                "dropped_disabled": self._dropped_disabled,
                "enabled_provider_failures":
                    self._enabled_provider_failures,
                "write_failures": self._write_failures,
                "last_write_error": self._last_write_error,
                "sequence_gaps": self._sequence_gaps,
                "open_gaps": {":".join(k): [list(g) for g in v]
                              for k, v in self._open_gaps.items()},
                "late_refills": self._late_refills,
                "out_of_order_rejected": self._out_of_order_rejected,
                "chain_problems": chain_problems,
                "chain_verification": {
                    "pending": verify_pending,
                    "through_batch_seq": {
                        key: through
                        for key, through, _, _, _ in chain_progress},
                    "cycle_complete_age_seconds": {
                        key: (round(time.monotonic() - complete_mono, 1)
                              if complete_mono else None)
                        for key, _, complete_mono, _, _
                        in chain_progress},
                    # Per-scope tail anchor state from the last
                    # completed cycle; None before the first cycle
                    # completes -- never assumed anchored.
                    "tail_anchored": {
                        key: anchored if type(anchored) is bool
                        else None
                        for key, _, _, _, anchored in chain_progress},
                    "out_of_order_batches": {
                        key: seqs
                        for key, _, _, seqs, _ in chain_progress
                        if seqs},
                },
                "degraded_scopes": sorted(
                    self._degraded_scopes | self._gap_scopes),
                "write_p95_seconds": (round(p95, 4) if p95 is not None
                                      else None),
                "approx_daily_growth_bytes": int(
                    self._approx_bytes / elapsed * 86400),
            }


# Public bounded form for boot/recovery callers: same semantics as
# tail_anchor_problems without loading every head into memory.
tail_anchor_problems_bounded = (
    EventLogShadowWriter._tail_anchor_problems_bounded)
