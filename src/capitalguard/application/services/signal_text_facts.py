"""Facts read from the source text by code (no AI, no network): unit expansion, entry zone, close-conditioned stop.

The AI reads the post; this module verifies against the text and expands what the AI is known to leave unexpanded
(K / الف units). It never invents a number: every value returned comes from a token in the text, with its span.
A zone is returned as (low, high) and is never collapsed to one end. Nothing here is wired into live routing yet."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

_AR = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
_UNIT = r"(?:k|K|ك|الف|ألف|آلاف|الاف|الآف)"
_N = r"\d[\d,]*(?:\.\d+)?"
_DASH = r"\s*(?:-|–|—|~|to|إلى|الى|حتى)\s*"
# "89-93K" / "89 - 93 الف": one shared unit for both ends. Checked before the single-number pattern.
_RANGE = re.compile(rf"(?<![\w.])({_N}){_DASH}({_N})\s*({_UNIT})?(?![\w])", re.IGNORECASE)
_SINGLE = re.compile(rf"(?<![\w.])({_N})\s*({_UNIT})?(?![\w])", re.IGNORECASE)
_STOP_WORDS = re.compile(r"stop\s*loss|stoploss|\bsl\b|\bstop\b|وقف|ستوب|الوقف", re.IGNORECASE)
_OTHER_ROLE = re.compile(r"targets?|tp\s*\d*|tgt|take\s*profit|هدف|اهداف|أهداف|الهدف|stop|sl\b|وقف|ستوب", re.IGNORECASE)
_ENTRY_WORDS = re.compile(r"entry|enter|buy|sell|دخول|الدخول|شراء|بيع|منطقة", re.IGNORECASE)
_TF = {"daily": "DAILY", "weekly": "WEEKLY", "monthly": "MONTHLY", "يومي": "DAILY", "اسبوعي": "WEEKLY", "أسبوعي": "WEEKLY",
       "شهري": "MONTHLY", "4h": "H4", "hourly": "H1", "ساعة": "H1"}
_ABOVE = ("above", "over", "beyond", "فوق", "أعلى", "اعلى")
_BELOW = ("below", "under", "تحت", "أسفل", "اسفل", "بتحت")
_CLOSE = re.compile(
    rf"(?P<tf1>daily|weekly|monthly|4h|hourly)?\s*(?:candle\s*)?closes?\b\s*(?:on\s*(?:a\s*)?(?:daily|weekly|monthly)\s*)?(?P<dir>above|over|beyond|below|under)\s*(?P<num>{_N})\s*(?P<unit>{_UNIT})?"
    rf"|(?:[إا]غلاق|يغلق)\s*(?P<tf2>يومي|اسبوعي|أسبوعي|شهري|ساعة)?\s*(?P<dir2>فوق|أعلى|اعلى|تحت|أسفل|اسفل|بتحت)\s*(?P<num2>{_N})\s*(?P<unit2>{_UNIT})?",
    re.IGNORECASE,
)


def _d(s: str) -> Optional[Decimal]:
    try:
        return Decimal(s.replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _x(v: Decimal, unit: Optional[str]) -> Decimal:
    return v * 1000 if unit else v


def price_tokens(raw: str) -> list[dict]:
    """Every number in the text as {span, literal, value, unit}: value is the literal times 1000 when a unit follows
    (a range shares its trailing unit). Spans refer to the digit-normalised text, which has the same length."""
    text = (raw or "").translate(_AR)
    out: list[dict] = []
    taken: list[tuple] = []
    for m in _RANGE.finditer(text):
        a, b, unit = _d(m.group(1)), _d(m.group(2)), m.group(3)
        if a is None or b is None:
            continue
        taken.append(m.span())
        out.append({"span": [m.start(1), m.end(1)], "literal": a, "value": _x(a, unit), "unit": bool(unit), "range_end": False})
        out.append({"span": [m.start(2), m.end(2)], "literal": b, "value": _x(b, unit), "unit": bool(unit), "range_end": True})
    for m in _SINGLE.finditer(text):
        if any(s <= m.start() < e for s, e in taken):
            continue
        v = _d(m.group(1))
        if v is not None:
            out.append({"span": [m.start(1), m.end(1)], "literal": v, "value": _x(v, m.group(2)), "unit": bool(m.group(2)), "range_end": False})
    return sorted(out, key=lambda t: t["span"][0])


def expand_value(raw: str, value: Any) -> tuple[Any, Optional[list]]:
    """AI gave `value`. When the only text token equal to it carries a K/الف unit, return (value x 1000, span): the
    unit expansion the AI does not do. Otherwise (value, None). A bare token with the same literal keeps the value."""
    v = _d(str(value)) if value is not None else None
    if v is None:
        return value, None
    matches = [t for t in price_tokens(raw) if t["literal"] == v]
    if matches and all(t["unit"] for t in matches):
        return (v * 1000), matches[0]["span"]
    return value, None


def entry_zone(raw: str) -> Optional[dict]:
    """The first range of two prices that sits under an entry marker (before the first stop marker), as
    {"low", "high", "span"} with units expanded. None when there is no range: a single entry is not a zone."""
    text = (raw or "").translate(_AR)
    stop = _STOP_WORDS.search(text)
    limit = stop.start() if stop else len(text)
    for m in _RANGE.finditer(text, 0, limit):
        window = text[max(0, m.start() - 45):m.start()]
        entry_hits = [x.start() for x in _ENTRY_WORDS.finditer(window)]
        other_hits = [x.start() for x in _OTHER_ROLE.finditer(window)]
        if not entry_hits or (other_hits and max(other_hits) > max(entry_hits)):
            continue  # the nearest marker before the range must be an entry marker
        a, b, unit = _d(m.group(1)), _d(m.group(2)), m.group(3)
        if a is None or b is None or a == b:
            continue
        low, high = sorted((_x(a, unit), _x(b, unit)))
        return {"low": low, "high": high, "span": [m.start(1), m.end(2)]}
    return None


def close_stop(raw: str) -> Optional[dict]:
    """A stop that fires on a candle CLOSE, not on touch: {"timeframe", "direction": ABOVE|BELOW, "price", "span"}.
    Never the same as a plain stop price: touching the level must not stop the trade out."""
    text = (raw or "").translate(_AR)
    m = _CLOSE.search(text)
    if not m:
        return None
    tf_raw = (m.group("tf1") or m.group("tf2") or "").lower()
    direction = m.group("dir") or m.group("dir2")
    num = _d(m.group("num") or m.group("num2"))
    unit = m.group("unit") or m.group("unit2")
    if num is None:
        return None
    d = "ABOVE" if direction.lower() in _ABOVE else "BELOW"
    if not tf_raw:  # "stop on a daily close above": the timeframe sits before "close" or before the direction
        pre = text[max(0, m.start() - 25):m.start()].lower()
        tf_raw = next((k for k in _TF if k in pre), "")
    return {"timeframe": _TF.get(tf_raw, "UNSPECIFIED"), "direction": d, "price": _x(num, unit), "span": [m.start(), m.end()]}
