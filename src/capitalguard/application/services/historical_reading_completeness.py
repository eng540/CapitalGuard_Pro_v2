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
    return out


def unread_numbers(text: str, record: dict | None) -> list[str]:
    """Price-like numbers in the post that the record does not carry (counts only are reported upstream)."""
    if not record:
        return []
    t = (text or "").translate(_AR)
    t = re.sub(r"https?://\S+", " ", t)
    carried = _carried(record)
    missing: list[str] = []
    for m in _TOKEN.finditer(t):
        raw, suffix = m.group(1), m.group(2)
        if suffix or "%" in t[max(0, m.start() - 2):m.start()]:
            continue  # percent (either side), leverage, timeframe
        if "." not in raw:
            continue  # only decimal prices are judged; whole numbers are ranks, ids and leverage
        v = _d(raw)
        if v is None or _GLUED.search(t[m.start():m.start() + 24]):
            continue  # glued digit runs cannot be split without guessing
        if v not in carried and raw not in missing:
            missing.append(raw)
    return missing
