"""One mapping from a recommendation's `market` value to the live price venue.

Case-insensitive. NULL/empty keeps today's behaviour (Futures). An unknown value
maps to None: the caller must NOT subscribe it to any venue (never the wrong one)
and should log it once.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

log = logging.getLogger(__name__)

FUTURES = "Futures"
SPOT = "Spot"
_WARNED: set = set()


def spot_feed_enabled() -> bool:
    """ALERT_SPOT_FEED_ENABLED: separate env var, default off. Off means the system behaves exactly as before."""
    return os.getenv("ALERT_SPOT_FEED_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def venue_for_market(value: Any) -> Optional[str]:
    """'Futures'/'Spot' (any case); None/empty -> Futures; anything else -> None (logged once)."""
    text = "" if value is None else str(getattr(value, "value", value)).strip()
    if text == "" or text.lower() == "none":
        return FUTURES
    low = text.lower()
    if low in {"futures", "future", "um futures", "usdm", "usd-m"}:
        return FUTURES
    if low == "spot":
        return SPOT
    if low not in _WARNED:
        _WARNED.add(low)
        log.warning("market_venue: unknown market value (%d chars) is not subscribed to any venue.", len(text))
    return None


def venue_of_key(key: str) -> str:
    """Market part of a 'SYMBOL:Market' index/queue key (Futures when absent)."""
    return key.split(":", 1)[1] if ":" in key else FUTURES


def index_market(value: Any) -> Any:
    """Market for an index KEY: canonical_market, except that an absent (NULL/None) market is Futures. The price stream
    already subscribes a NULL-market item as Futures; keying it 'SYMBOL:None' made it unmatchable (it never fired)."""
    return FUTURES if value is None else canonical_market(value)


def canonical_market(value: Any) -> Any:
    """Canonical market for index keys: a stored 'spot'/'SPOT'/'future' becomes 'Spot'/'Futures'.
    NULL and unknown values are returned unchanged (NULL keeps its current key; unknown stays unmatched and is
    never subscribed), so only non-canonical spellings of a known market change."""
    if value is None or isinstance(value, bool):
        return value
    text = str(getattr(value, "value", value)).strip()
    low = text.lower()
    if low in {"futures", "future", "um futures", "usdm", "usd-m"}:
        return FUTURES
    if low == "spot":
        return SPOT
    return value


def scalar_spot_cutover_utc():
    """An explicit stable incident boundary; never choose a new cutoff on restart."""
    from datetime import datetime, timezone

    raw = os.getenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '').strip()
    try:
        parsed = datetime.strptime(raw, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc) if len(raw) == 20 else None
    except ValueError:
        return None
    if parsed is None or len(raw) != 20 or parsed.tzinfo != timezone.utc:
        return None
    return parsed
