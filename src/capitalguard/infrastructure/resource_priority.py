"""Resource lanes with explicit priorities (blueprint 3.5).

Live reception/evaluation holds absolute priority and is never refused.
Recovery runs under a two-concurrency cap beside its platform budget --
the same bound the REST transport already enforced per client, now
process-wide across symbols and both venue clients: every backfill page
fetch takes the recovery lane and further symbols queue FIFO instead of
competing.  Two, not one, so a superseded episode whose REST call is
still completing cannot park a fresh episode behind it.  Simulation and audit are deferrable: one simulation lane,
the three audit reader lanes, and both pause automatically while the
live path is degraded, so historical work never competes with live
proof.  The audit cap is the governor's own queued lane around every
reader request -- it binds across audit jobs, not per job.  Caps are
operating limits measured on the current host, not capacity claims;
raising a cap is not a bottleneck treatment.

This module lives in infrastructure because the market transport (the
recovery lane's caller) must not import the application layer; the
application services re-export it unchanged.
"""
from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from enum import Enum


class Lane(str, Enum):
    LIVE = "live"
    RECOVERY = "recovery"
    SIMULATION = "simulation"
    AUDIT = "audit"


_PRIORITY = {Lane.LIVE: 0, Lane.RECOVERY: 1, Lane.SIMULATION: 2, Lane.AUDIT: 3}
_CAPS = {Lane.LIVE: None, Lane.RECOVERY: 2, Lane.SIMULATION: 1, Lane.AUDIT: 3}
_DEFERRABLE = frozenset({Lane.SIMULATION, Lane.AUDIT})
# Waiters poll the grant condition: the governor is shared across event
# loops and threads, so no loop-bound condition can own the wakeup.
_POLL_SECONDS = 0.02


class LaneRefused(RuntimeError):
    def __init__(self, lane: Lane, reason: str):
        super().__init__(f"{lane.value}:{reason}")
        self.lane = lane
        self.reason = reason


class ResourceGovernor:
    def __init__(self, caps: dict | None = None):
        self._caps = {**_CAPS, **(caps or {})}
        self._lock = threading.Lock()
        self._active = {lane: 0 for lane in Lane}
        self._refused = {lane: 0 for lane in Lane}
        self._queues: dict[Lane, list[int]] = {lane: [] for lane in Lane}
        self._next_ticket = 0
        self._live_degraded = False
        self._degraded_reason = None

    def priority(self, lane: Lane) -> int:
        return _PRIORITY[Lane(lane)]

    @property
    def live_degraded(self) -> bool:
        with self._lock:
            return self._live_degraded

    def set_live_degraded(self, degraded: bool, *, reason: str | None = None) -> None:
        with self._lock:
            self._live_degraded = bool(degraded)
            self._degraded_reason = reason if degraded else None

    def admit(self, lane: Lane) -> bool:
        """Immediate admission, never queueing and never jumping a queue."""
        lane = Lane(lane)
        with self._lock:
            if lane in _DEFERRABLE and self._live_degraded:
                self._refused[lane] += 1
                return False
            cap = self._caps[lane]
            if cap is not None and (self._active[lane] >= cap
                                    or self._queues[lane]):
                # A queued waiter owns the next free slot; an immediate
                # caller must not starve it by arriving between polls.
                self._refused[lane] += 1
                return False
            self._active[lane] += 1
            return True

    def release(self, lane: Lane) -> None:
        lane = Lane(lane)
        with self._lock:
            self._active[lane] = max(0, self._active[lane] - 1)

    @asynccontextmanager
    async def lane(self, lane: Lane):
        """Refusing lane: deferrable work that can simply run later."""
        lane = Lane(lane)
        if not self.admit(lane):
            reason = ("live_degraded" if lane in _DEFERRABLE and self.live_degraded
                      else "lane_cap")
            raise LaneRefused(lane, reason)
        try:
            yield
        finally:
            self.release(lane)

    async def acquire_queued(self, lane: Lane, *,
                             timeout: float | None = None,
                             on_wait_begin=None, on_wait_end=None) -> float:
        """Wait FIFO for a lane grant; return the seconds waited.

        The grant decision is atomic under the governor lock: a
        deferrable lane is granted only while the live path is not
        degraded at that instant, and the caller holds the slot from
        that instant, so acceptance and the work it admits cannot be
        split by a degradation flip between check and start.  The
        caller must ``release`` the lane.  ``on_wait_begin`` /
        ``on_wait_end`` bracket the waiting period (both fire even on
        an immediate grant, refusal, or cancellation) so a caller's
        processing budget can exclude lane waiting.  Cancellation
        removes the ticket and grants nothing.
        """
        lane = Lane(lane)
        started = time.monotonic()
        with self._lock:
            self._next_ticket += 1
            ticket = self._next_ticket
            self._queues[lane].append(ticket)
        deadline = None if timeout is None else started + max(0.0, timeout)
        granted = False
        try:
            if on_wait_begin is not None:
                on_wait_begin()
            while True:
                with self._lock:
                    queue = self._queues[lane]
                    cap = self._caps[lane]
                    paused = lane in _DEFERRABLE and self._live_degraded
                    if not paused and ticket in queue:
                        position = queue.index(ticket)
                        free = (len(queue) if cap is None
                                else cap - self._active[lane])
                        if position < free:
                            queue.remove(ticket)
                            self._active[lane] += 1
                            granted = True
                    reason = "live_degraded" if paused else "lane_cap"
                if granted:
                    return time.monotonic() - started
                if deadline is not None and time.monotonic() >= deadline:
                    with self._lock:
                        self._refused[lane] += 1
                    raise LaneRefused(lane, reason)
                await asyncio.sleep(_POLL_SECONDS)
        finally:
            if not granted:
                with self._lock:
                    if ticket in self._queues[lane]:
                        self._queues[lane].remove(ticket)
            if on_wait_end is not None:
                on_wait_end()

    @asynccontextmanager
    async def queued_lane(self, lane: Lane, *, timeout: float | None = None):
        """Waiting FIFO lane: the cap binds, work queues instead of dropping.

        Recovery page fetches and audit reader requests take this lane.
        A deferrable lane also waits out live degradation instead of
        refusing, so an audit already running pauses without burning a
        reader attempt and resumes when the live path recovers.
        ``timeout`` bounds the whole wait; expiry raises LaneRefused
        with the state that held the grant.  A grant available
        immediately is taken even with ``timeout=0``.
        """
        lane = Lane(lane)
        await self.acquire_queued(lane, timeout=timeout)
        try:
            yield
        finally:
            self.release(lane)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "live_degraded": self._live_degraded,
                "degraded_reason": self._degraded_reason,
                "lanes": {
                    lane.value: {
                        "priority": _PRIORITY[lane],
                        "cap": self._caps[lane],
                        "active": self._active[lane],
                        "queued": len(self._queues[lane]),
                        "refused": self._refused[lane],
                        "paused": lane in _DEFERRABLE and self._live_degraded,
                    } for lane in Lane
                },
            }


# One process-wide governor: lanes are process resources on the current
# host; when workers split physically the same contract moves with them.
governor = ResourceGovernor()
