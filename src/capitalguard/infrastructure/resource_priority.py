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
deployment-profile operating limits, not architectural ceilings or
capacity claims; a larger environment raises them by configuration
with the same lane contract.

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


class LaneStartToken:
    """Linearizable start token for deferrable work.

    A lane grant alone does not prove the work started healthy: the
    caller may still have to enter, queue a thread, or pass other
    gates, and live degradation can flip in that gap.  The token
    therefore has two instants, both decided under the governor lock:
    the grant, and ``begin_start`` -- claimed by the worker itself
    immediately before it invokes the work (source reading, reader
    request, simulation cycle).  ``begin_start`` succeeds only while
    the live path is not degraded at that instant, so a flip between
    the last check and the worker's actual start defers the start
    instead of letting it begin degraded.  The start is linearized at
    the successful claim; degradation beginning after it does not
    retroactively make the start a degraded one, and the running
    work's own gates decide whether it continues.
    """

    __slots__ = ("lane", "ticket", "waited", "grant_generation",
                 "begun_generation", "_governor", "_begun", "_released")

    def __init__(self, governor, lane: Lane, ticket: int, waited: float,
                 grant_generation: int):
        self._governor = governor
        self.lane = lane
        self.ticket = ticket
        self.waited = waited
        self.grant_generation = grant_generation
        self.begun_generation = None
        self._begun = False
        self._released = False

    @property
    def begun(self) -> bool:
        return self._begun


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
        self._degradation_generation = 0

    def priority(self, lane: Lane) -> int:
        return _PRIORITY[Lane(lane)]

    @property
    def live_degraded(self) -> bool:
        with self._lock:
            return self._live_degraded

    def set_live_degraded(self, degraded: bool, *, reason: str | None = None) -> None:
        with self._lock:
            degraded = bool(degraded)
            if degraded != self._live_degraded:
                self._degradation_generation += 1
            self._live_degraded = degraded
            self._degraded_reason = reason if degraded else None

    @property
    def degradation_generation(self) -> int:
        with self._lock:
            return self._degradation_generation

    def admit(self, lane: Lane) -> bool:
        """Immediate admission, never queueing and never jumping a queue."""
        return self.try_acquire_start(lane) is not None

    def try_acquire_start(self, lane: Lane) -> LaneStartToken | None:
        """Immediate grant as a start token, or None when refused."""
        lane = Lane(lane)
        with self._lock:
            if lane in _DEFERRABLE and self._live_degraded:
                self._refused[lane] += 1
                return None
            cap = self._caps[lane]
            if cap is not None and (self._active[lane] >= cap
                                    or self._queues[lane]):
                # A queued waiter owns the next free slot; an immediate
                # caller must not starve it by arriving between polls.
                self._refused[lane] += 1
                return None
            self._active[lane] += 1
            self._next_ticket += 1
            return LaneStartToken(
                self, lane, self._next_ticket, 0.0,
                self._degradation_generation)

    def begin_start(self, token: LaneStartToken) -> bool:
        """Claim the work's start instant; False defers the start.

        Called by the worker itself immediately before invoking the
        work.  A deferrable lane begins only while the live path is
        not degraded at this instant, under the same lock that flips
        degradation, so no flip can split the claim from the start it
        admits.  A token begins at most once.
        """
        with self._lock:
            if (token._governor is not self or token._released
                    or token._begun):
                return False
            if token.lane in _DEFERRABLE and self._live_degraded:
                return False
            token._begun = True
            token.begun_generation = self._degradation_generation
            return True

    def release_start(self, token: LaneStartToken) -> None:
        """Release a token's lane slot exactly once."""
        with self._lock:
            if token._governor is not self or token._released:
                return
            token._released = True
            self._active[token.lane] = max(
                0, self._active[token.lane] - 1)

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

        The caller must ``release`` the lane.  Callers whose work must
        not *start* degraded take ``acquire_queued_start`` instead and
        claim ``begin_start`` in the worker immediately before the
        work itself: a grant held across entry or thread queueing is
        not a start.
        """
        token = await self.acquire_queued_start(
            lane, timeout=timeout, on_wait_begin=on_wait_begin,
            on_wait_end=on_wait_end)
        return token.waited

    async def acquire_queued_start(self, lane: Lane, *,
                                   timeout: float | None = None,
                                   on_wait_begin=None,
                                   on_wait_end=None) -> LaneStartToken:
        """Wait FIFO for a lane grant as a linearizable start token.

        The grant decision is atomic under the governor lock: a
        deferrable lane is granted only while the live path is not
        degraded at that instant.  ``on_wait_begin`` / ``on_wait_end``
        bracket the waiting period (both fire even on an immediate
        grant, refusal, or cancellation) so a caller's processing
        budget can exclude lane waiting.  Cancellation removes the
        ticket and grants nothing.  The caller claims ``begin_start``
        in the worker at the work's start and ``release_start`` after.
        """
        lane = Lane(lane)
        started = time.monotonic()
        with self._lock:
            self._next_ticket += 1
            ticket = self._next_ticket
            self._queues[lane].append(ticket)
        deadline = None if timeout is None else started + max(0.0, timeout)
        granted = False
        grant_generation = None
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
                            grant_generation = (
                                self._degradation_generation)
                    reason = "live_degraded" if paused else "lane_cap"
                if granted:
                    return LaneStartToken(
                        self, lane, ticket,
                        time.monotonic() - started, grant_generation)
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

    def _reset_for_test_isolation(self) -> None:
        """Fresh-process state; test isolation only, never production."""
        with self._lock:
            self._active = {lane: 0 for lane in Lane}
            self._refused = {lane: 0 for lane in Lane}
            self._queues = {lane: [] for lane in Lane}
            self._live_degraded = False
            self._degraded_reason = None
            self._degradation_generation = 0

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "live_degraded": self._live_degraded,
                "degraded_reason": self._degraded_reason,
                "degradation_generation": self._degradation_generation,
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


# One process-wide governor.  Lane caps come from the deployment
# profile; when workers split physically the same contract moves with
# them and each role sizes its profile to its environment.
from capitalguard.config import settings as _settings

governor = ResourceGovernor(caps={
    Lane.RECOVERY: _settings.RESOURCE_LANE_RECOVERY_CAP,
    Lane.SIMULATION: _settings.RESOURCE_LANE_SIMULATION_CAP,
    Lane.AUDIT: _settings.RESOURCE_LANE_AUDIT_CAP,
})
