from decimal import Decimal as D

from capitalguard.application.services.result_views import compare_source_vs_simulation, margin_view


def test_r000016_price_and_margin_labelled_separately():
    # long entry 100, exit 98.72 = -1.28% price; 20x = -25.6% on margin
    v = margin_view(100, "LONG", [{"price": "98.72", "pct": 100}], 20)
    assert v["price_return_pct"] == D("-1.28") and v["margin_return_pct_before_costs"] == D("-25.60")
    assert v["costs_applied"] is False and any("before costs" in a for a in v["assumptions"])


def test_costs_only_when_supplied_and_echoed():
    v = margin_view(100, "LONG", [{"price": "110", "pct": 100}], 10, fee_pct_per_side="0.05", funding_pct="0.02")
    # 10% - (0.05*2 + 0.02) = 9.88 ; x10 = 98.8
    assert v["price_return_pct_after_costs"] == D("9.88") and v["margin_return_pct_after_costs"] == D("98.80")
    assert v["costs_applied"] and any("supplied by the caller" in a for a in v["assumptions"])


def test_incomplete_exits_give_no_numbers():
    v = margin_view(100, "LONG", [{"price": None, "pct": 100}], 20, fee_pct_per_side="0.05")
    assert v["basis"] == "EXITS_INCOMPLETE" and v["price_return_pct"] is None and not v["costs_applied"]


def test_compare_lists_differences_without_forcing():
    src = {"exit_price": "105", "return_pct": "5", "closed_by": "MANUAL"}
    sim = {"exit_price": "103", "return_pct": "3", "closed_by": "AUTO"}
    c = compare_source_vs_simulation(src, sim)
    assert c["status"] == "DIFFERENT" and {d["field"] for d in c["differences"]} == {"return_pct", "exit_price", "closed_by"}
    assert c["source"] == src and c["simulation"] == sim
    assert compare_source_vs_simulation(src, None)["status"] == "ONE_SIDE_ONLY"
    assert compare_source_vs_simulation(src, dict(src))["status"] == "MATCH_WITHIN_TOLERANCE"
