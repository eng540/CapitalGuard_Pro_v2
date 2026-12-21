"""Deterministic label for a message that reports an already finished trade (a "closed result" card).

Display and counting only. It never blocks, rejects or changes a simulation: by the owner's decision a closed-result
card is recorded, labeled and simulated like any other recommendation.
"""
from __future__ import annotations

import re
from typing import Optional

_MARKER = re.compile(r"trade\s*closed|final\s*close|net\s*result|تم\s*إغلاق\s*الصفقة|نتيجة\s*الصفقة", re.I)
# Posts often put an emoji between the label and the number ("Result: 🟢 +6.23%"); symbols only, never letters or digits.
_PCT = re.compile(r"(?:(?:net\s*)?result|النتيجة)\s*[:：]?[^\w+\-%\n]{0,12}([+-]?\d+(?:\.\d+)?)\s*[%٪]", re.I)
_EXIT = re.compile(r"(?:exit|close)\s*price\s*[:：]?[^\w\n]{0,12}([\d,]+(?:\.\d+)?)|(?<![\w])exit\s*[:：][^\w\n]{0,12}([\d,]+(?:\.\d+)?)|(?:سعر\s*(?:الخروج|الإغلاق)(?:\s+الفعلي)?|(?:الخروج|الإغلاق)\s+الفعلي)\s*[:：]?\s*([\d,]+(?:\.\d+)?)", re.I)


def classify_closed_result(raw_text: Optional[str]) -> Optional[dict]:
    """Returns {"stated_result_pct", "exit_price"} when the text is a finished-trade report, else None.
    Needs a closed marker AND (a stated result percent or an exit price)."""
    text = raw_text or ""
    if not _MARKER.search(text):
        return None
    pct = _PCT.search(text)
    ex = _EXIT.search(text)
    if not pct and not ex:
        return None
    exit_price = None
    if ex:
        exit_price = (ex.group(1) or ex.group(2) or ex.group(3) or "").replace(",", "") or None
    return {"stated_result_pct": pct.group(1) if pct else None, "exit_price": exit_price}
