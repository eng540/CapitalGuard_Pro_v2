"""One-line channel event replies (owner-approved face 2k, 2026-12-23).

Every channel event reply is a single line carrying its meaning, the asset
tag and the side; the per-channel display number is appended at delivery
time by the outbox (``append_display_number``), because the same event is
published to several channels under different numbers. No buttons, no
explanation, no internal identifier, no basis or time in the phrase — the
updated card and the record carry the detail.
"""
from decimal import Decimal, InvalidOperation
import html
import re


def _number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and abs(number) < Decimal('1e22') else None


def face_price(value) -> str | None:
    """Face price: thousands separators, written decimals only, no padding."""
    number = _number(value)
    if number is None or number <= 0:
        return None
    text = format(number.normalize(), 'f')
    whole, _, frac = text.partition('.')
    grouped = f"{int(whole):,}" if whole.lstrip('-').isdecimal() else whole
    return grouped + (f".{frac}" if frac else "")


def face_percent(value, *, signed: bool = True) -> str | None:
    number = _number(value)
    if number is None:
        return None
    return f"{number:+.2f}%" if signed else f"{number:.2f}%"


def face_share(value) -> str | None:
    number = _number(value)
    if number is None or not (Decimal(0) <= number <= Decimal(100)):
        return None
    return format(number.normalize(), 'f') + "%"


def event_line(icon: str, asset, side, phrase: str) -> str:
    """``{icon} #{ASSET} {LONG|SHORT} — {phrase}`` (number appended later).

    An unusable asset/side is omitted rather than printed raw; the phrase
    itself is always a controlled Arabic event sentence from the producer.
    """
    symbol = str(getattr(asset, 'value', asset) or '').strip().upper()
    direction = str(getattr(side, 'value', side) or '').strip().upper()
    head = icon
    if re.fullmatch(r'[A-Z0-9]{3,24}', symbol):
        head += f" #{symbol}"
    if direction in ('LONG', 'SHORT'):
        head += f" {direction}"
    return f"{head} — {html.escape(phrase, quote=False)}"


def append_display_number(text: str, display_number) -> str:
    """Append `` · #N`` once; legacy queued text gets the same suffix."""
    if type(display_number) is not int or display_number <= 0 or not text:
        return text
    suffix = f" · #{display_number}"
    if text.rstrip().endswith(suffix):
        return text
    return text.rstrip() + suffix
