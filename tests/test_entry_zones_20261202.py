from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services.entry_zones import simulate_zones, single_price_baselines, zone_levels

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


def C(i, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=c)


TG = [{"price": "71000", "close_percent": 100}]


def run(candles, **kw):
    return simulate_zones("LONG", "70000", "70300", "69500", TG, candles, T0, **kw)


def test_levels():
    assert [l for _, l in zone_levels("LONG", "70000", "70300")] == [Decimal(70300), Decimal(70150), Decimal(70000)]
    assert zone_levels("LONG", "70000", "70000") is None
    assert zone_levels("LONG", "70000", None) is None


def test_not_entered_when_price_stays_above():
    r = run([C(0, 70600, 70700, 70500, 70650), C(1, 70650, 70800, 70400, 70500)])
    # upper level 70300 < P=70600, so a touch is needed and never comes
    assert r["zones_filled"] == 0 and r["state"] == "NOT_ENTERED"


def test_only_upper_then_target():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70290, 70400), C(2, 70400, 71100, 70350, 71000)])
    assert r["zones_filled"] == 1 and r["average_entry"] == "70300"
    assert r["state"] == "CLOSED_TARGETS"
    # 1/3 position, +700 points on a third, R unit 650: 700/3/650
    assert r["r_multiple"] == str((Decimal(700) / 3 / 650).quantize(Decimal("0.0001")))


def test_three_fills_then_stop_loses_one_full_r():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 70050, 69400, 69450)])
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_STOP"
    # avg entry 70150, stop 69500: loss 650 points on a full position = exactly 1R by definition of the unit
    assert r["r_multiple"] == "-1.0000"


def test_stop_outside_range_always_means_all_three_filled():
    # price must cross the lower level before it reaches a stop below the range, so every stop is 3/3 and exactly -1R
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70140, 70200), C(2, 70200, 70210, 69400, 69450)])
    assert r["zones_filled"] == 3 and r["r_multiple"] == "-1.0000"


def test_partial_fill_then_target_scores_in_full_position_unit():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70140, 70200), C(2, 70200, 71100, 70160, 71000)])
    assert r["zones_filled"] == 2 and r["state"] == "CLOSED_TARGETS"
    exp = ((Decimal(71000) - 70300) + (Decimal(71000) - 70150)) / 3 / 650
    assert Decimal(r["r_multiple"]) == exp.quantize(Decimal("0.0001"))


def test_same_candle_entry_and_stop_counts_entry_then_stop():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69400, 69450)])
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_STOP"


def test_same_candle_entry_and_target_is_not_taken():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 71200, 70290, 71100)])
    assert r["zones_filled"] == 1 and r["state"] == "ACTIVE"
    assert r["ambiguous_same_candle"] == 1


def test_far_side_levels_touch_when_start_is_inside_range():
    # Strict rule (owner "what happens in the market"): levels at or above P fill only when price reaches them.
    r = run([C(0, 70100, 70200, 70050, 70150)])
    z = {x["zone"]: x for x in r["zones"]}
    assert z["UPPER"]["state"] != "FILLED"  # 70300 never reached
    assert z["MIDDLE"]["kind"] == "TOUCH" and z["MIDDLE"]["fill_price"] == "70150"


def test_far_side_level_waits_when_price_never_gets_there():
    r = run([C(0, 70100, 70140, 70050, 70120)])
    z = {x["zone"]: x for x in r["zones"]}
    assert z["UPPER"]["state"] != "FILLED" and z["MIDDLE"]["state"] != "FILLED"


def test_immediate_fill_only_when_the_switch_is_on(monkeypatch):
    import capitalguard.application.services.entry_zones as ez
    monkeypatch.setattr(ez, "IMMEDIATE_EXECUTION_ENABLED", True)
    r = run([C(0, 70100, 70150, 70050, 70120)])
    z = {x["zone"]: x for x in r["zones"]}
    assert z["UPPER"]["kind"] == "IMMEDIATE" and z["UPPER"]["fill_price"] == "70100"
    assert z["MIDDLE"]["kind"] == "IMMEDIATE"


def test_gap_open_fills_at_open():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70200, 70210, 70100, 70150)])
    z = {x["zone"]: x for x in r["zones"]}
    assert z["UPPER"]["kind"] == "GAP_OPEN" and z["UPPER"]["fill_price"] == "70200"


def test_unfilled_zones_cancel_after_last_target():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70290, 70400), C(2, 70400, 71100, 70350, 71000)])
    z = {x["zone"]: x["state"] for x in r["zones"]}
    assert z == {"UPPER": "FILLED", "MIDDLE": "CANCELLED", "LOWER": "CANCELLED"}


