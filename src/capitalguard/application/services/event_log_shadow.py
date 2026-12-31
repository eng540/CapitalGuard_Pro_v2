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
"""
from __future__ import annotations

import asyncio
import logging
import hashlib
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from capitalguard.domain.market_event import (
    MarketEvent, batch_fingerprint, event_from_payload)

log = logging.getLogger(__name__)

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
                               MarketEventBatchHead.event_count)
                 .filter_by(venue=scope[0], market=scope[1],
                            symbol=scope[2])
                 .filter(MarketEventBatchHead.batch_seq <= batch_seq)
                 .all())
        event_total = sum(int(head.event_count) for head in heads)
        if all(head.batch_seq != batch_seq for head in heads):
            event_total += int(event_count)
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
            or anchored.id_max != row.anchored_id_max:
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
                       "degraded": False, "known": False}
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
                    covered = self._covered_intervals(session, scope)
                    accepted_intervals = list(covered)
                    accepted = []
                    rejected = 0
                    for event in sorted(
                            fresh,
                            key=lambda e: ((e.window_n or 1) > 1,
                                           e.first_agg_id, e.agg_id)):
                        if any(event.first_agg_id <= cov_end and
                               event.agg_id >= cov_start
                               for cov_start, cov_end
                               in accepted_intervals):
                            rejected += 1
                            continue
                        accepted.append(event)
                        accepted_intervals.append(
                            (event.first_agg_id, event.agg_id))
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
                    if covered and fresh[0].first_agg_id <= covered[-1][1]:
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
                    for position, event in enumerate(fresh):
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
                            fingerprint=event.fingerprint(),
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
                self._refresh_open_gaps(scope, session)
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
    def _covered_intervals(session, scope: tuple) -> list:
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLog)
        rows = (session.query(MarketEventLog.agg_id,
                              MarketEventLog.window_n)
                .filter_by(venue=scope[0], market=scope[1],
                           symbol=scope[2]).all())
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

    def _refresh_open_gaps(self, scope: tuple, session) -> None:
        covered = self._covered_intervals(session, scope)
        gaps = [(covered[i][1] + 1, covered[i + 1][0] - 1)
                for i in range(len(covered) - 1)
                if covered[i + 1][0] > covered[i][1] + 1]
        with self._lock:
            if gaps:
                self._open_gaps[scope] = gaps
                self._gap_scopes.add(":".join(scope))
            else:
                self._open_gaps.pop(scope, None)
                self._gap_scopes.discard(":".join(scope))
            self._sequence_gaps = sum(
                len(v) for v in self._open_gaps.values())
        for gap_start, gap_end in gaps:
            log.warning(
                "event_log_shadow sequence gap in %s: ids %s..%s "
                "not in log", scope, gap_start, gap_end)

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
        from sqlalchemy import func
        from capitalguard.infrastructure.db.models.event_log import (
            MarketEventLog)
        row = session.query(
            func.count(MarketEventLog.id),
            func.coalesce(func.sum(func.length(
                func.coalesce(MarketEventLog.legs_json, ""))), 0),
        ).one()
        retained = int(row[0]) * 192 + int(row[1])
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

    # -- owner report --------------------------------------------------
    def report(self) -> dict:
        # Chain verification is wired, not dead code: owner report
        # verifies known scopes at most once a minute and names any
        # problem (tail deletion remains the recorded limitation).
        now_mono = time.monotonic()
        if now_mono - self._chain_verified_mono >= 60.0 and self._known_scopes:
            self._chain_verified_mono = now_mono
            for scope in sorted(self._known_scopes):
                try:
                    result = self.verify_chain(scope)
                except Exception as exc:
                    result = {"ok": False,
                              "problems": [f"verify_failed:{type(exc).__name__}"]}
                with self._lock:
                    if result.get("problems"):
                        self._chain_problems[":".join(scope)] = result["problems"]
                        self._degraded_scopes.add(":".join(scope))
                    else:
                        self._chain_problems.pop(":".join(scope), None)
        with self._lock:
            latencies = sorted(self._latencies)
            p95 = (latencies[min(len(latencies) - 1,
                                 int(len(latencies) * 0.95))]
                   if latencies else None)
            elapsed = max(1.0, time.monotonic() - self._started_mono)
            return {
                "enabled": self.enabled,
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
                "chain_problems": dict(self._chain_problems),
                "degraded_scopes": sorted(
                    self._degraded_scopes | self._gap_scopes),
                "write_p95_seconds": (round(p95, 4) if p95 is not None
                                      else None),
                "approx_daily_growth_bytes": int(
                    self._approx_bytes / elapsed * 86400),
            }
