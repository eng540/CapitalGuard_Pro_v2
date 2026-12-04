from decimal import Decimal as D
from capitalguard.application.services.position_returns import position_result as pr, LEGACY, WEIGHTED, INCOMPLETE


def test_half_at_110_half_at_90_is_zero_weighted_but_last_exit_is_minus_ten():
    r = pr(100, "LONG", [{"price": 110, "pct": 50}, {"price": 90, "pct": 50}])
    assert r["basis"] == WEIGHTED and r["weighted_price_return_pct"] == D(0) and r["last_exit_price_return_pct"] == D(-10)


def test_short_and_margin_are_separate_from_price():
    r = pr(100, "SHORT", [{"price": 90, "pct": 100}], leverage=10)
    assert r["weighted_price_return_pct"] == D(10) and r["weighted_margin_return_pct"] == D(100)


def test_no_exits_is_legacy_and_bad_exits_are_incomplete_never_guessed():
    assert pr(100, "LONG", None)["basis"] == LEGACY
    assert pr(100, "LONG", [{"price": 110, "pct": 70}, {"price": 90, "pct": 50}])["basis"] == INCOMPLETE
    assert pr(100, "LONG", [{"price": 0, "pct": 50}])["basis"] == INCOMPLETE


def test_partial_close_leaves_open_share_unvalued():
    r = pr(100, "LONG", [{"price": 110, "pct": 40}])
    assert r["open_pct"] == D(60) and r["weighted_price_return_pct"] == D(4)


def test_audit_acceptance_test_01_is_15_and_test_02_is_minus_half():
    # CapitalGuard-review-appendix-20261203.md: test_01 LONG TP1=110 then TP2=120 at 50/50 -> 15% (old last-exit: 20)
    r1 = pr(100, "LONG", [{"price": 110, "pct": 50}, {"price": 120, "pct": 50}])
    assert r1["weighted_price_return_pct"] == D(15) and r1["last_exit_price_return_pct"] == D(20)
    # test_02 SHORT TP1=90 at 50%, then SL filled at 111 -> 0.5*10 + 0.5*(-11) = -0.5 (old last-exit: -11)
    r2 = pr(100, "SHORT", [{"price": 90, "pct": 50}, {"price": 111, "pct": 50}])
    assert r2["weighted_price_return_pct"] == D("-0.5") and r2["last_exit_price_return_pct"] == D(-11)


def test_single_exit_without_partials_equals_current_behaviour():
    r = pr(100, "LONG", [{"price": 105, "pct": 100}])
    assert r["weighted_price_return_pct"] == r["last_exit_price_return_pct"] == D(5)
