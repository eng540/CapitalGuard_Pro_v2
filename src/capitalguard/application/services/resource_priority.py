"""Resource lanes with explicit priorities (blueprint 3.5).

Live reception/evaluation holds absolute priority and is never refused.
Recovery runs under a single-concurrency cap beside its platform budget.
Simulation and audit are deferrable: one simulation lane, the existing
three audit reader lanes, and both pause automatically while the live
path is degraded, so historical work never competes with live proof.
Caps are operating limits measured on the current host, not capacity
claims; raising a cap is not a bottleneck treatment.
"""
from __future__ import annotations

import threading
from contextlib import asynccontextmanager
from enum import Enum


class Lane(str, Enum):
    LIVE = "live"
    RECOVERY = "recovery"
    SIMULATION = "simulation"
    AUDIT = "audit"


_PRIORITY = {Lane.LIVE: 0, Lane.RECOVERY: 1, Lane.SIMULATION: 2, Lane.AUDIT: 3}
_CAPS = {Lane.LIVE: None, Lane.RECOVERY: 1, Lane.SIMULATION: 1, Lane.AUDIT: 3}
_DEFERRABLE = frozenset({Lane.SIMULATION, Lane.AUDIT})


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
        lane = Lane(lane)
        with self._lock:
            if lane in _DEFERRABLE and self._live_degraded:
                self._refused[lane] += 1
                return False
            cap = self._caps[lane]
            if cap is not None and self._active[lane] >= cap:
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
        lane = Lane(lane)
        if not self.admit(lane):
            reason = ("live_degraded" if lane in _DEFERRABLE and self.live_degraded
                      else "lane_cap")
            raise LaneRefused(lane, reason)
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
                        "refused": self._refused[lane],
                        "paused": lane in _DEFERRABLE and self._live_degraded,
                    } for lane in Lane
                },
            }


# One process-wide governor: lanes are process resources on the current
# host; when workers split physically the same contract moves with them.
governor = ResourceGovernor()
