"""F-72: CallbackBuilder.create limits by BYTES (Telegram: 1-64 bytes), not characters."""
import logging

import pytest

from capitalguard.interfaces.telegram import keyboards
from capitalguard.interfaces.telegram.keyboards import CallbackBuilder, CallbackDataTooLongError

SECRET = "SECRET-token-ABC123"


def test_arabic_text_over_64_bytes_is_rejected_not_cut():
    with pytest.raises(CallbackDataTooLongError) as ei:
        CallbackBuilder.create("ns", "act", "ب" * 64)  # 64 chars, 128 bytes
    assert "ب" not in str(ei.value)


def test_exactly_64_bytes_is_unchanged_and_65_is_rejected_never_a_prefix_id():
    p = "a" * (64 - len("ns:act:"))
    out = CallbackBuilder.create("ns", "act", p)
    assert out == "ns:act:" + p and len(out.encode()) == 64
    with pytest.raises(CallbackDataTooLongError):
        CallbackBuilder.create("ns", "act", p + "9")  # would have become a colliding prefix id


def test_multibyte_exactly_at_64_bytes_is_accepted():
    p = "ب" * ((64 - len("ns:act:")) // 2)  # 57 bytes left -> 28 chars = 56 bytes
    out = CallbackBuilder.create("ns", "act", p)
    assert len(out.encode()) <= 64 and out.endswith(p)


def test_short_data_is_unchanged():
    assert CallbackBuilder.create("ns", "act", 5, "x") == "ns:act:5:x"


def test_overlimit_warning_logs_sizes_not_the_callback_content():
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = H(level=logging.DEBUG)
    lg = keyboards.logger
    old = (lg.level, lg.disabled)
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    lg.disabled = False
    try:
        with pytest.raises(CallbackDataTooLongError):
            CallbackBuilder.create("ns", "act", SECRET + "x" * 80)
    finally:
        lg.removeHandler(h)
        lg.setLevel(old[0])
        lg.disabled = old[1]
    assert records
    text = "\n".join(r.getMessage() for r in records)
    assert SECRET not in text and "bytes" in text


def test_under_64_characters_but_over_64_bytes_is_rejected():
    p = "ب" * 30  # 7+30=37 characters, 67 bytes
    assert len("ns:act:" + p) < 64 and len(("ns:act:" + p).encode()) > 64
    with pytest.raises(CallbackDataTooLongError):
        CallbackBuilder.create("ns", "act", p)
