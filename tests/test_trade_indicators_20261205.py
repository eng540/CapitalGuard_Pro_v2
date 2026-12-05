from decimal import Decimal as D

from capitalguard.application.services.trade_indicators import coverage, mfe_mae

M = 60_000
ROWS = [[0, "100", "101", "99", "100"], [M, "100", "104", "98", "103"], [3 * M, "103", "105", "102", "104"]]


def test_coverage_counts_gap_and_partial():
    c = coverage(ROWS, 0, 4 * M)
    assert (c["expected"], c["present"], c["gaps"], c["status"]) == (4, 3, 1, "GAPS")
    assert coverage(ROWS[:2], 0, 4 * M)["status"] == "PARTIAL_WINDOW"
    assert coverage(ROWS[:2], 0, 2 * M)["status"] == "COMPLETE"
    assert coverage([], 0, M)["status"] == "NONE" and coverage(ROWS, M, M)["ratio"] is None


def test_mfe_mae_long_and_short():
    l = mfe_mae(100, "LONG", ROWS, 0, 4 * M)
    assert l["mfe_pct"] == D("5") and l["mae_pct"] == D("-2") and l["candles"] == 3
    s = mfe_mae(100, "SHORT", ROWS, 0, 4 * M)
    assert s["mfe_pct"] == D("2") and s["mae_pct"] == D("-5")
    assert mfe_mae(100, "LONG", ROWS, 10 * M, 11 * M)["mfe_pct"] is None
