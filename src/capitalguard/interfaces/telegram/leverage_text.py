"""Read a leverage value from a trade message, display only.

Accepts "20x", "x20", "20X", "leverage 20", "lev: 20", "رافعة 20", "الرافعة: 20x". If the text names more than one
different value, nothing is returned: an unclear leverage is never guessed. Range 1..1000.
"""
import re

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_PATTERNS = (
    re.compile(r"(?<![\w.])(\d{1,4})\s*[xX×](?![\w])"),
    re.compile(r"(?<![\w])[xX×]\s*(\d{1,4})(?![\w.])"),
    re.compile(r"(?:leverage|lev|الرافعة|رافعة)\s*[:=]?\s*[xX×]?\s*(\d{1,4})", re.IGNORECASE),
)


def extract_leverage(text) -> str | None:
    if not text:
        return None
    clean = str(text).translate(_AR_DIGITS)
    values = set()
    for pattern in _PATTERNS:
        for match in pattern.finditer(clean):
            value = int(match.group(1))
            if 1 <= value <= 1000:
                values.add(value)
    if len(values) != 1:
        return None
    return f"{values.pop()}x"
