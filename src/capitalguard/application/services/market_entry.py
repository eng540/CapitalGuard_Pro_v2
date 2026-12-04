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

_ENTRY_WORD = re.compile(r"\bentr(?:y|ies)\b|\benter\b|(?<!\w)(?:ال)?دخول(?!\w)", re.IGNORECASE)
_MARK = re.compile(
    r"\bcmp\b|right\s+here|at\s+market|market\s+price|current\s+price|(?:entry|enter)\s+now|"
    r"بالسعر\s+الحالي|السعر\s+الحالي|بسعر\s+السوق|سعر\s+السوق|دخول\s+فوري|الدخول\s+فوري|من\s+هنا",
    re.IGNORECASE,
)
_LABEL = re.compile(r"(?<!\w)(?:entry|entries|tp|target|targets|sl|e|t|دخول|هدف)\s*#?\s*\d{1,2}(?!\d|[.,]\d)\s*[)\]:.\-–—=➜→>]*", re.IGNORECASE)
_PCT = re.compile(r"\(?\s*\d+(?:\.\d+)?\s*%\s*\)?")
_NUM = re.compile(r"(?<![\w.,])[0-9][0-9,]*(?:\.[0-9]+)?(?![\w])")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
_AR_FOLD = str.maketrans({"ى": "ي", "ئ": "ي", "ة": "ه", "أ": "ا", "إ": "ا", "آ": "ا", "ـ": None})
_AR_MARKS = re.compile("[\u064b-\u065f\u0670]")


def _fold(text) -> str:
    """Arabic spelling variants (alef maksura/ya, ta marbuta/ha, hamza forms, diacritics) must never decide whether a
    post is read: every pattern below runs on folded text."""
    return _AR_MARKS.sub("", str(text or "")).translate(_AR_FOLD).translate(_AR_DIGITS)
_SYMBOL = re.compile(r"(?<![A-Za-z0-9])#?([A-Z][A-Z0-9]{1,9})(?:\s*/\s*|\s*)?(USDT|USDC)?(?![A-Za-z0-9])")
_NOT_SYMBOLS = frozenset({"LONG", "SHORT", "ENTRY", "STOP", "STOPLOSS", "SL", "TP", "TP1", "TP2", "TP3", "TP4", "TP5", "CMP", "LEV",
                          "TARGET", "TARGETS", "BUY", "SELL", "USDT", "USDC", "USD", "H1", "H4", "D1", "TEST", "ONLY", "NOT", "THE", "AND"})
SOURCE_POST_TIME_CANDLE = "POST_TIME_CANDLE"
MARKET_LINE_PREFIX = "Entry: "


def _entry_line_kinds(text: str) -> tuple[int, int]:
    """(market-marked entry lines with no price, entry lines that carry a price)."""
    marked = priced = 0
    for raw in _fold(text).splitlines():
        ln = re.sub(r"\s+", " ", raw).strip()
        if not ln or not _ENTRY_WORD.search(ln):
            continue
        rest = _NUM.search(_PCT.sub(" ", _LABEL.sub(" ", ln)))
        if _MARK.search(ln) and rest is None:
            marked += 1
        elif rest is not None:
            priced += 1
    return marked, priced


_ZONE_CONNECT = re.compile(r"(?:الى|الي|إلى|حتى|حتي|\bto\b|\buntil\b|\btill\b|[-–—→])", re.IGNORECASE)
_FROM_MARK = re.compile(r"من\s+(?:ال)?سعر\s+الحالي|من\s+هنا|\bfrom\s+(?:the\s+)?(?:current|market)\s+price|\bfrom\s+cmp\b|من\s+cmp", re.IGNORECASE)


def zone_from_market(text: Optional[str]) -> Optional[str]:
    """The far edge of an entry ZONE that starts at the current price ('entry zone from the current price to 3083'), else
    None. The zone contains the post-time price, so it is an immediate entry at that price (register D04); the far edge
    is kept as the zone's edge, never as a second entry."""
    found = None
    for raw in _fold(text).splitlines():
        ln = re.sub(r"\s+", " ", raw).strip()
        if not ln or not _ENTRY_WORD.search(ln) or not _FROM_MARK.search(ln):
            continue
        after = _FROM_MARK.split(ln, maxsplit=1)[-1]
        nums = _NUM.findall(_PCT.sub(" ", _LABEL.sub(" ", after)))
        if len(nums) == 1 and _ZONE_CONNECT.search(after):
            if found is not None:
                return None
            found = nums[0].replace(",", "")
    return found


def states_market_entry(text: Optional[str]) -> bool:
    """True when the post's entry is the current price with no number written anywhere: one market-marked entry line and
    no priced entry line (a second leg or a priced leg makes it a multi-leg plan, handled elsewhere)."""
    if zone_from_market(text) is not None:
        marked, priced = _entry_line_kinds(text or "")
        return priced <= 1   # the zone line is the only priced entry line
    marked, priced = _entry_line_kinds(text or "")
    return marked == 1 and priced == 0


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


def resolve_market_entry(candles: Iterable[Any], decision_time: datetime) -> Optional[tuple]:
    """(price, source): the open of the decision candle, the first candle at or after the post time and no more than two
    minutes later (the same rule the replay uses for its reference price). None when that candle is not in the data."""
    start = decision_time if decision_time.tzinfo else decision_time.replace(tzinfo=timezone.utc)
    eligible = []
    for c in candles or []:
        ot = c.open_time if c.open_time.tzinfo else c.open_time.replace(tzinfo=timezone.utc)
        if start <= ot <= start + timedelta(minutes=2):
            eligible.append((ot, c))
    if not eligible:
        return None
    price = min(eligible, key=lambda x: x[0])[1].open
    try:
        d = Decimal(str(price))
    except (InvalidOperation, ValueError):
        return None
    return (d, SOURCE_POST_TIME_CANDLE) if d.is_finite() and d > 0 else None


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
