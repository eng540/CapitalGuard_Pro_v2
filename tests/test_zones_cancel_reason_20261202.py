"""A zone that was never touched says why: price still above (not cancelled), below the stop at the start, stop first,
or a target first. Live case: BTC at 59.9k against a 70,000-70,300 range with a 69,500 stop."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from capitalguard.application.services.entry_zones import simulate_zones
from capitalguard.interfaces.telegram.zones_card import zones_lines

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
TG = [{"price": "71000", "close_percent": 100}]


def C(i, o, h, l, c):
    return SimpleNamespace(open_time=T0 + timedelta(minutes=i), open=o, high=h, low=l, close=c)


def run(candles):
    return simulate_zones("LONG", "70000", "70300", "69500", TG, candles, T0)


def reasons(r):
    return [z["cancel_reason"] for z in r["zones"]]


def text(r):
    return "\n".join(zones_lines(r))


def test_price_below_the_stop_at_start_is_a_gap_not_a_plain_cancel():
    r = run([C(0, 59960, 59961, 59910, 59937), C(1, 59937, 59960, 59937, 59960)])
    assert r["gap_through_stop_no_entry"] is True and reasons(r) == ["GAP_STOP"] * 3
    t = text(r)
    assert "السعر عند الوقف أو دونه قبل الدخول" in t and "سعر بداية المحاكاة" in t and "<code>59960</code>" in t
    assert "انتهت الصفقة قبل ملامستها" not in t


def test_pending_order_with_price_above_the_range_is_untouched_not_cancelled_and_has_no_gap_line():
    r = run([C(0, 70600, 70700, 70500, 70650)])
    assert [z["state"] for z in r["zones"]] == ["UNTOUCHED"] * 3 and r["gap_through_stop_no_entry"] is False
    t = text(r)
    assert "لم تُلمس" in t and "أُلغيت" not in t and "سعر بداية المحاكاة" not in t and "الوقف يغلب" not in t


def test_a_normal_candle_that_reaches_the_stop_fills_the_zones_first():
    r = run([C(0, 70600, 70700, 70500, 70650), C(1, 70650, 70660, 69400, 69500)])
    assert r["zones_filled"] == 3 and r["state"] == "CLOSED_STOP" and reasons(r) == [None] * 3


def test_target_before_entry_is_missed():
    r = run([C(0, 70400, 71100, 70350, 71000)])
    assert r["state"] == "MISSED" and reasons(r) == ["MISSED"] * 3
    assert "بلغ السعر هدفاً قبل الدخول" in text(r)


def test_coverage_note_names_the_status():
    r = run([C(0, 70600, 70700, 70500, 70650)])
    r["coverage"] = "PARTIAL_WINDOW"
    assert "جزء من النافذة" in text(r)
    r["coverage"] = "FULL"
    assert "تغطية" not in text(r)


def test_gap_in_a_later_candle_names_that_candle_not_the_start_price():
    r = run([C(0, 70600, 70700, 70500, 70650), C(1, 69000, 69100, 68900, 69050)])
    assert r["gap_candle_index"] == 1 and r["gap_open_price"] == "69000" and r["gap_through_stop_no_entry"] is True
    t = text(r)
    assert "فجوة: فتحت الشمعة عند <code>69000</code> (12:01 UTC)" in t
    assert "سعر بداية المحاكاة" not in t and "70600" not in t.split("ℹ️")[-1]


def test_gap_at_the_first_candle_keeps_the_start_price_wording():
    r = run([C(0, 59960, 59961, 59910, 59937)])
    assert r["gap_candle_index"] == 0 and "سعر بداية المحاكاة <code>59960</code>" in text(r)
