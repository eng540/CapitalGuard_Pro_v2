"""Single-replica POST budget and pacing. Default paused after every boot.
An operator must revalidate current project usage before calling approve_budget.
No provider error schema is assumed: 429s are UNKNOWN unless a reviewed adapter
supplies a supported cause. Provider text is not logged or retained.
"""
import asyncio
import math
import time
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def next_pacific_midnight(now):
    local = now.astimezone(ZoneInfo('America/Los_Angeles'))
    return datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), local.tzinfo).astimezone(timezone.utc)


class PostGate:
    def __init__(self, gap=8.0, clock=time.monotonic, sleep=asyncio.sleep, utcnow=lambda: datetime.now(timezone.utc)):
        self.gap, self.clock, self.sleep, self.utcnow = gap, clock, sleep, utcnow
        self.next_at = self.paused_until = 0.0
        self.remaining = self.admitted = self.unknowns = 0
        self.budget_expires = None
        self._lock = None

    def lock(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def approve_budget(self, count, evidence_expires):
        """Internal preparation hook, no HTTP/admin endpoint. Not automatic at boot.
        Count must be below independently verified remaining daily quota.
        Evidence and approval are external to this in-memory counter.
        """
        self.remaining = max(0, int(count))
        self.budget_expires = evidence_expires

    def retry_after(self):
        if not self.budget_expires or self.remaining <= 0 or self.utcnow() >= self.budget_expires:
            return max(3600, math.ceil(self.paused_until - self.clock()))
        return max(1, math.ceil(self.paused_until - self.clock()))

    async def acquire_slot(self):
        if (not self.budget_expires or self.utcnow() >= self.budget_expires or self.remaining <= 0
                or self.clock() < self.paused_until):
            return False
        if self.next_at - self.clock() > 10:
            return False
        while self.clock() < self.next_at:
            await self.sleep(self.next_at - self.clock())
            if self.clock() < self.paused_until:
                return False
        if not self.budget_expires or self.utcnow() >= self.budget_expires or self.remaining <= 0:
            return False
        # No await after reservation: cancellation cannot leak a queued future slot.
        self.remaining -= 1
        self.admitted += 1
        self.next_at = self.clock() + self.gap
        return True

    def pause(self, retry_after=0, cause='unknown'):
        # Cause is NOT guessed from error prose. Runtime callers currently use unknown only.
        self.unknowns += 1
        delay = (60, 120, 300, 900, 3600)[min(self.unknowns - 1, 4)]
        if cause == 'minute':
            delay = 60
        elif cause == 'daily':
            delay = (next_pacific_midnight(self.utcnow()) - self.utcnow()).total_seconds()
            self.remaining = 0  # reset does not authorize an unverified fresh budget
        self.paused_until = max(self.paused_until, self.clock() + max(delay, retry_after))

    @asynccontextmanager
    async def slot(self):
        acquired = admitted = False
        deadline = asyncio.get_running_loop().time() + 10
        try:
            try:
                await asyncio.wait_for(self.lock().acquire(), timeout=10)
                acquired = True
                left = max(0.001, deadline - asyncio.get_running_loop().time())
                admitted = await asyncio.wait_for(self.acquire_slot(), timeout=left)
            except asyncio.TimeoutError:
                admitted = False
            yield admitted
        finally:
            if acquired:
                self.lock().release()

    def server_delay(self, value):
        try:
            return max(0, float(value))
        except (TypeError, ValueError):
            try:
                return max(0, (parsedate_to_datetime(value)-self.utcnow()).total_seconds())
            except (ValueError, TypeError, OverflowError):
                return 0


POST_GATE = PostGate()
