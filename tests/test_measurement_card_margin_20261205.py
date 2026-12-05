"""Audit P1-4: the measurement card shows a labelled margin return only when the post stated a valid leverage."""
from capitalguard.interfaces.telegram.measurement_card import measurement_card

M = {"status": "CLOSED_STOP", "pnl_pct": "-1.28", "r_multiple": "-1", "timeline": [], "targets": []}


def test_margin_line_with_stated_leverage_is_labelled():
    t = measurement_card(M, leverage="20")
    assert "-25.60%" in t and "20x" in t and "قبل الرسوم" in t and "بلا رافعة" in t


def test_no_margin_line_without_or_with_invalid_leverage():
    for lev in (None, "", "0", "abc", 1000):
        assert "على الهامش" not in measurement_card(M, leverage=lev)
    assert "على الهامش" not in measurement_card({**M, "pnl_pct": None}, leverage=20)
