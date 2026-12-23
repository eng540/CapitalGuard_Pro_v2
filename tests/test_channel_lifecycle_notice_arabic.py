"""Channel event replies are one line (face 2k): meaning, asset tag, number.

Basis/remaining/detail live on the updated card and in the record, not in
the reply phrase; an unproven value is never promoted to a result or zero.
"""
from capitalguard.interfaces.formatting.channel_lifecycle import (
    append_display_number, event_line, face_percent, face_price, face_share)


def test_event_line_carries_asset_side_and_number_once():
    line = append_display_number(
        event_line("✅", "BTCUSDT", "LONG", "تحقّق الهدف 1 عند 110,000"), 1234)
    assert line == "✅ #BTCUSDT LONG — تحقّق الهدف 1 عند 110,000 · #1234"
    assert append_display_number(line, 1234) == line
    assert "\n" not in line


def test_unusable_asset_or_side_is_omitted_not_printed_raw():
    line = event_line("🏁", "REC-101", "sideways", "أُغلقت التوصية")
    assert line == "🏁 — أُغلقت التوصية"
    assert "REC-101" not in line


def test_face_formatting_never_invents_zero():
    assert face_price("nan") is None
    assert face_price(0) is None
    assert face_price("108.25") == "108.25"
    assert face_percent("8.25") == "+8.25%"
    assert face_share("bad") is None
    assert face_share(25) == "25%"