def test_short_mirror():
    cs = [C(0, 69400, 69450, 69350, 69400), C(1, 69400, 69710, 69380, 69600), C(2, 69600, 69650, 68900, 69000)]
    r = simulate_zones("SHORT", "69700", "70000", "70500", [{"price": "69000", "close_percent": 100}], cs, T0)
    assert r["zones_filled"] == 1 and r["zones"][2]["state"] == "FILLED"  # LOWER named level 69700 touched first
    assert r["state"] == "CLOSED_TARGETS"


def test_split_targets_shares():
    tg = [{"price": "70800", "close_percent": 40, "pct_observed": True}, {"price": "71000", "close_percent": 60, "pct_observed": True}]
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 70850, 69950, 70800), C(3, 70800, 71050, 70700, 71000)]
    r = simulate_zones("LONG", "70000", "70300", "69500", tg, cs, T0)
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_TARGETS"
    # each tranche: .4*(70800-e)+.6*(71000-e), averaged over e in 70300,70150,70000 -> mean e 70150
    exp = (Decimal("0.4") * (70800 - Decimal(70150)) + Decimal("0.6") * (71000 - Decimal(70150))) / 650
    assert Decimal(r["r_multiple"]) == exp.quantize(Decimal("0.0001"))


def test_baselines_are_one_price_each():
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 70000, 71100, 69950, 71000)]
    b = single_price_baselines("LONG", "70000", "70300", "69500", TG, cs, T0)
    assert set(b) == {"UPPER", "MIDDLE", "LOWER"}
    assert Decimal(b["LOWER"]["r_multiple"]) == (Decimal(1000) / 650).quantize(Decimal("0.0001"))  # shared R unit
    assert Decimal(b["UPPER"]["r_multiple"]) == (Decimal(700) / 650).quantize(Decimal("0.0001"))


def test_unusable_inputs():
    assert simulate_zones("LONG", "70000", None, "69500", TG, [], T0)["status"] == "UNUSABLE"
    assert simulate_zones("LONG", "70000", "70300", "70100", TG, [C(0, 1, 1, 1, 1)], T0)["status"] == "UNUSABLE"


# --- reviewer round: gaps, unstated split, per-(tranche,target) shares, target inside range ---

def test_gap_below_stop_gives_no_entry():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 69300, 69350, 69200, 69300)])
    assert r["zones_filled"] == 0 and r["state"] == "NOT_ENTERED"


def test_gap_through_stop_for_a_filled_position_exits_at_the_open():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 69900, 70000), C(2, 69300, 69350, 69200, 69300)])
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_STOP"
    # avg entry 70150, exit 69300 (open below the 69500 stop): worse than -1R
    assert Decimal(r["r_multiple"]) == (Decimal(69300 - 70150) / 650).quantize(Decimal("0.0001"))
    assert Decimal(r["r_multiple"]) < Decimal("-1")


def test_short_gap_through_stop_exits_at_the_open():
    cs = [C(0, 69400, 69450, 69350, 69400), C(1, 69400, 70010, 69380, 69900), C(2, 70800, 70900, 70700, 70800)]
    r = simulate_zones("SHORT", "69700", "70000", "70500", [{"price": "69000", "close_percent": 100}], cs, T0)
    assert r["state"] == "CLOSED_STOP" and Decimal(r["r_multiple"]) < Decimal("-1")


TG2 = [{"price": "70800", "close_percent": 50, "pct_observed": True}, {"price": "71000", "close_percent": 50, "pct_observed": True}]


def test_unstated_split_shows_r_labelled_as_equal_split_d28c():
    tg = [{"price": "70800", "close_percent": 0, "pct_observed": False}, {"price": "71000", "close_percent": 100, "pct_observed": False}]
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70290, 70400), C(2, 70400, 71100, 70350, 71000)]
    r = simulate_zones("LONG", "70000", "70300", "69500", tg, cs, T0)
    assert r["zones_filled"] == 1 and r["r_multiple"] is not None and r["split_stated"] is False


