"""F-72: CallbackBuilder.create limits by BYTES (Telegram: 1-64 bytes), not characters."""
import logging

from capitalguard.interfaces.telegram import keyboards
from capitalguard.interfaces.telegram.keyboards import CallbackBuilder

SECRET = "SECRET-token-ABC123"


def test_arabic_text_over_64_bytes_is_cut_to_at_most_64_bytes_on_a_character_boundary():
    out = CallbackBuilder.create("ns", "act", "ب" * 64)  # 64 chars, 128 bytes of parameter
    raw = out.encode("utf-8")
    assert len(raw) <= 64
    assert out.startswith("ns:act:ب")
    assert raw.decode("utf-8") == out  # no broken trailing character
    assert out == "ns:act:" + "ب" * ((64 - len("ns:act:")) // 2)


def test_ascii_exactly_at_the_limit_is_not_touched_and_one_over_is_cut_to_64():
    at = "ns:act:" + "a" * (64 - len("ns:act:"))
    assert CallbackBuilder.create("ns", "act", "a" * (64 - len("ns:act:"))) == at
    assert len(at.encode()) == 64
    over = CallbackBuilder.create("ns", "act", "a" * (65 - len("ns:act:")))
    assert over == at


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
        CallbackBuilder.create("ns", "act", SECRET + "x" * 80)
    finally:
        lg.removeHandler(h)
        lg.setLevel(old[0])
        lg.disabled = old[1]
    assert records
    text = "\n".join(r.getMessage() for r in records)
    assert SECRET not in text and "bytes" in text
