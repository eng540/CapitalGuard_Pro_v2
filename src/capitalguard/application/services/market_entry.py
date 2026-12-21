"""Market entry (register D04, owner 59463850): an entry written as CMP / "current price" / at market with NO number is an
immediate entry. The system takes the price of the candle at the post time (never a number read from an image) and records
the entry at that price; the replay then fills it on that candle like any priced entry. A price written beside CMP is a
pending order at that number (D03) and is not handled here.

Pure functions only (no I/O): the handler fetches the candle; this module decides and words.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

_SYMBOL = re.compile(r"(?<![A-Za-z0-9])#?([A-Z][A-Z0-9]{1,9})(?:\s*/\s*|\s*)?(USDT|USDC)?(?![A-Za-z0-9])")
_NOT_SYMBOLS = frozenset({"LONG", "SHORT", "ENTRY", "STOP", "STOPLOSS", "SL", "TP", "TP1", "TP2", "TP3", "TP4", "TP5", "CMP", "LEV",
                          "TARGET", "TARGETS", "BUY", "SELL", "USDT", "USDC", "USD", "H1", "H4", "D1", "TEST", "ONLY", "NOT", "THE", "AND"})
SOURCE_POST_TIME_CANDLE = "POST_TIME_CANDLE"
MARKET_LINE_PREFIX = "Entry: "


def candidate_symbols(text: Optional[str], limit: int = 3) -> list:
    """Exchange symbols (BASEUSDT) the post may be about, in order of appearance. Only a lookup key: the exchange confirms
    which exist, and the AI reading's own asset must equal the one the price came from."""
    out: list = []
    for m in _SYMBOL.finditer(str(text or "")):
        base, quote = m.group(1), m.group(2) or "USDT"
        if base in _NOT_SYMBOLS or base.endswith(("USDT", "USDC")) and quote and base == quote:
            continue
        if base.endswith("USDT") and len(base) > 4:
            sym = base
        else:
            sym = base + quote
        if sym not in out:
            out.append(sym)
        if len(out) >= limit:
            break
    return out


def resolve_market_entry_candle(candles: Iterable[Any], decision_time: datetime) -> Optional[tuple]:
    """(price, source, candle_open_time): the decision candle itself, the first candle at or after the post time and
    no more than two minutes later (the same rule the replay uses for its reference price). The open time travels
    with the price so a card never attributes the next candle's open to the post minute. None when not in the data."""
    start = decision_time if decision_time.tzinfo else decision_time.replace(tzinfo=timezone.utc)
    eligible = []
    for c in candles or []:
        ot = c.open_time if c.open_time.tzinfo else c.open_time.replace(tzinfo=timezone.utc)
        if start <= ot <= start + timedelta(minutes=2):
            eligible.append((ot, c))
    if not eligible:
        return None
    open_time, candle = min(eligible, key=lambda x: x[0])
    try:
        d = Decimal(str(candle.open))
    except (InvalidOperation, ValueError):
        return None
    return (d, SOURCE_POST_TIME_CANDLE, open_time) if d.is_finite() and d > 0 else None


def resolve_market_entry(candles: Iterable[Any], decision_time: datetime) -> Optional[tuple]:
    """(price, source): resolve_market_entry_candle without the open time, for existing callers."""
    found = resolve_market_entry_candle(candles, decision_time)
    return found[:2] if found else None


def entry_line(price: Any, zone_to: Any = None) -> str:
    """The line the system adds for the reader: the entry as the post-time candle price. System-authored, labelled."""
    d = Decimal(str(price))
    base = f"{MARKET_LINE_PREFIX}{format(d.normalize(), 'f')} (market price at post time, added by the system"
    if zone_to not in (None, ""):
        return base + f"; the post's zone runs from this price to {zone_to}, which is its far edge)"
    return base + ")"


def augmented_text(text: str, market_entry: Optional[dict]) -> str:
    """The post plus the system's entry line, when a market entry price was recorded for it."""
    if not isinstance(market_entry, dict) or market_entry.get("price") in (None, ""):
        return text
    try:
        return f"{text}\n{entry_line(market_entry['price'], market_entry.get('zone_to'))}"
    except (InvalidOperation, ValueError):
        return text


def card_note(market_entry: Optional[dict]) -> Optional[str]:
    if not isinstance(market_entry, dict) or market_entry.get("price") in (None, ""):
        return None
    zone = f"، المنطقة تمتد إلى {market_entry['zone_to']}" if market_entry.get("zone_to") else ""
    return f"الدخول بالسعر الحالي (CMP{zone}): سُجّل عند سعر شمعة وقت النشر {market_entry['price']} (مصدر السعر: شمعة السوق، لا رقم مكتوب في الرسالة)"


ARRIVAL_TIMEOUT_SECONDS = 3.0
ARRIVAL_CLIENT_TIMEOUT = 3.0  # per request, no retry: the worker thread cannot be cancelled, so it must end by itself


def _bounded_provider():
    """The same historical provider the market-entry path uses, with its client limited to ONE request of at most
    ARRIVAL_CLIENT_TIMEOUT seconds (no backoff retries), so an abandoned worker thread ends on its own."""
    from capitalguard.infrastructure.market.binance_client import BinanceClient
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

    class _OneShotClient(BinanceClient):
        def get_historical_ohlcv(self, **kw):
            kw["timeout_seconds"] = ARRIVAL_CLIENT_TIMEOUT
            kw["max_retries"] = 0
            return super().get_historical_ohlcv(**kw)

    return BinanceHistoricalOhlcvProvider(client=_OneShotClient())


async def capture_arrival(asset: Any, market: Any, post_time: Optional[datetime], timeout: float = ARRIVAL_TIMEOUT_SECONDS,
                          provider: Any = None) -> Optional[dict]:
    """The arrival price (M2): the open of the 1m decision candle at the ORIGINAL post time, on the item's own market,
    fetched once. One lookup, no waiting, one request without retry, hard time limit. Returns {price, source, at} or None; never raises, so a missing
    candle or a slow exchange never blocks the trade (it is simply stored without an arrival)."""
    if post_time is None or not asset:
        return None
    import asyncio
    try:
        start = post_time if post_time.tzinfo else post_time.replace(tzinfo=timezone.utc)
        if provider is None:
            provider = _bounded_provider()
        kind = "SPOT" if str(market or "").strip().upper() == "SPOT" else "FUTURES"
        candles, _endpoint, _coverage = await asyncio.wait_for(asyncio.to_thread(
            provider.fetch_with_coverage, asset=str(asset).upper(), market=kind, interval="1m",
            start=start, end=start + timedelta(minutes=4), limit=10), timeout=timeout)
        found = resolve_market_entry(candles, start)
    except Exception:
        return None
    if not found:
        return None
    return {"price": format(found[0], "f"), "source": found[1], "at": start}
