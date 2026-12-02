"""A written price range ("HODL Target - $0.38 - $0.50") is one target, not two."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Optional


def _dec(value: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


_RANGE = re.compile(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:-|\u2013|\u2014|to)\s*\$?\s*(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)


def _mentions(text: str, number: str) -> int:
    return len(re.findall(r"(?<![\d.])" + re.escape(number) + r"(?![\d])", text))


def drop_range_tops(prices: list, raw_text: Optional[str]) -> list:
    """Drops the LAST target when the message writes it only as the top of a range "a - b" whose bottom a is also written
    on its own as a target (FET: "TP5: 0.38" then "HODL Target - $0.38 - $0.50": 0.5 is not a sixth target).
    Deliberately narrow, because a missing real target is worse than a phantom one: only the last target, only when b
    is written once, a is written elsewhere, and the range is not part of a dash chain ("82000 - 82500 - 83000").
    Display only; never rejects. When unsure, keeps."""
    if len(prices) < 2 or not raw_text:
        return list(prices)
    text = raw_text.replace(",", "")
    values = [_dec(p) for p in prices]
    last = values[-1]
    if last is None or any(v is None for v in values):
        return list(prices)
    for m in _RANGE.finditer(text):
        lo, hi = _dec(m.group(1)), _dec(m.group(2))
        if lo is None or hi is None or hi != last or hi <= lo or lo not in values[:-1]:
            continue
        if _mentions(text, m.group(2)) != 1 or _mentions(text, m.group(1)) < 2:
            continue
        if any(_dec(o.group(2)) == lo for o in _RANGE.finditer(text) if o.start() != m.start()):
            continue  # a's own bottom is the top of another range: overlapping ranges are target lists, keep all
        before = text[: m.start()]
        after = text[m.end():]
        if re.search(r"\d\s*(?:-|\u2013|\u2014|to)\s*\$?\s*$", before, re.IGNORECASE):
            continue  # "x - lo - hi": a chain of targets
        if re.match(r"\s*(?:-|\u2013|\u2014|to\b)\s*\$?\s*\d", after, re.IGNORECASE):
            continue  # "lo - hi - y": a chain of targets
        return list(prices[:-1])
    return list(prices)
