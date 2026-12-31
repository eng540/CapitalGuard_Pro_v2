"""Architecture phase 3: path partitioning platform x market x symbol.

Blueprint section 3.3: an independent path per symbol and market --
its reception, queue, worker, markers and degradation.  One symbol's
fall must not stop the rest; order inside a path is guaranteed and
paths run in parallel.

Where this sits: at the PriceStreamer delivery point, between the
venue clients and the AlertService router queue.  Before this layer
``_handle_price`` awaited ``price_queue.put`` directly, so a full
router queue blocked the venue client's callback and stalled every
symbol on that venue behind one backlog.  Now each path
(platform x market x symbol) owns a bounded queue and one forwarder
task; offering a payload never blocks the caller:

* Uncongested path: the payload is delivered to the router queue
  immediately (``put_nowait``), exactly the pre-partition behaviour
  and ordering.
* Congested path: payloads queue in per-path FIFO and that path's
  forwarder drains them as the router frees slots.  Other paths keep
  offering and delivering meanwhile.
* Saturation is never silent.  A live tick beyond the per-path or
  global byte bound is dropped, the path is degraded (owner face)
  and a resync from the dropped agg_id is requested, so the gap is
  backfilled and replayed instead of silently continuing.  A replay
  payload beyond the bound is refused the same way: the resync
  re-fetches its interval, so evidence is re-recovered, not lost.
  Control payloads (resync_start/done, unsubscribed) delimit
  evaluation windows and are accepted into the same FIFO beyond the
  tick bound, under their own hard cap.
* Worker crash isolation and redistribution: a forwarder that raises
  is restarted by the supervisor for that path alone, owning the
  same FIFO, so queued payloads keep their order and other paths
  never notice.  A forwarder that exits outright (cancelled or an
  unexpected error) with payloads still queued is likewise
  restarted by the supervisor without waiting for a future offer;
  repeated exits quarantine the path instead of spinning.  The
  in-flight payload counts against the per-path and global bounds
  until its disposition, never excluded from them.  The in-flight payload of a crashed forwarder is
  not acked as delivered: the path degrades and a resync from its
  agg_id is requested.  Repeated crashes inside a window quarantine
  the path (offers refused by name, resync requested) while the
  rest keep flowing; after the cooldown the path is redistributed
  to a fresh forwarder.  Each forwarder carries the partition
  generation it started with; a stale generation that somehow
  survives exits instead of double-delivering.
* Platform dimension: only the governing platform's paths forward
  to evaluation.  Another platform's ticks for the same
  market/symbol form their own partition and are held as a named
  diagnostic witness, never evaluated (the analyst's platform
  governs creation/price/tracking; a second venue is a witness,
  not event evidence).

No lifecycle rule changes here: payloads are delivered unchanged,
in per-path order, to the same router queue as before.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Optional

log = logging.getLogger(__name__)

DEFAULT_PLATFORM = "binance"
CONTROL_LANE_HARD_CAP = 10000


@dataclass(frozen=True)
class PathKey:
    platform: str
    market: str
    symbol: str

    def __str__(self) -> str:
        return f"{self.platform}:{self.market}:{self.symbol}"

    @property
    def legacy_key(self) -> str:
        """The symbol:market key the existing index/router use."""
        return f"{self.symbol}:{self.market}"


def path_key_for(payload: Any, *, default_platform: str = DEFAULT_PLATFORM,
                 source_market: Optional[str] = None) -> Optional[PathKey]:
    if not isinstance(payload, dict):
        return None
    symbol = str(payload.get("symbol") or "").upper()
    if not symbol:
        return None
    platform = str(payload.get("platform") or default_platform).lower()
    market = str(payload.get("market") or source_market or "Futures")
    return PathKey(platform=platform, market=market, symbol=symbol)


def _estimate_bytes(payload: Any, cap: int) -> int:
    """Bounded size estimate; stops counting past ``cap``."""
    total = 64
    stack = [payload]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            total += 64 + 32 * len(item)
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            total += 32 + 16 * len(item)
            stack.extend(item)
        elif isinstance(item, str):
            total += 49 + len(item)
        elif isinstance(item, (int, float)):
            total += 28
        else:
            total += 32
        if total > cap:
            return total
    return total


@dataclass
class _Partition:
    key: PathKey
    queue: Deque[Any] = field(default_factory=deque)
    queued_tick_count: int = 0
    queued_bytes: int = 0
    control_count: int = 0
    inflight: Any = None
    inflight_bytes: int = 0
    forwarder: Optional[asyncio.Task] = None
    generation: int = 0
    degraded: bool = False
    degraded_reason: Optional[str] = None
    crashes: int = 0
    crash_times: Deque[float] = field(default_factory=deque)
    restarts: int = 0
    quarantined_until: float = 0.0
    quarantine_resync_requested: bool = False
    delivered: int = 0
    dropped_live: int = 0
    refused_replay: int = 0
    refused_quarantined: int = 0
    refused_control: int = 0
    witness_held: int = 0
    resync_requests: int = 0
    resync_request_failures: int = 0
    last_crash: Optional[str] = None


class PathPartitionSupervisor:
    """Per-path bounded queues + forwarders into one sink queue."""

    def __init__(self, sink: asyncio.Queue, *,
                 governing_platform: str = DEFAULT_PLATFORM,
                 max_queue_per_path: int = 1000,
                 max_bytes_per_path: int = 8 * 1024 * 1024,
                 max_total_bytes: int = 64 * 1024 * 1024,
                 crash_cap: int = 3,
                 crash_window_seconds: float = 60.0,
                 quarantine_seconds: float = 30.0,
                 restart_backoff_seconds: float = 0.05,
                 resync_requester: Optional[Callable[[PathKey, Any], Any]] = None,
                 clock: Callable[[], float] = time.monotonic):
        self._sink = sink
        self._governing = governing_platform.lower()
        self._max_queue = max_queue_per_path
        self._max_path_bytes = max_bytes_per_path
        self._max_total_bytes = max_total_bytes
        self._crash_cap = crash_cap
        self._crash_window = crash_window_seconds
        self._quarantine_seconds = quarantine_seconds
        self._restart_backoff = restart_backoff_seconds
        self._resync_requester = resync_requester
        self._clock = clock
        self._partitions: Dict[PathKey, _Partition] = {}
        self._total_queued_bytes = 0
        self._unrouted_dropped = 0
        self._stopped = False

    # -- offering ----------------------------------------------------

    def offer(self, payload: Any, *,
              source_market: Optional[str] = None) -> str:
        """Non-blocking delivery offer; returns the named disposition."""
        key = path_key_for(payload, default_platform=self._governing,
                           source_market=source_market)
        if key is None:
            try:
                self._sink.put_nowait(payload)
                return "delivered_now"
            except asyncio.QueueFull:
                self._unrouted_dropped += 1
                log.error("path_partitions: unrouted payload dropped, "
                          "sink full")
                return "unrouted_dropped"
        part = self._partitions.get(key)
        if part is None:
            part = self._partitions[key] = _Partition(key=key)
        if key.platform != self._governing:
            part.witness_held += 1
            return "witness_held"
        is_control = isinstance(payload, dict) and bool(payload.get("control"))
        now = self._clock()
        if part.quarantined_until > now and not is_control:
            part.refused_quarantined += 1
            if not part.quarantine_resync_requested:
                part.quarantine_resync_requested = True
                self._request_resync(part, payload)
            return "refused_quarantined"
        # Uncongested fast path: identical delivery to the
        # pre-partition awaited put, without ever blocking the caller.
        if not part.queue and part.inflight is None \
                and part.quarantined_until <= now:
            try:
                self._sink.put_nowait(payload)
                part.delivered += 1
                self._note_delivered(part, payload)
                return "delivered_now"
            except asyncio.QueueFull:
                # Congested sink: queue in this path's FIFO below;
                # the offer itself never blocks the venue callback.
                log.debug("path_partitions: %s sink full, queueing "
                          "in path FIFO", key)
        if is_control:
            if part.control_count >= CONTROL_LANE_HARD_CAP:
                part.refused_control += 1
                self._degrade(part, "control_lane_overflow")
                log.error("path_partitions: %s control lane overflow, "
                          "control refused by name", key)
                return "refused_control"
            part.queue.append(payload)
            part.control_count += 1
            self._ensure_forwarder(part)
            return "control_queued"
        size = _estimate_bytes(payload, self._max_path_bytes)
        # The in-flight payload is still held memory awaiting the
        # sink: it counts against the per-path count/byte bounds and
        # the global byte bound, never excluded from them.
        inflight_ticks = 1 if part.inflight_bytes else 0
        if part.queued_tick_count + inflight_ticks >= self._max_queue \
                or part.queued_bytes + part.inflight_bytes + size \
                > self._max_path_bytes \
                or self._total_queued_bytes + size > self._max_total_bytes:
            is_replay = isinstance(payload, dict) and bool(payload.get("replay"))
            if is_replay:
                part.refused_replay += 1
                disposition = "refused_replay_overflow"
            else:
                part.dropped_live += 1
                disposition = "dropped_saturation"
            self._degrade(part, disposition)
            self._request_resync(part, payload)
            log.error("path_partitions: %s %s (queued=%d bytes=%d "
                      "total_bytes=%d); path degraded, resync requested",
                      key, disposition, part.queued_tick_count,
                      part.queued_bytes, self._total_queued_bytes)
            return disposition
        part.queue.append(payload)
        part.queued_tick_count += 1
        part.queued_bytes += size
        self._total_queued_bytes += size
        self._ensure_forwarder(part)
        return "queued"

    # -- forwarder worker ---------------------------------------------

    def _start_forwarder(self, part: _Partition,
                         loop: asyncio.AbstractEventLoop) -> None:
        part.generation += 1
        generation = part.generation
        task = loop.create_task(
            self._forward_loop(part, generation),
            name=f"path-partition:{part.key}:g{generation}")
        part.forwarder = task
        task.add_done_callback(
            lambda done, p=part, g=generation:
            self._forwarder_exited(p, g, done))

    def _forwarder_exited(self, part: _Partition, generation: int,
                          task: asyncio.Task) -> None:
        """Supervisor: a forwarder that exited with payloads still in
        its FIFO is restarted for that path alone -- leftovers never
        wait for a future offer to revive the worker.  Repeated
        exits inside the crash window quarantine the path instead of
        spinning."""
        if self._stopped or part.forwarder is not task \
                or generation != part.generation:
            return  # shutdown, superseded, or a newer generation owns it
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                part.last_crash = type(exc).__name__
        if not part.queue:
            return  # drained normally; next offer starts a forwarder
        now = self._clock()
        part.crash_times.append(now)
        while part.crash_times \
                and now - part.crash_times[0] > self._crash_window:
            part.crash_times.popleft()
        part.restarts += 1
        if len(part.crash_times) >= self._crash_cap:
            part.quarantined_until = now + self._quarantine_seconds
            part.quarantine_resync_requested = True
            self._degrade(part, "forwarder_exit_quarantine")
            log.error("path_partitions: %s forwarder exited with %d "
                      "queued payloads %d times in %.0fs; quarantined, "
                      "other paths continue", part.key, len(part.queue),
                      len(part.crash_times), self._crash_window)
        else:
            log.error("path_partitions: %s forwarder exited with %d "
                      "queued payloads; supervisor restarting it for "
                      "this path alone", part.key, len(part.queue))
        try:
            loop = task.get_loop()
            if self._restart_backoff > 0:
                loop.call_later(self._restart_backoff,
                                self._ensure_forwarder, part)
            else:
                self._ensure_forwarder(part)
        except RuntimeError as exc:
            log.error("path_partitions: %s supervisor restart failed "
                      "(%s); path stays degraded with %d queued",
                      part.key, type(exc).__name__, len(part.queue))
            self._degrade(part, "forwarder_restart_failed")

    def _ensure_forwarder(self, part: _Partition) -> None:
        if self._stopped:
            return
        task = part.forwarder
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # attach() starts forwarders when a loop exists
        self._start_forwarder(part, loop)

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start forwarders for anything queued before a loop existed."""
        for part in list(self._partitions.values()):
            if part.queue and (part.forwarder is None
                               or part.forwarder.done()):
                self._start_forwarder(part, loop)

    async def _forward_loop(self, part: _Partition,
                            generation: int) -> None:
        while part.queue:
            if generation != part.generation:
                log.warning("path_partitions: %s stale forwarder "
                            "generation %d exits (current %d)",
                            part.key, generation, part.generation)
                return
            if part.quarantined_until > self._clock():
                await self._wait_out_quarantine(part, generation)
                continue
            payload = part.queue[0]
            is_control = isinstance(payload, dict) \
                and bool(payload.get("control"))
            # In-flight stays inside every bound until disposition:
            # queued accounting moves to inflight, the global held
            # total only drops on delivery or crash, and the control
            # count likewise only drops then.
            size = 0 if is_control else _estimate_bytes(
                payload, self._max_path_bytes)
            part.queue.popleft()
            if not is_control:
                part.queued_tick_count -= 1
                part.queued_bytes -= size
                part.inflight_bytes = size
            part.inflight = payload
            try:
                await self._sink.put(payload)
            except asyncio.CancelledError:
                # Shutdown/cancel is not delivery: the payload goes
                # back to the head of its own FIFO, named by the
                # restart that will own it; accounting moves back
                # with it, never double-counted.
                part.queue.appendleft(payload)
                if not is_control:
                    part.queued_tick_count += 1
                    part.queued_bytes += size
                    part.inflight_bytes = 0
                part.inflight = None
                raise
            except Exception as exc:  # worker crash: isolate this path
                part.inflight = None
                if is_control:
                    part.control_count -= 1
                else:
                    part.inflight_bytes = 0
                    self._total_queued_bytes -= size
                self._on_forwarder_crash(part, payload, exc)
                if part.quarantined_until > self._clock():
                    await self._wait_out_quarantine(part, generation)
                elif self._restart_backoff > 0:
                    await asyncio.sleep(self._restart_backoff)
                continue
            part.inflight = None
            if is_control:
                part.control_count -= 1
            else:
                part.inflight_bytes = 0
                self._total_queued_bytes -= size
            part.delivered += 1
            self._note_delivered(part, payload)

    async def _wait_out_quarantine(self, part: _Partition,
                                   generation: int) -> None:
        remaining = part.quarantined_until - self._clock()
        if remaining > 0:
            await asyncio.sleep(min(remaining, 1.0))
        if part.quarantined_until <= self._clock() \
                and generation == part.generation:
            part.quarantine_resync_requested = False
            part.restarts += 1
            log.warning("path_partitions: %s quarantine ended, path "
                        "redistributed to its forwarder", part.key)

    def _on_forwarder_crash(self, part: _Partition, payload: Any,
                            exc: BaseException) -> None:
        now = self._clock()
        part.crashes += 1
        part.last_crash = type(exc).__name__
        part.crash_times.append(now)
        while part.crash_times \
                and now - part.crash_times[0] > self._crash_window:
            part.crash_times.popleft()
        self._degrade(part, f"forwarder_crash:{type(exc).__name__}")
        # The in-flight payload is not proven delivered; recovery
        # re-fetches from its agg_id instead of acking it.
        self._request_resync(part, payload)
        if len(part.crash_times) >= self._crash_cap:
            part.quarantined_until = now + self._quarantine_seconds
            part.quarantine_resync_requested = True
            log.error("path_partitions: %s quarantined after %d "
                      "forwarder crashes in %.0fs; other paths "
                      "continue", part.key, len(part.crash_times),
                      self._crash_window)
        else:
            part.restarts += 1
            log.error("path_partitions: %s forwarder crashed (%s); "
                      "path redistributed to a replacement forwarder, "
                      "queued FIFO preserved", part.key,
                      type(exc).__name__)

    # -- helpers -------------------------------------------------------

    def _degrade(self, part: _Partition, reason: str) -> None:
        part.degraded = True
        part.degraded_reason = reason

    def _note_delivered(self, part: _Partition, payload: Any) -> None:
        if isinstance(payload, dict) and payload.get("control") in (
                "resync_done", "unsubscribed"):
            # The ordered recovery cycle completed through this path;
            # its partition degradation lifts with it.
            part.degraded = False
            part.degraded_reason = None
            part.crash_times.clear()

    def _request_resync(self, part: _Partition, payload: Any) -> None:
        agg_id = payload.get("agg_id") if isinstance(payload, dict) else None
        part.resync_requests += 1
        if self._resync_requester is None:
            part.resync_request_failures += 1
            log.error("path_partitions: %s resync needed from agg_id "
                      "%s but no requester is wired", part.key, agg_id)
            return
        try:
            accepted = self._resync_requester(part.key, agg_id)
        except Exception as exc:
            part.resync_request_failures += 1
            log.error("path_partitions: %s resync request raised %s",
                      part.key, type(exc).__name__)
            return
        if accepted is not True:
            part.resync_request_failures += 1
            log.error("path_partitions: %s resync request not "
                      "accepted (agg_id %s); path stays degraded",
                      part.key, agg_id)

    def stop(self) -> None:
        self._stopped = True
        for part in list(self._partitions.values()):
            task = part.forwarder
            if task is not None and not task.done():
                task.cancel()

    def report(self) -> dict:
        now = self._clock()
        paths = {}
        for key, part in sorted(self._partitions.items(),
                                key=lambda kv: str(kv[0])):
            paths[str(key)] = {
                "platform": key.platform,
                "market": key.market,
                "symbol": key.symbol,
                "queued": len(part.queue),
                "queued_bytes": part.queued_bytes,
                "inflight": part.inflight is not None,
                "inflight_bytes": part.inflight_bytes,
                "held_bytes": part.queued_bytes + part.inflight_bytes,
                "degraded": part.degraded,
                "degraded_reason": part.degraded_reason,
                "quarantined": part.quarantined_until > now,
                "generation": part.generation,
                "crashes": part.crashes,
                "restarts": part.restarts,
                "last_crash": part.last_crash,
                "delivered": part.delivered,
                "dropped_live": part.dropped_live,
                "refused_replay": part.refused_replay,
                "refused_quarantined": part.refused_quarantined,
                "refused_control": part.refused_control,
                "witness_held": part.witness_held,
                "resync_requests": part.resync_requests,
                "resync_request_failures": part.resync_request_failures,
            }
        return {
            "governing_platform": self._governing,
            "paths": paths,
            "degraded_paths": sorted(
                str(k) for k, p in self._partitions.items() if p.degraded),
            # Held = queued + in-flight; in-flight is never excluded
            # from the global bound.
            "total_queued_bytes": self._total_queued_bytes,
            "total_inflight_bytes": sum(
                p.inflight_bytes for p in self._partitions.values()),
            "unrouted_dropped": self._unrouted_dropped,
        }
