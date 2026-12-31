"""Market event contract for the durable event log (architecture phase 1).

Shadow phase: events are written beside the live path and compared only;
no decision reads them. The fingerprint excludes source/receive time so a
Live copy and a Backfill copy of the same agg trade merge under one key,
while any price/qty/event-time disagreement is a named conflict, never a
silent choice.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

VENUE_BINANCE = "binance"
SOURCE_LIVE = "live"
SOURCE_BACKFILL = "backfill"


def _decimal_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    return format(number.normalize(), "f")


@dataclass(frozen=True)
class MarketEvent:
    venue: str
    market: str
    symbol: str
    agg_id: int
    price: str
    qty: Optional[str]
    event_time_ms: int
    receive_time_ms: int
    source: str
    sequence_state: str = "point"  # point | window
    window_n: int = 1
    low: Optional[str] = None
    high: Optional[str] = None
    event_time_end_ms: Optional[int] = None
    legs_json: Optional[str] = None

    @property
    def scope(self) -> tuple:
        return (self.venue, self.market, self.symbol)

    @property
    def first_agg_id(self) -> int:
        if self.sequence_state == "window" and self.window_n > 1:
            return self.agg_id - self.window_n + 1
        return self.agg_id

    def canonical(self) -> str:
        return "|".join([
            self.venue, self.market, self.symbol, str(self.agg_id),
            self.price, self.qty or "", str(self.event_time_ms),
            self.sequence_state, str(self.window_n),
            self.low or "", self.high or "",
            str(self.event_time_end_ms or ""), self.legs_json or "",
        ])

    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical().encode()).hexdigest()

    def conflicts_with(self, other: "MarketEvent") -> bool:
        # Every field inside the fingerprint counts: price, qty, event
        # time, window shape, low/high, window end and legs.  Comparing
        # the canonical form keeps this in lockstep with fingerprint()
        # so a field can never be fingerprinted yet ignored here.
        # Source and receive time stay outside both, by design.
        return self.canonical() != other.canonical()


def batch_fingerprint(*, scope: tuple, batch_seq: int, id_min: int,
                      id_max: int, event_fingerprints: list,
                      prev_fingerprint: str) -> str:
    canonical = "|".join([
        scope[0], scope[1], scope[2], str(batch_seq), str(id_min),
        str(id_max), str(len(event_fingerprints)), prev_fingerprint,
        ",".join(event_fingerprints),
    ])
    return hashlib.sha256(canonical.encode()).hexdigest()


def event_from_payload(payload: dict, *, market: str,
                       receive_time_ms: int) -> Optional[MarketEvent]:
    """Convert one delivered tick/window payload; None for controls."""
    if not isinstance(payload, dict) or "control" in payload:
        return None
    symbol = str(payload.get("symbol") or "").upper()
    agg_id = payload.get("agg_id")
    venue_ts = payload.get("venue_ts")
    price = _decimal_text(payload.get("close", payload.get("price")))
    if not symbol or type(agg_id) is not int or type(venue_ts) is not int \
            or price is None:
        return None
    window = payload.get("window")
    is_window = type(window) is int and window > 1
    legs = payload.get("legs")
    return MarketEvent(
        venue=VENUE_BINANCE,
        market=str(payload.get("market") or market),
        symbol=symbol,
        agg_id=agg_id,
        price=price,
        qty=_decimal_text(payload.get("qty")),
        event_time_ms=venue_ts,
        receive_time_ms=receive_time_ms,
        source=SOURCE_BACKFILL if payload.get("replay") else SOURCE_LIVE,
        sequence_state="window" if is_window else "point",
        window_n=window if is_window else 1,
        low=_decimal_text(payload.get("low")) if is_window else None,
        high=_decimal_text(payload.get("high")) if is_window else None,
        event_time_end_ms=(payload.get("venue_ts_end")
                           if type(payload.get("venue_ts_end")) is int
                           else None),
        legs_json=(json.dumps([list(leg) for leg in legs],
                              separators=(",", ":"))
                   if is_window and legs else None),
    )
