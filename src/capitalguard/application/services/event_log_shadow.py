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
        self._batch_size = max(1, int(batch_size))
        self._flush_seconds = max(0.05, float(flush_seconds))
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self._task: Optional[asyncio.Task] = None
        self._lock = threading.Lock()
        self._offered = 0
        self._written = 0
        self._duplicates_merged = 0
        self._conflicts = 0
        self._overflow_dropped = 0
        self._write_failures = 0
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
                return bool(self._enabled_provider())
            except Exception:
                return False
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
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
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
                self._degraded_scopes.update(
                    ":".join(e.scope) for e in events)
            log.warning("event_log_shadow write failed, batch retained: %s",
                        type(exc).__name__)
            if isinstance(exc, asyncio.CancelledError):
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
                    self._note_conflict(scope)
                else:
                    with self._lock:
                        self._duplicates_merged += 1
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
                        self._note_conflict(scope)
                        continue
                    sources = set(row.sources.split("+"))
                    if event.source not in sources:
                        sources.add(event.source)
                        row.sources = "+".join(sorted(sources))
                    with self._lock:
                        self._duplicates_merged += 1
                if fresh and self._retention_exceeded(session, fresh):
                    with self._lock:
                        self._retention_blocked += len(fresh)
                        self._degraded_scopes.add(":".join(scope))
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
                    session.add(MarketEventBatchHead(
                        venue=scope[0], market=scope[1], symbol=scope[2],
                        batch_seq=batch_seq, id_min=id_min, id_max=id_max,
                        event_count=len(fresh),
                        fingerprint=batch_fingerprint(
                            scope=scope, batch_seq=batch_seq,
                            id_min=id_min, id_max=id_max,
                            event_fingerprints=fingerprints,
                            prev_fingerprint=prev_fp),
                        prev_fingerprint=prev_fp))
                    total_written += len(fresh)
                    with self._lock:
                        self._approx_bytes += sum(
                            len(e.canonical()) + 64 for e in fresh)
                session.commit()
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

    def _note_conflict(self, scope: tuple) -> None:
        with self._lock:
            self._conflicts += 1
            self._degraded_scopes.add(":".join(scope))
        log.warning("event_log_shadow source conflict in %s", scope)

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
            for head in heads:
                if head.batch_seq != expected_seq:
                    problems.append(
                        f"missing_batch_seq:{expected_seq}")
                    expected_seq = head.batch_seq
                expected_seq += 1
                if head.prev_fingerprint != prev_fp:
                    problems.append(f"prev_link_broken:{head.batch_seq}")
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
            return {"scope": ":".join(scope), "batches": len(heads),
                    "ok": not problems, "problems": problems,
                    # Recorded limit: deleting the TAIL batch (head and
                    # its events) leaves a shorter valid chain, so
                    # verify_chain cannot detect it without an external
                    # anchor (owner-held head fingerprint / count).
                    "limitations": [
                        "tail_batch_deletion_not_detected_"
                        "without_external_anchor"]}
        finally:
            session.close()

    # -- owner report --------------------------------------------------
    def report(self) -> dict:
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
                "write_failures": self._write_failures,
                "degraded_scopes": sorted(self._degraded_scopes),
                "write_p95_seconds": (round(p95, 4) if p95 is not None
                                      else None),
                "approx_daily_growth_bytes": int(
                    self._approx_bytes / elapsed * 86400),
            }
