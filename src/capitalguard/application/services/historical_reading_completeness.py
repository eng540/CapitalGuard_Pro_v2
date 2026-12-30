"""Generic completeness check of an AI reading against the post (owner 50760269 and 50767844).

A verifier, not a reader, and not format-aware: it never produces values and holds no per-format patterns. Every
price-like number written in the post must be carried by the record (entry, entry_high, stop, any target). A number the
record does not carry means the AI left something out, so the reading is re-asked. Percentages, leverage and timeframes
are not prices and are skipped.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

_AR = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
_TOKEN = re.compile(r"(?<![\d.])(\d[\d,]*(?:\.\d+)?)(?![\d])(\s*(?:%|x\b|×|[hHdDwWmM]\b|ساعة|ساعات|يوم))?")
_TRUNCATED = re.compile(r"(?<![\d.,])(\d{1,6})\.(?!\d)")
_DECIMAL_NEAR = re.compile(r"\d+\.\d+")
_GLUED = re.compile(r"\d+\.\d+\.\d")


def _d(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _carried(record: dict) -> set[Decimal]:
    out: set[Decimal] = set()
    for key in ("entry", "entry_high", "stop_loss"):
        v = _d(record.get(key)) if record.get(key) is not None else None
        if v is not None:
            out.add(v)
    for t in record.get("targets") or []:
        v = _d(t.get("price") if isinstance(t, dict) else t)
        if v is not None:
            out.add(v)
    for t in record.get("entry_levels") or record.get("entries") or record.get("entry_terms") or []:
        v = _d(t.get("price") if isinstance(t, dict) else t)
        if v is not None:
            out.add(v)
    return out


_AVERAGE_LINE = re.compile(r"average|avg|متوسط", re.IGNORECASE)


def _derived_average(record: dict) -> Decimal | None:
    """The weighted average of the carried entry legs (simple mean when no
    weights are stated), or None with fewer than two legs. A labelled
    average line stating exactly this value is derived from legs the
    reading already carries, never an unread level."""
    legs = record.get("entry_levels") or record.get("entries") or record.get("entry_terms") or []
    prices, weights = [], []
    for leg in legs:
        if not isinstance(leg, dict):
            return None
        price = _d(leg.get("price"))
        if price is None:
            return None
        prices.append(price)
        weight = leg.get("weight_pct", leg.get("weight", leg.get("pct")))
        weights.append(_d(weight) if weight not in (None, "") else None)
    if len(prices) < 2:
        return None
    if all(w is not None and w > 0 for w in weights):
        return sum(p * w for p, w in zip(prices, weights)) / sum(weights)
    if any(w is not None for w in weights):
        # Partial weights: the derived average is unknowable; never fall
        # back to the simple mean and call a stated average derived.
        return None
    return sum(prices) / len(prices)


def _median(values: set[Decimal]) -> Decimal | None:
    ordered = sorted(values)
    return ordered[len(ordered) // 2] if ordered else None


_QUOTE_LINE = re.compile(r"^\W*(?:last\s+|current\s+|live\s+)?price\s*[:：]|^\W*(?:السعر\s+الحالي|آخر\s+سعر|السعر)\s*[:：]", re.IGNORECASE)
_LEVEL_WORD = re.compile(r"entry|stop|\bsl\b|\btp\s*\d|target|دخول|وقف|هدف", re.IGNORECASE)


def _title_quote_span(text: str, record: dict, carried: set) -> tuple | None:
    """Span of the first line when it is only a symbol with its live quote ("#BTCUSDT • 91,921.10"): it holds the
    asset's name and exactly one price-like number, and the record carries none of that line's numbers. Structural:
    a trade level never sits alone beside the bare symbol in the title; any carried number on the line cancels this."""
    asset = str(record.get("asset") or "").upper()
    base = re.sub(r"(USDT|USDC|BUSD|USD|PERP)$", "", asset.replace("/", "").replace("-", ""))
    if not base:
        return None
    start = 0
    while start < len(text) and text[start] in "\r\n":
        start += 1
    end = text.find("\n", start)
    end = len(text) if end < 0 else end
    line = text[start:end]
    if base not in line.upper().replace("/", "").replace("-", ""):
        return None
    nums = [m for m in _TOKEN.finditer(line) if not m.group(2) and "." in m.group(1)]
    if len(nums) != 1 or len(_TOKEN.findall(line)) != 1:
        return None
    if any((_d(m.group(1)) in carried) for m in _TOKEN.finditer(line)):
        return None
    return (start, end)


def unread_numbers(text: str, record: dict | None) -> list[str]:
    """Price-like numbers in the post that the record does not carry.

    A number is judged only when it looks like a price of this post: its magnitude is close to the prices the record
    carries (so R:R values, risk sizes, counts and ranks of another scale are never flagged), and it is not glued to
    letters (TP1), a ratio or clock time (1:3, 14:30), or an integer date part (2024-04-22, 22/04). Whole numbers are
    judged too, but only when the carried prices are themselves at least 10 (so 2500 and 65000 count; list numbers do not).
    Structural and scale-based only; no word lists or per-format patterns."""
    if not record:
        return []
    t = (text or "").translate(_AR)
    t = re.sub(r"https?://\S+", " ", t)
    carried = _carried(record)
    mid = _median(carried)
    if mid is None or mid <= 0:
        return []
    low, high = mid / Decimal("2.5"), mid * Decimal("2.5")
    missing: list[str] = []
    quote = _title_quote_span(t, record, carried)
    for m in _TRUNCATED.finditer(t):
        # A price cut off at its decimal point ("2." in a list of 1.xx targets) holds no value: no reading can carry it
        # exactly, so it is always reported (the AI may not complete it by guessing; the card says it was truncated).
        v = _d(m.group(1))
        if (m.start() == 0 or t[m.start() - 1] in "\r\n") and re.match(r"[ \t]+\d", t[m.end():]):
            continue  # a "1. 1.35" list ordinal at a line start, not a cut-off price (the price itself is still judged)
        around = t[max(0, m.start() - 12):m.start()] + " " + t[m.end():m.end() + 12]
        if not _DECIMAL_NEAR.search(around):
            continue  # only a cut-off price sitting next to full prices; a lone "3." is a list number
        if v is not None and low <= v <= high and (m.group(1) + ".") not in missing:
            missing.append(m.group(1) + ".")
    for m in _TOKEN.finditer(t):
        raw, suffix = m.group(1), m.group(2)
        before = t[max(0, m.start() - 2):m.start()]
        after = t[m.end():m.end() + 2]
        if suffix or "%" in before or "%" in after[:1]:
            continue  # percent (either side), leverage, timeframe
        if m.start() > 0 and t[m.start() - 1].isalpha():
            continue  # glued to letters (TP1, SL2)
        if t[m.end():m.end() + 1] == ":" or (m.start() > 0 and t[m.start() - 1] == ":"):
            continue  # ratio or clock time
        _ls = t.rfind("\n", 0, m.start()) + 1
        _le = t.find("\n", m.end())
        _line = t[_ls:(len(t) if _le < 0 else _le)]
        if _QUOTE_LINE.match(_line) and not _LEVEL_WORD.search(_line):
            continue  # the live quote of a status post ("Price: 0.09424 (+13.5%)"): a price, never a trade level
        if _AVERAGE_LINE.search(_line):
            derived = _derived_average(record)
            if derived is not None and _d(raw) == derived:
                continue  # labelled average of the carried legs: derived, not an unread level
        whole = "." not in raw
        if whole and (mid < 10 or t[m.end():m.end() + 1] in {")", "."}):
            continue
        if whole and (re.match(r"[-/]\d", after) or re.search(r"\d[-/]$", t[max(0, m.start() - 2):m.start()])):
            continue  # integer date part
        if quote is not None and quote[0] <= m.start() < quote[1]:
            continue  # the market price printed beside the symbol in the title line is a quote, not a trade level
        v = _d(raw)
        if v is None or _GLUED.search(t[m.start():m.start() + 24]):
            continue  # glued digit runs cannot be split without guessing
        if not (low <= v <= high):
            continue  # another scale than this post's prices
        if v not in carried and raw not in missing:
            missing.append(raw)
    return missing
