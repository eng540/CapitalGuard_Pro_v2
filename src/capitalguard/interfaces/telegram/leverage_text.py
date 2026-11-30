"""Read a leverage value from a trade message, display only.

Accepts "20x", "x20", "20X", "leverage 20", "lev: 20", "رافعة 20", "الرافعة: 20x". If the text names more than one
different value, nothing is returned: an unclear leverage is never guessed. Range 1..1000.
"""
import re

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_NOT_LEVERAGE_AFTER = r"(?!\s*(?:reward|risk|rr\b|profit|gain|target|targets|tp\d?|tps|move|return|payout))"
_NOT_LEVERAGE_BEFORE = r"(?<!tp\d\s)(?<!tp\s)(?<!target\s)(?<!targets\s)"
_CONTEXT_BEFORE = re.compile(r"(reward|risk|rr|profit|gain|target|targets|tp\d?)\W*(\d+\W*)?$", re.IGNORECASE)
_PATTERNS = (
    re.compile(_NOT_LEVERAGE_BEFORE + r"(?<![\w.])(\d{1,4})\s*[xX×](?![\w])" + _NOT_LEVERAGE_AFTER, re.IGNORECASE),
    re.compile(_NOT_LEVERAGE_BEFORE + r"(?<![\w])[xX×]\s*(\d{1,4})(?![\w.])" + _NOT_LEVERAGE_AFTER, re.IGNORECASE),
    re.compile(r"(?:leverage|lev|الرافعة|رافعة)\s*[:=]?\s*[xX×]?\s*(\d{1,4})", re.IGNORECASE),
)


def extract_leverage(text) -> str | None:
    if not text:
        return None
    clean = str(text).translate(_AR_DIGITS)
    values = set()
    for pattern in _PATTERNS:
        for match in pattern.finditer(clean):
            if pattern is not _PATTERNS[2] and _CONTEXT_BEFORE.search(clean[max(0, match.start() - 14):match.start()]):
                continue
            value = int(match.group(1))
            if 1 <= value <= 1000:
                values.add(value)
    if len(values) != 1:
        return None
    return f"{values.pop()}x"
