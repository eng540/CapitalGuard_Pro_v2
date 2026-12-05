"""PR-1: a result that cannot be computed is shown as "not available", never as a silent 0.

Strict callers (cards, status icons) get None for invalid input. Non-strict callers keep the old 0 (unchanged here).
Valid input gives exactly the same numbers as before.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.domain.financial_metrics import price_return_pct
from capitalguard.interfaces.telegram import ui_texts


BAD = [
    (0, 100, "LONG"),            # entry 0
    (-5, 100, "LONG"),           # negative entry
    (100, "abc", "LONG"),        # unparsable exit
    (100, Decimal("NaN"), "LONG"),
    (100, 110, "SIDEWAYS"),      # unknown side
    (None, 110, "LONG"),
]


@pytest.mark.parametrize("entry,exit_price,side", BAD)
def test_strict_returns_none_and_default_keeps_old_zero(entry, exit_price, side):
    assert price_return_pct(entry, exit_price, side, strict=True) is None
    assert price_return_pct(entry, exit_price, side) == Decimal("0")  # non-strict callers unchanged


@pytest.mark.parametrize("entry,exit_price,side,expected", [
    (100, 110, "LONG", Decimal("10")),
    (100, 90, "LONG", Decimal("-10")),
    (100, 90, "SHORT", Decimal("10")),
    (Decimal("0.561"), Decimal("0.6416"), "SHORT", None),
])
def test_valid_input_is_unchanged_in_both_modes(entry, exit_price, side, expected):
    a = price_return_pct(entry, exit_price, side)
    b = price_return_pct(entry, exit_price, side, strict=True)
    assert a == b
    if expected is not None:
        assert a == expected


def _rec(status, exit_price, events=(), stored=None, entry="100", side="LONG"):
    st = SimpleNamespace(value=status)
    return SimpleNamespace(
        entry=Decimal(entry), side=SimpleNamespace(value=side), status=st,
        exit_price=exit_price, events=list(events), final_pnl_percentage=stored)


def test_closed_with_unusable_exit_is_unavailable_not_zero():
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("0")))
    assert out["total_pnl"] is None
    assert ui_texts._format_pnl_display(out["total_pnl"]) == "⚪ غير متاح"


def test_closed_with_valid_exit_is_unchanged():
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("110")))
    assert out["total_pnl"] == 10.0


def test_partial_close_with_unusable_price_makes_total_unavailable():
    ev = SimpleNamespace(event_type="PARTIAL_CLOSE", event_data={"price": "abc", "amount": 50})
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("110"), events=[ev]))
    assert out["total_pnl"] is None


def test_partial_close_valid_is_unchanged():
    ev = SimpleNamespace(event_type="PARTIAL_CLOSE", event_data={"price": "120", "amount": 50})
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("110"), events=[ev]))
    assert out["total_pnl"] == 15.0  # 50% at +20, 50% at +10


def test_stored_final_pnl_without_partials_is_still_used():
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("0"), stored=Decimal("7.5")))
    assert out["total_pnl"] == 7.5


def test_exception_in_calc_is_unavailable_not_zero():
    out = ui_texts.calculate_real_pnl(object())
    assert out["total_pnl"] is None


def test_format_zero_is_still_a_real_zero():
    assert ui_texts._format_pnl_display(0.0) == "⚪ 0.00%"
    assert ui_texts._format_pnl_display(None) != ui_texts._format_pnl_display(0.0)


def test_strict_rejects_zero_exit_but_default_is_unchanged():
    assert price_return_pct(100, 0, "LONG", strict=True) is None
    assert price_return_pct(100, 0, "LONG") == Decimal("-100")  # non-strict callers unchanged


@pytest.mark.parametrize("price", [0, "0", None])
def test_partial_close_with_zero_or_missing_price_is_unavailable(price):
    ev = SimpleNamespace(event_type="PARTIAL_CLOSE", event_data={"price": price, "amount": 50})
    out = ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("110"), events=[ev]))
    assert out["total_pnl"] is None


def test_partial_event_without_amount_is_ignored_as_before():
    ev = SimpleNamespace(event_type="PARTIAL_CLOSE", event_data={"price": 0, "amount": 0})
    assert ui_texts.calculate_real_pnl(_rec("CLOSED", Decimal("110"), events=[ev]))["total_pnl"] == 10.0


def _live(live_price):
    return SimpleNamespace(entry=Decimal("100"), side=SimpleNamespace(value="LONG"), status=SimpleNamespace(value="ACTIVE"),
                           live_price=live_price, events=[])


def test_live_card_without_live_price_shows_unavailable_not_zero():
    txt = ui_texts._build_status_dashboard(_live(None))
    assert "غير متاح" in txt and "0.00%" not in txt


def test_live_card_with_live_price_is_unchanged():
    txt = ui_texts._build_status_dashboard(_live(110.0))
    assert "10.00%" in txt and "غير متاح" not in txt
