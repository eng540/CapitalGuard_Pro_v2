"""One aggTrades REST weight budget per Binance venue, process-wide.

Reviewer HOLD 2026-12-29, cause 2 (second round): the first fix put the
token bucket on each BinanceWSClient, but aggTrades REST is also called
outside the WS clients -- BinancePricing.get_timed_spot_price (Spot) and
BinanceClient.fetch_agg_trades (Spot or Futures, the IntraCandleResolver
path) -- so the venue weight limit could still be spent by paths the
budget never saw. Every aggTrades REST call in the program now draws
from the ONE budget of its venue here:

- Futures (fapi): aggTrades weight 20, venue IP limit 2400 weight/min.
  Sustained cap 60 calls/min = 1200 weight (50% of the limit), burst 5,
  worst rolling minute 65 calls = 1300 weight -- a declared 46% margin
  left to the rest of the bot (klines/ticker are not aggTrades and are
  not governed here; the margin is what covers them).
- Spot (api): aggTrades weight 4, venue IP limit 6000 weight/min -- a
  separate product limit from fapi, so a separate budget. Sustained cap
  40 calls/min = 160 weight (2.7% of the limit), burst 3, worst rolling
  minute 43 calls = 172 weight.

The data.binance.vision archive downloads are NOT aggTrades REST: a
different host with no IP request-weight accounting, so they do not draw
from this budget.

Admission is a reservation: the token is taken under the lock (the
balance may go negative) and the caller sleeps outside the lock until
its reservation deadline, so async and sync callers share one FIFO
order and no caller blocks the event loop or another thread while
waiting. A caller cancelled while waiting never sends, so its
reservation is refunded (capped at the burst): burning it would let
repeated bounded-wait cancellations (the window-expansion refetch)
accumulate budget debt that stalls backfill paging for minutes (live
2026-12-30). The refund also shifts every later pending reservation
one slot earlier into the freed appointment (reviewer HOLD 19065):
crediting the token alone let a NEW caller take the exact appointment
of an already-waiting later caller, so two sends shared one slot and
the declared rate was exceeded. Waiters sleep on a wakeable deadline,
never a fixed duration, so the shift reaches async and sync callers
alike. The refund cannot over-admit: venue weight is spent only by an
actual send, the balance never exceeds the declared burst, and
pending deadlines stay one interval apart.

Reviewer HOLD 2026-12-29, cause 2 (third round): a reservation queue
is unbounded, so BinancePricing.get_timed_spot_price -- whose 4s
timeout covered only the HTTP call, after the budget wait -- could be
starved behind a running Spot backfill that had reserved dozens of
future tokens. The Spot budget therefore splits into two lanes inside
the SAME declared totals: a bulk lane (backfill paging +
fetch_agg_trades) of 24 calls/min + burst 2 -- the Spot backfill pace
alone is 20 calls/min, so paging is not slowed -- and a RESERVED lane
for the timed price read of 16 calls/min + burst 1 that bulk callers
can never spend. Sustained (24+16) and worst-minute (26+17) totals
are exactly the declared 40 / 43 calls, so the weight arithmetic
above is unchanged. The price read additionally waits BOUNDED: if its
reserved token would take longer than the caller's bound it does not
reserve at all and the read fails fast inside its timeout instead of
queueing past it.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

from capitalguard.infrastructure.observability.swallow import (
    log_swallowed as _log_swallowed)

log = logging.getLogger(__name__)

# Declared budget arithmetic (Binance docs, re-verified 2026-12-29).
FUTURES_AGGTRADES_WEIGHT = 20
FUTURES_WEIGHT_LIMIT_PER_MINUTE = 2400
FUTURES_BUDGET_CALLS_PER_MINUTE = 60.0
FUTURES_BUDGET_BURST_CALLS = 5

SPOT_AGGTRADES_WEIGHT = 4
SPOT_WEIGHT_LIMIT_PER_MINUTE = 6000
SPOT_BUDGET_CALLS_PER_MINUTE = 40.0
SPOT_BUDGET_BURST_CALLS = 3
# Reserved lane for BinancePricing.get_timed_spot_price, inside the
# totals above: bulk keeps 24/min + burst 2, the price read keeps
# 16/min + burst 1 that no backfill can spend (see module docstring).
SPOT_RESERVED_CALLS_PER_MINUTE = 16.0
SPOT_RESERVED_BURST_CALLS = 1


class AggTradesBudgetWaitRefused(RuntimeError):
    """A bounded budget wait refused admission; nothing was reserved."""


class _Reservation:
    """One pending (waiting) admission with a wakeable deadline.

    The deadline may move one slot earlier when an earlier reservation
    is refunded; the waiter sleeps on ``wake`` with the remaining time
    as timeout and recomputes on every wake, so a shift is never lost
    and a sync waiter shifts exactly like an async one."""

    __slots__ = ("deadline", "wait", "wake_async", "wake_sync", "loop")

    def __init__(self, deadline: float, wait: float = 0.0):
        self.deadline = deadline
        self.wait = wait  # wait computed at reserve time
        self.wake_async: asyncio.Event | None = None
        self.wake_sync: threading.Event | None = None
        self.loop: asyncio.AbstractEventLoop | None = None

    def wake(self) -> None:
        if self.wake_sync is not None:
            self.wake_sync.set()
        if self.wake_async is not None and self.loop is not None:
            try:
                self.loop.call_soon_threadsafe(self.wake_async.set)
            except RuntimeError as _exc:
                # Waiter's loop closed; its deadline still governs.
                _log_swallowed(log, "aggtrades_budget:wake_closed_loop",
                               _exc, level=logging.DEBUG)


class AggTradesBudget:
    """Token bucket admitting aggTrades REST calls for one venue."""

    def __init__(self, market: str, *, calls_per_minute: float,
                 burst_calls: int, weight: int,
                 weight_limit_per_minute: int,
                 reserved_calls_per_minute: float = 0.0,
                 reserved_burst_calls: int = 0):
        self.market = market
        self.calls_per_minute = float(calls_per_minute)
        self.burst_calls = int(burst_calls)
        self.weight = int(weight)
        self.weight_limit_per_minute = int(weight_limit_per_minute)
        self.reserved_calls_per_minute = float(reserved_calls_per_minute)
        self.reserved_burst_calls = int(reserved_burst_calls)
        if not 0.0 <= self.reserved_calls_per_minute < self.calls_per_minute:
            raise ValueError("reserved lane must leave a bulk lane")
        if not 0 <= self.reserved_burst_calls <= self.burst_calls:
            raise ValueError("reserved burst exceeds the declared burst")
        # The two lanes sum to the declared totals, so splitting the
        # budget never spends more venue weight than declared.
        self.bulk_calls_per_minute = (self.calls_per_minute
                                      - self.reserved_calls_per_minute)
        self.bulk_burst_calls = self.burst_calls - self.reserved_burst_calls
        self._lock = threading.Lock()
        self._tokens = float(self.bulk_burst_calls)
        self._updated = time.monotonic()
        self._reserved_tokens = float(self.reserved_burst_calls)
        self._reserved_updated = self._updated
        # Pending (waiting) reservations per lane, in reserve order;
        # their deadlines are one interval apart and shift together
        # when an earlier reservation is refunded.
        self._pending: list[_Reservation] = []
        self._reserved_pending: list[_Reservation] = []

    def _lane(self, reserved: bool):
        if reserved:
            return (self.reserved_calls_per_minute / 60.0,
                    float(self.reserved_burst_calls),
                    self._reserved_pending)
        return (self.bulk_calls_per_minute / 60.0,
                float(self.bulk_burst_calls), self._pending)

    def _reserve(self, *, reserved: bool = False,
                 max_wait: float | None = None) -> _Reservation | None:
        """Take one call token; return the pending reservation to wait
        on (deadline already reached when a burst token was free), or
        None when a bounded wait refused and NOTHING was reserved.

        With ``max_wait`` set, a wait longer than the bound reserves
        nothing: a bounded caller (the timed price read) fails fast
        instead of spending a future token on a call it will never
        send, and never queues past its own timeout."""
        rate, burst, pending = self._lane(reserved)
        with self._lock:
            now = time.monotonic()
            if reserved:
                tokens = min(burst, self._reserved_tokens
                             + (now - self._reserved_updated) * rate)
                self._reserved_updated = now
            else:
                tokens = min(burst, self._tokens
                             + (now - self._updated) * rate)
                self._updated = now
            if tokens >= 1.0:
                wait = 0.0
            elif rate > 0:
                wait = (1.0 - tokens) / rate
            else:
                wait = float("inf")
            if max_wait is not None and wait > max_wait:
                # Refill is recorded, no token is spent.
                if reserved:
                    self._reserved_tokens = tokens
                else:
                    self._tokens = tokens
                return None
            if reserved:
                self._reserved_tokens = tokens - 1.0
            else:
                self._tokens = tokens - 1.0
            reservation = _Reservation(now + wait, wait)
            if wait > 0:
                pending.append(reservation)
            return reservation

    def _finish(self, reservation: _Reservation, *, reserved: bool) -> None:
        """The wait completed; the caller is about to send."""
        _, _, pending = self._lane(reserved)
        with self._lock:
            if reservation in pending:
                pending.remove(reservation)

    def _refund(self, reservation: _Reservation, *,
                reserved: bool = False) -> None:
        """Return one never-sent reservation, capped at the burst, and
        shift every later pending reservation one slot earlier into
        the freed appointment (HOLD 19065: crediting the token alone
        let a new caller share an already-waiting caller's slot)."""
        rate, burst, pending = self._lane(reserved)
        wake = []
        with self._lock:
            now = time.monotonic()
            if reserved:
                tokens = min(burst, self._reserved_tokens
                             + (now - self._reserved_updated) * rate)
                self._reserved_tokens = min(burst, tokens + 1.0)
                self._reserved_updated = now
            else:
                tokens = min(burst, self._tokens
                             + (now - self._updated) * rate)
                self._tokens = min(burst, tokens + 1.0)
                self._updated = now
            if reservation in pending:
                index = pending.index(reservation)
                del pending[index]
                if rate > 0:
                    for later in pending[index:]:
                        later.deadline -= 1.0 / rate
                        wake.append(later)
        for later in wake:
            later.wake()

    async def _wait_async(self, reservation: _Reservation, *,
                          reserved: bool) -> None:
        """Sleep until the reservation deadline, recomputing on every
        wake so a refund shift moves this waiter earlier."""
        reservation.loop = asyncio.get_running_loop()
        reservation.wake_async = asyncio.Event()
        try:
            while True:
                with self._lock:
                    remaining = reservation.deadline - time.monotonic()
                    # Clear under the lock: a shift before this point
                    # is already in the deadline; a shift after it
                    # sets the event and wakes the wait below.
                    reservation.wake_async.clear()
                if remaining <= 0:
                    break
                # asyncio.wait, not wait_for: deadline expiry is the
                # normal path, not an exception to swallow (CI
                # 19074 silent-handler guard). Cancellation still
                # propagates to the refund below.
                wait_task = asyncio.ensure_future(
                    reservation.wake_async.wait())
                try:
                    await asyncio.wait(
                        {wait_task},
                        timeout=None if remaining == float("inf")
                        else remaining)
                finally:
                    if not wait_task.done():
                        wait_task.cancel()
        except asyncio.CancelledError:
            self._refund(reservation, reserved=reserved)
            raise
        self._finish(reservation, reserved=reserved)

    def _wait_sync(self, reservation: _Reservation, *,
                   reserved: bool) -> None:
        reservation.wake_sync = threading.Event()
        while True:
            with self._lock:
                remaining = reservation.deadline - time.monotonic()
                reservation.wake_sync.clear()
            if remaining <= 0:
                break
            if remaining == float("inf"):
                reservation.wake_sync.wait()
            else:
                reservation.wake_sync.wait(remaining)
        self._finish(reservation, reserved=reserved)

    async def acquire(self, max_wait: float | None = None) -> bool:
        """Bulk lane admission; False only when a bounded wait refused."""
        reservation = self._reserve(max_wait=max_wait)
        if reservation is None:
            return False
        await self._wait_async(reservation, reserved=False)
        return True

    def acquire_sync(self, max_wait: float | None = None) -> bool:
        reservation = self._reserve(max_wait=max_wait)
        if reservation is None:
            return False
        self._wait_sync(reservation, reserved=False)
        return True

    async def acquire_reserved(
            self, max_wait: float | None = None) -> float | None:
        """Reserved-lane admission (the timed Spot price read).

        Bulk reservations -- a running backfill above all -- cannot
        spend this lane, so the price read is never starved behind
        them; ``max_wait`` bounds its own lane queue the same way.
        Returns the seconds waited (0.0 when a token was available
        immediately), or None when the bounded wait was refused and
        nothing was reserved."""
        started = time.monotonic()
        reservation = self._reserve(reserved=True, max_wait=max_wait)
        if reservation is None:
            return None
        await self._wait_async(reservation, reserved=True)
        if reservation.wait <= 0:
            return 0.0
        return max(0.0, time.monotonic() - started)


def _validate_profile_pace(*, calls_per_minute: float, burst_calls: int,
                           weight: int,
                           weight_limit_per_minute: int) -> None:
    """Deployment profile may raise the local pace, never past venue law.

    Sustained calls plus declared burst are the worst rolling minute
    the profile budget can admit, so that whole minute must fit the
    venue-official IP weight limit.  Other endpoints sharing the IP
    are covered by choosing a profile pace below it, not by an
    architectural local cap.  Test doubles that disable pacing via
    configure_aggtrades_budget never reach production profile loading.
    """
    if (calls_per_minute + burst_calls) * weight > weight_limit_per_minute:
        raise ValueError("aggTrades profile pace exceeds venue weight limit")


def _default_budgets() -> dict:
    from capitalguard.config import settings

    _validate_profile_pace(
        calls_per_minute=settings.AGGTRADES_FUTURES_CALLS_PER_MINUTE,
        burst_calls=settings.AGGTRADES_FUTURES_BURST_CALLS,
        weight=FUTURES_AGGTRADES_WEIGHT,
        weight_limit_per_minute=FUTURES_WEIGHT_LIMIT_PER_MINUTE)
    _validate_profile_pace(
        calls_per_minute=settings.AGGTRADES_SPOT_CALLS_PER_MINUTE,
        burst_calls=settings.AGGTRADES_SPOT_BURST_CALLS,
        weight=SPOT_AGGTRADES_WEIGHT,
        weight_limit_per_minute=SPOT_WEIGHT_LIMIT_PER_MINUTE)

    return {
        "FUTURES": AggTradesBudget(
            "FUTURES",
            calls_per_minute=settings.AGGTRADES_FUTURES_CALLS_PER_MINUTE,
            burst_calls=settings.AGGTRADES_FUTURES_BURST_CALLS,
            weight=FUTURES_AGGTRADES_WEIGHT,
            weight_limit_per_minute=FUTURES_WEIGHT_LIMIT_PER_MINUTE),
        "SPOT": AggTradesBudget(
            "SPOT",
            calls_per_minute=settings.AGGTRADES_SPOT_CALLS_PER_MINUTE,
            burst_calls=settings.AGGTRADES_SPOT_BURST_CALLS,
            weight=SPOT_AGGTRADES_WEIGHT,
            weight_limit_per_minute=SPOT_WEIGHT_LIMIT_PER_MINUTE,
            reserved_calls_per_minute=(
                settings.AGGTRADES_SPOT_RESERVED_CALLS_PER_MINUTE),
            reserved_burst_calls=(
                settings.AGGTRADES_SPOT_RESERVED_BURST_CALLS)),
    }


_BUDGETS = _default_budgets()


def aggtrades_budget(market: str) -> AggTradesBudget:
    """The one process-wide aggTrades budget for a venue.

    Accepts the spellings the callers already use ("Futures"/"Spot"
    from the WS clients, "FUTURES"/"SPOT" from the historical client).
    Callers must fetch through here at call time, never cache the
    object, so there is exactly one budget per venue to draw from.
    """
    return _BUDGETS[str(market).strip().upper()]


def configure_aggtrades_budget(market: str, *, calls_per_minute: float,
                               burst_calls: int,
                               reserved_calls_per_minute: float | None = None,
                               reserved_burst_calls: int | None = None
                               ) -> AggTradesBudget:
    """Replace one venue budget (tests shrink it; production never does).

    Unspecified reserved-lane parameters scale with the declared
    production split, so a shrunk budget keeps the same lane shape."""
    key = str(market).strip().upper()
    current = _BUDGETS[key]
    if reserved_calls_per_minute is None:
        reserved_calls_per_minute = (
            calls_per_minute * current.reserved_calls_per_minute
            / current.calls_per_minute if current.calls_per_minute else 0.0)
    if reserved_burst_calls is None:
        reserved_burst_calls = min(burst_calls,
                                   current.reserved_burst_calls)
    _BUDGETS[key] = AggTradesBudget(
        key, calls_per_minute=calls_per_minute, burst_calls=burst_calls,
        weight=current.weight,
        weight_limit_per_minute=current.weight_limit_per_minute,
        reserved_calls_per_minute=reserved_calls_per_minute,
        reserved_burst_calls=reserved_burst_calls)
    return _BUDGETS[key]


def reset_aggtrades_budgets() -> None:
    """Restore the declared production budgets (test isolation)."""
    _BUDGETS.clear()
    _BUDGETS.update(_default_budgets())