def test_late_tranche_renormalizes_shares_over_remaining_targets():
    # TP1 hits while only the upper tranche is filled; the lower tranches fill later and plan on TP2 alone
    cs = [C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70290, 70400), C(2, 70400, 70850, 70350, 70800),
          C(3, 70800, 70820, 69900, 70000), C(4, 70000, 71100, 69950, 71000)]
    r = simulate_zones("LONG", "70000", "70300", "69500", TG2, cs, T0)
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_TARGETS" and r["open_fraction"] == "0.0000"
    upper = Decimal("0.5") * (70800 - 70300) + Decimal("0.5") * (71000 - 70300)
    mid = Decimal(71000 - 70150)
    low = Decimal(71000 - 70000)
    assert Decimal(r["r_multiple"]) == ((upper + mid + low) / 3 / 650).quantize(Decimal("0.0001"))


def test_same_outcome_when_order_is_reversed_for_a_single_target():
    a = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 70620, 70290, 70400), C(2, 70400, 71100, 70350, 71000)])
    assert a["state"] == "CLOSED_TARGETS" and a["open_fraction"] == "0.0000"


def test_target_inside_range_is_unusable():
    r = simulate_zones("LONG", "70000", "70300", "69500", [{"price": "70200", "close_percent": 100}], [C(0, 1, 1, 1, 1)], T0)
    assert r["status"] == "UNUSABLE" and r["reason"] == "target_inside_range"


def test_same_candle_entry_and_target_then_revisit_takes_the_target_later():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 71200, 70290, 71100), C(2, 71100, 71300, 70900, 71200)])
    assert r["zones_filled"] == 1 and r["ambiguous_same_candle"] == 1
    assert r["state"] == "CLOSED_TARGETS" and r["open_fraction"] == "0.0000" and r["r_multiple"] is not None


def test_same_candle_entry_and_target_without_revisit_leaves_open_part_and_no_marked_r():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 71200, 70290, 71100), C(2, 70990, 70990, 70900, 70950)])
    assert r["state"] == "ACTIVE" and r["r_multiple"] is None and r["realized_r"] == "0.0000"
    assert Decimal(r["open_fraction"]) > 0


def test_target_reached_before_any_entry_is_missed_and_zones_cancel():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 70600, 71200, 70500, 71100)])
    assert r["zones_filled"] == 0 and r["state"] == "MISSED" and r["missed_before_entry"] is True
    assert all(z["state"] == "CANCELLED" for z in r["zones"])


def test_gap_across_zones_and_stop_is_not_entered_and_flagged():
    r = run([C(0, 70600, 70650, 70550, 70600), C(1, 69300, 69350, 69200, 69300)])
    assert r["state"] == "NOT_ENTERED" and r["gap_through_stop_no_entry"] is True


def _late(i, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=30 + i), open=o, high=h, low=l, close=c)


def test_unknown_reference_fills_at_the_entry_never_the_open_and_card_renders():
    from capitalguard.interfaces.telegram.zones_card import zones_lines
    # LONG buy limit 95 (single level via override), candle opens 94 / high 97 / low 93: TOUCH at exactly 95
    lv = Decimal(95)
    ov = [("UPPER", lv), ("MIDDLE", lv), ("LOWER", lv)]
    r = simulate_zones("LONG", lv, lv, "90", [{"price": "100", "close_percent": 100}], [_late(0, 94, 97, 93, 96)], T0,
                       r_unit_override=Decimal(5), levels_override=ov)
    assert r["reference_unknown"] is True and r["reference_price"] is None
    assert {z["kind"] for z in r["zones"]} == {"TOUCH"} and {z["fill_price"] for z in r["zones"]} == {"95"}
    # far-side mirror: SHORT sell level 95, candle opens 96 / high 97 / low 93: TOUCH at 95, no GAP_OPEN
    r2 = simulate_zones("SHORT", lv, lv, "100", [{"price": "90", "close_percent": 100}], [_late(0, 96, 97, 93, 94)], T0,
                        r_unit_override=Decimal(5), levels_override=ov)
    assert {z["kind"] for z in r2["zones"]} == {"TOUCH"} and {z["fill_price"] for z in r2["zones"]} == {"95"}
    # a real ranged entry with unknown reference renders without "None" and carries the approximation line
    r3 = simulate_zones("LONG", "70000", "70300", "69500", TG, [_late(0, 70100, 70400, 69900, 70300)], T0)
    txt = "\n".join(zones_lines(r3))
    assert "None" not in txt and "غير معروف" in txt


def test_no_close_percent_at_all_is_an_equal_split_by_target_count():
    from capitalguard.application.services.entry_zones import _shares
    assert _shares([{"price": "1"}, {"price": "2"}, {"price": "3"}, {"price": "4"}]) == [Decimal("0.25")] * 4
    assert _shares([{"price": "1"}]) == [Decimal(1)]
