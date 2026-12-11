"""Isolated Stage B evidence rules. No intake, lifecycle, storage or runtime imports."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional


@dataclass(frozen=True)
class _BreakoutTradePoint:
    """A venue point observation, never an OHLC, replay window or synthetic tick."""

    source: str
    market: str
    symbol: str
    price_type: str
    sequence: int
    venue_ts_ms: int
    price: Decimal


def _has_native_breakout_cross_without_touch(
    before: _BreakoutTradePoint,
    after: _BreakoutTradePoint,
    *,
    symbol: str,
    market: str,
    source: str,
    eligible_at_ms: int,
    side: str,
    entry: Decimal,
    order_kind: str,
) -> bool:
    """Decide only what the evidence proves; placement, prices and exact touch are separate.

    The caller must bind the new recommendation to an explicit order kind,
    its approved source and eligibility anchor, and actual venue point trades.
    A crossing proves a direction and sequence, not a fill at the observed price.
    """
    source_markets = {"binance-um-futures-aggtrade": "Futures", "binance-spot-aggtrade": "Spot"}
    if (order_kind != "BREAKOUT" or side not in ("LONG", "SHORT") or not symbol
            or source not in source_markets or source_markets[source] != market
            or type(eligible_at_ms) is not int or eligible_at_ms <= 0
            or not isinstance(entry, Decimal) or not entry.is_finite() or entry <= 0):
        return False
    for point in (before, after):
        if ((point.source, point.market, point.symbol, point.price_type) != (source, market, symbol, "TRADE")
                or type(point.sequence) is not int or point.sequence < 0
                or type(point.venue_ts_ms) is not int or point.venue_ts_ms < eligible_at_ms
                or not isinstance(point.price, Decimal) or not point.price.is_finite() or point.price <= 0):
            return False
    if after.sequence != before.sequence + 1 or after.venue_ts_ms < before.venue_ts_ms:
        return False
    if side == "LONG":
        return before.price < entry < after.price
    return before.price > entry > after.price


@dataclass(frozen=True)
class _ProvenEventOrder:
    """Sequences from one generation with verified coverage and event order.

    Not constructed from a candle, a target observation or a bare later stop.
    The evidence adapter must establish the prefix, series and actual events;
    this type is not a substitute for proving those facts.
    """

    stop_sequence: int
    entry_sequence: int


def _native_pre_entry_stop_invalidates(*, new_policy: bool, order_kind: str, proof: Optional[_ProvenEventOrder]) -> bool:
    """A proven LIMIT invalidation is non-financial. No decision for the legacy path.

    False does not prove entry, cancel an existing action, or select a legacy rule.
    """
    return (new_policy is True and order_kind == "LIMIT" and proof is not None
            and type(proof.stop_sequence) is int and type(proof.entry_sequence) is int
            and 0 <= proof.stop_sequence < proof.entry_sequence)
