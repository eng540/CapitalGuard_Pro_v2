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
balance may go negative) and the caller sleeps outside the lock for its
computed wait, so async and sync callers share one FIFO order and no
caller blocks the event loop or another thread while waiting. A caller
cancelled while waiting has still spent its reservation -- conservative
for the venue limit, never an over-admission.
"""
from __future__ import annotations

import asyncio
import threading
import time

# Declared budget arithmetic (Binance docs, re-verified 2026-12-29).
FUTURES_AGGTRADES_WEIGHT = 20
FUTURES_WEIGHT_LIMIT_PER_MINUTE = 2400
FUTURES_BUDGET_CALLS_PER_MINUTE = 60.0
FUTURES_BUDGET_BURST_CALLS = 5

SPOT_AGGTRADES_WEIGHT = 4
SPOT_WEIGHT_LIMIT_PER_MINUTE = 6000
SPOT_BUDGET_CALLS_PER_MINUTE = 40.0
SPOT_BUDGET_BURST_CALLS = 3


class AggTradesBudget:
    """Token bucket admitting aggTrades REST calls for one venue."""

    def __init__(self, market: str, *, calls_per_minute: float,
                 burst_calls: int, weight: int,
                 weight_limit_per_minute: int):
        self.market = market
        self.calls_per_minute = float(calls_per_minute)
        self.burst_calls = int(burst_calls)
        self.weight = int(weight)
        self.weight_limit_per_minute = int(weight_limit_per_minute)
        self._lock = threading.Lock()
        self._tokens = float(self.burst_calls)
        self._updated = time.monotonic()

    def _reserve(self) -> float:
        """Take one call token; return seconds to wait before sending."""
        rate = self.calls_per_minute / 60.0
        with self._lock:
            now = time.monotonic()
            tokens = min(float(self.burst_calls),
                         self._tokens + (now - self._updated) * rate)
            self._updated = now
            self._tokens = tokens - 1.0
            if tokens >= 1.0:
                return 0.0
            return (1.0 - tokens) / rate

    async def acquire(self) -> None:
        wait = self._reserve()
        if wait > 0:
            await asyncio.sleep(wait)

    def acquire_sync(self) -> None:
        wait = self._reserve()
        if wait > 0:
            time.sleep(wait)


def _default_budgets() -> dict:
    return {
        "FUTURES": AggTradesBudget(
            "FUTURES",
            calls_per_minute=FUTURES_BUDGET_CALLS_PER_MINUTE,
            burst_calls=FUTURES_BUDGET_BURST_CALLS,
            weight=FUTURES_AGGTRADES_WEIGHT,
            weight_limit_per_minute=FUTURES_WEIGHT_LIMIT_PER_MINUTE),
        "SPOT": AggTradesBudget(
            "SPOT",
            calls_per_minute=SPOT_BUDGET_CALLS_PER_MINUTE,
            burst_calls=SPOT_BUDGET_BURST_CALLS,
            weight=SPOT_AGGTRADES_WEIGHT,
            weight_limit_per_minute=SPOT_WEIGHT_LIMIT_PER_MINUTE),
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
                               burst_calls: int) -> AggTradesBudget:
    """Replace one venue budget (tests shrink it; production never does)."""
    key = str(market).strip().upper()
    current = _BUDGETS[key]
    _BUDGETS[key] = AggTradesBudget(
        key, calls_per_minute=calls_per_minute, burst_calls=burst_calls,
        weight=current.weight,
        weight_limit_per_minute=current.weight_limit_per_minute)
    return _BUDGETS[key]


def reset_aggtrades_budgets() -> None:
    """Restore the declared production budgets (test isolation)."""
    _BUDGETS.clear()
    _BUDGETS.update(_default_budgets())
