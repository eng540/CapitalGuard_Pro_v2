"""Measurement module and Arabic card: numbers computed from events/candles only, nothing invented."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from capitalguard.application.services.replay_measurement import Levels, measure
from capitalguard.interfaces.telegram.measurement_card import measurement_card, unavailable_card

T = datetime(2026, 9, 15, 11, 0, tzinfo=timezone.utc)


def ev(kind, minutes, price):
    return {"type": kind, "timestamp": T + timedelta(minutes=minutes), "price": price}


def cs(rows):
    return [SimpleNamespace(open_time=T + timedelta(minutes=i), high=D(h), low=D(l), close=D(100)) for i, (h, l) in enumerate(rows)]


LONG = Levels("LONG", D(100), D(90), (D(110), D(120)), (D("0.5"), D("0.5")))
SHORT = Levels("SHORT", D(100), D(110), (D(90), D(80)), (D("0.5"), D("0.5")))


def test_long_both_targets_pnl_and_r_are_weighted_by_the_stated_split():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 10, "110"), ev("TP2", 20, "120")])
    assert m["status"] == "CLOSED_TARGETS" and m["pnl_pct"] == "15.00" and m["r_multiple"] == "1.50"
    assert m["duration_min"] == 20 and [t["hit"] for t in m["targets"]] == [True, True]


def test_short_signs_are_mirrored_and_stop_closes_the_remainder_at_the_stop():
    m = measure(SHORT, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "90"), ev("SL", 30, "110")])
    # half closed at +10%, half stopped at -10%
    assert m["status"] == "CLOSED_STOP" and m["pnl_pct"] == "0.00" and m["r_multiple"] == "0.00"
    assert m["timeline"][-1]["minutes_from_entry"] == 30


def test_plain_stop_is_minus_one_r():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 7, "90")])
    assert m["pnl_pct"] == "-10.00" and m["r_multiple"] == "-1.00" and m["risk_pct"] == "10.00"


def test_without_a_stated_close_split_no_blended_pnl_is_invented():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert m["pnl_pct"] is None and m["r_multiple"] is None and m["targets"][0]["hit"]


def test_open_trade_reports_realized_part_only():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert m["status"] == "OPEN" and m["pnl_note"] == "REALIZED_PART_ONLY" and m["pnl_pct"] == "5.00" and m["close_time"] is None


def test_no_entry_event_means_not_entered_and_no_numbers():
    m = measure(LONG, [])
    assert m["status"] == "NOT_ENTERED" and "pnl_pct" not in m


def test_mfe_mae_from_candles_between_entry_and_close():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 3, "90")], cs([(101, 99), (108, 98), (104, 92), (103, 89), (150, 50)]))
    assert (m["mfe_pct"], m["mae_pct"], m["mfe_r"], m["mae_r"]) == ("8.00", "11.00", "0.80", "1.10")
    assert m["candles_used"] == 4                            # the candle after the close is not used


def test_without_candles_mfe_mae_are_unavailable_not_zero():
    m = measure(LONG, [ev("ACTIVATED", 0, "100")], None)
    assert m["mfe_pct"] is None and m["candles_used"] == 0


def test_ambiguity_flag_is_carried():
    assert measure(LONG, [ev("ACTIVATED", 0, "100"), ev("AMBIGUOUS", 1, None), ev("SL", 1, "90")])["ambiguous"] is True


def test_events_may_be_orm_like_objects_and_malformed_prices_do_not_crash():
    # Owner 154488243: a supplied but unparseable price is malformed (INVALID_VALUE, no fallback to the
    # plan), never a crash; only an absent price takes the tagged planned fallback.
    e = [SimpleNamespace(event_type="ACTIVATED", event_timestamp=T, price="bad"), SimpleNamespace(event_type="SL", event_timestamp=T + timedelta(minutes=2), price=D(90))]
    m = measure(LONG, e)
    assert m["entry_price"] is None and m["pnl_note"] == "INVALID_PRICE"
    assert m["result_contract"]["availability"] == "INVALID_VALUE" and m["planned_price_fallback"] == []


def test_card_has_measurements_and_no_success_or_failure_headline():
    m = measure(SHORT, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "90"), ev("SL", 30, "110")], cs([(101, 95)] * 31))
    text = measurement_card(m, header="H", series_label="العقود الآجلة")
    for must in ("TP1", "أقصى صعود لصالح الصفقة", "أقصى تراجع ضد الصفقة", "R", "بتوقيت عدن", "الأحداث"):  # F: defined terms, one zone
        assert must in text
    for banned in ("نجحت", "فشلت", "تعذر", "نجاح"):
        assert banned not in text
    assert len(text) < 1500                                 # fits one Telegram message


def test_card_without_candles_says_mfe_unavailable_and_without_split_says_so():
    m = measure(Levels("LONG", D(100), D(90), (D(110), D(120))), [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    text = measurement_card(m, header="H")
    assert "لا شموع محفوظة" not in text and "توزيع الإغلاق غير مذكور" in text  # F: no permanent unavailable box


def test_unavailable_card_states_the_reason_and_is_not_a_failure_headline():
    text = unavailable_card("H", "NO_COMPLETED_CANDLE")
    assert "البيانات غير متاحة" in text and "شمعة مكتملة" in text and "فشل" not in text and "تعذر" not in text
    assert "السبب غير محدد" in unavailable_card("H", "SOMETHING_ELSE")


def test_card_escapes_html_in_header_values():
    m = measure(LONG, [ev("ACTIVATED", 0, "100")])
    assert "<script>" not in measurement_card(m, header="H", series_label="<script>")


def test_item_carries_measurement_and_card_uses_it_without_a_failure_headline():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 7, "90")])
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    text = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE",
                                    replay_result={"replay_status": "COMPLETED", "measurement": m}).text
    assert "مغلقة كلياً عند وقف الخسارة" in text.splitlines()[0] and "-1.00R" in text and "تعذر" not in text and "لم يكتمل" not in text


def test_partial_replay_without_candles_shows_the_data_unavailable_reason_not_a_pending_message():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    text = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE",
                                    replay_result={"replay_status": "REPLAY_PARTIAL", "measurement_unavailable": "NO_COMPLETED_CANDLE"}).text
    assert "البيانات غير متاحة" in text and "شمعة مكتملة" in text and "لم يكتمل بعد" not in text


def test_attach_measurement_sets_reason_codes_for_the_three_no_data_cases_and_never_raises():
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110, "close_percent": 100}])
    for status, reply, want in [("FAILED", {}, "PROVIDER_ERROR"), ("REPLAY_PARTIAL", {"failure_reason": "Historical candle provider returned no evidence"}, "NO_COMPLETED_CANDLE"),
                                ("REPLAY_PARTIAL", {"failure_reason": "x"}, "PARTIAL_COVERAGE")]:
        item = {}
        F._attach_measurement(item, sig, [], reply, status, T)
        assert item == {"measurement_unavailable": want}
    item = {}
    F._attach_measurement(item, SimpleNamespace(side="LONG", entry="bad", stop_loss=90, targets=[{"price": 110}]), [ev("ACTIVATED", 0, "100")], {}, "COMPLETED", T)
    assert "measurement" not in item


def test_attach_measurement_partial_split_declared_unknown_scenario_separate():
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    events = [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("SL", 9, "90")]
    full = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110, "close_percent": 50}, {"price": 120, "close_percent": 50}])
    item = {}
    F._attach_measurement(item, full, events, {}, "COMPLETED", T)
    assert item["measurement"]["pnl_pct"] == "0.00"
    item = {}
    F._attach_measurement(item, SimpleNamespace(side="LONG", entry=100, stop_loss=90,
                          targets=[{"price": 110}, {"price": 120}]), events, {}, "COMPLETED", T)
    assert item["measurement"]["pnl_pct"] is None  # unknown shares: scenario only
    assert item["measurement"]["equal_split_scenario"]["official"] is False
    item = {}
    F._attach_measurement(item, SimpleNamespace(side="LONG", entry=100, stop_loss=90,
                          targets=[{"price": 110, "close_percent": 30}, {"price": 120, "close_percent": 30}]),
                          events, {}, "COMPLETED", T)
    # Partial declared 30/30: TP1 realized, stop closes the declared remainder.
    assert item["measurement"]["pnl_pct"] == "-4.00"
    assert item["measurement"]["shares_axis"]["status"] == "PARTIAL_DECLARED"


def test_planned_rr_first_target_time_and_ambiguity_count():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("AMBIGUOUS", 4, None), ev("TP1", 6, "110"), ev("SL", 9, "90")])
    assert m["planned_rr"] == "2.00" and m["time_to_first_target_min"] == 6 and m["ambiguity_count"] == 1


@pytest.mark.parametrize("claim,measurement,expected", [
    (None, {"status": "CLOSED_STOP"}, ("UNVERIFIABLE", "NO_STATED_RESULT")),
    ({"final": "STOP"}, None, ("UNVERIFIABLE", "NO_MEASUREMENT")),
    ({"final": "STOP"}, {"status": "CLOSED_STOP", "ambiguous": True}, ("UNVERIFIABLE", "AMBIGUOUS_ORDER")),
    ({"final": "STOP"}, {"status": "NOT_ENTERED"}, ("DIFFER", "ENTRY_NOT_REACHED")),
    ({"final": "STOP"}, {"status": "CLOSED_TARGETS", "targets": []}, ("DIFFER", "CLAIM_STOP_MEASURED_TARGETS")),
    ({"final": "STOP", "targets_hit": 2}, {"status": "CLOSED_STOP", "targets": [{"hit": True}]}, ("DIFFER", "TARGET_COUNT")),
    ({"final": "STOP", "targets_hit": 1}, {"status": "CLOSED_STOP", "targets": [{"hit": True}]}, ("AGREE", "SAME_OUTCOME")),
    ({"final": "WEIRD"}, {"status": "CLOSED_STOP"}, ("UNVERIFIABLE", "NO_STATED_RESULT")),
])
def test_claim_verdict(claim, measurement, expected):
    from capitalguard.application.services.replay_measurement import claim_verdict
    assert claim_verdict(claim, measurement) == expected


def test_card_shows_rr_verdict_and_data_line_and_stays_short():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 6, "110"), ev("SL", 9, "90")], cs([(101, 99)] * 10))
    text = measurement_card(m, header="H", verdict=("DIFFER", "CLAIM_TARGETS_MEASURED_STOP"), data_line="البيانات: الفاصل 5m")
    assert "العائد مقابل المخاطرة المخطط" in text and "R:R" not in text and "الادعاء مقابل القياس" in text and "يختلف" in text and "أول هدف" in text
    assert len(text) < 1800
    assert "لا يمكن التحقق" in measurement_card(m, verdict=("UNVERIFIABLE", "NO_STATED_RESULT"))


# --- claim populated from the stored stated result, end to end ---
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card as _card

_CAND = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": ["110", "120"]}


def _text(closed, meas, **extra):
    return _card(_CAND, closed_result=closed, replay_result={"replay_status": "COMPLETED", "measurement": meas, **extra}).text


def test_end_to_end_claim_agree_differ_and_absent():
    stop_m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 9, "90")], cs([(101, 99)] * 10))
    win_m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 6, "110"), ev("TP2", 9, "120")], cs([(101, 99)] * 10))
    agree = _text({"stated_result_pct": "-10", "exit_price": "90"}, stop_m)
    assert "يختلف" not in agree and "النتيجة نفسها" in agree
    differ = _text({"stated_result_pct": "-10", "exit_price": "90"}, win_m)
    assert "يختلف" in differ and "المذكور في المصدر: وقف الخسارة" in differ and "المقاس عندنا: تحقق الأهداف" in differ
    assert "stop" not in differ.lower().replace("stop_loss", "")
    profit_vs_win = _text({"stated_result_pct": "12", "exit_price": None}, win_m)
    assert "الاتجاه نفسه" in profit_vs_win
    none = _text(None, stop_m)
    assert "الادعاء مقابل القياس" not in none and "المصدر لم يذكر" not in none
    assert "غير قابلة للمقارنة" not in none


def test_partial_coverage_warning_and_no_auto_recheck_promise():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 9, "90")], cs([(101, 99)] * 10))
    assert "تغطية بيانات السوق جزئية" in _text(None, m, coverage_ratio=0.8)
    assert "تغطية بيانات السوق جزئية" not in _text(None, m, coverage_ratio=1.0)
    t = _card(_CAND, replay_result={"replay_status": "REPLAY_PARTIAL", "measurement_unavailable": "NO_COMPLETED_CANDLE"}).text
    assert "ستُعاد" not in t


# --- reviewer round 2: R1 coverage, R2 old warnings, R3 verdict codes ---
def test_r1_partial_coverage_forces_unverifiable_never_a_confident_differ():
    from capitalguard.application.services.replay_measurement import claim_verdict
    for meas in ({"status": "NOT_ENTERED"}, {"status": "OPEN"}, {"status": "CLOSED_TARGETS", "targets": []}):
        assert claim_verdict({"final": "STOP"}, meas, ("PARTIAL_COVERAGE",)) == ("UNVERIFIABLE", "PARTIAL_COVERAGE")
    stop_m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")], cs([(101, 99)] * 10))
    t = _text({"stated_result_pct": "-10", "exit_price": "90"}, stop_m, coverage_ratio=0.8)
    assert "تغطية جزئية" in t and "يختلف" not in t and "لا يمكن التحقق" in t


def test_r2_old_warnings_still_show_and_make_verdict_unverifiable():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 5, "90")], cs([(101, 99)] * 10))
    closed = {"stated_result_pct": "12", "exit_price": None}
    t = _card(_CAND, closed_result=closed, replay_result={"replay_status": "COMPLETED_UNVERIFIABLE", "measurement": m}).text
    assert "ترتيب الصفقات اللحظية" in t and "يختلف" not in t and "لا يمكن التحقق" in t
    t = _text(closed, m, activation_risk=True)
    assert "أخفت لمس سعر الدخول" in t and "يختلف" not in t
    t = _text(closed, m, entry_ambiguity=True)
    assert "أخفت لمس سعر الدخول" in t
    t = _text(closed, m, termination_reason="DATA_TRUNCATED_WHILE_ACTIVE")
    assert "غير نهائية" in t
    ne = measure(LONG, [], cs([(101, 99)] * 10))
    ne["status"] = "NOT_ENTERED"
    t = _text(None, ne, termination_reason="DATA_TRUNCATED_NOT_ACTIVATED", coverage_ratio=0.5)
    assert "لم يُلمس سعر الدخول ضمن البيانات المتاحة" in t and "تغطية بيانات السوق جزئية" in t


def test_r2_flags_are_carried_from_the_run_into_the_item():
    run = SimpleNamespace(result_json={"entry_ambiguity": True})
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110}])
    item = {}
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    F._attach_measurement(item, sig, [], {"run": run}, "COMPLETED", T)
    assert item.get("entry_ambiguity") is True


def test_r3_zero_and_loss_wording():
    from capitalguard.application.services.replay_measurement import claim_from_stated, claim_verdict
    zero = {"status": "CLOSED_TARGETS", "pnl_pct": "0.00", "targets": []}
    assert claim_verdict({"final": "PROFIT"}, zero) == ("DIFFER", "CLAIM_PROFIT_MEASURED_ZERO")
    assert claim_verdict({"final": "PROFIT"}, {"status": "OPEN", "pnl_pct": "2.00"}) == ("AGREE", "SAME_DIRECTION_PART")
    c = claim_from_stated({"stated_result_pct": "-3", "exit_price": "95"}, 90)
    assert c["final"] == "LOSS"
    assert claim_from_stated({"stated_result_pct": "-10", "exit_price": "90"}, 90)["final"] == "STOP"
    # Phase-10 acceptance: a stated magnitude (-3%) with no measured
    # magnitude never agrees on direction alone.
    assert claim_verdict(c, {"status": "CLOSED_STOP"}) == ("UNVERIFIABLE", "NO_MEASUREMENT")
    assert claim_verdict(c, {"status": "CLOSED_TARGETS"}) == ("DIFFER", "CLAIM_LOSS_MEASURED_TARGETS")
    stop_m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 5, "90")], cs([(101, 99)] * 10))
    t = _text({"stated_result_pct": "-3", "exit_price": "95"}, stop_m)
    assert "وقف الخسارة" not in t.split("الادعاء مقابل القياس")[1] and "الاتجاه نفسه: خسارة" in t and "-3.00%" in t
    win = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110"), ev("TP2", 6, "120")], cs([(101, 99)] * 10))
    t = _text({"stated_result_pct": "-3", "exit_price": "95"}, win)
    assert "المقاس عندنا: تحقق الأهداف" in t and "المذكور في المصدر: خسارة" in t


def test_plain_stop_and_single_target_pnl_without_split():
    m = measure(LONG, [ev("ACTIVATED", 0, "100"), ev("SL", 5, "90")])
    assert m["pnl_pct"] == "-10.00" and m["r_multiple"] == "-1.00"
    one = Levels("LONG", D(100), D(90), (D(110),), None)
    m = measure(one, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")])
    assert m["pnl_pct"] == "10.00" and m["r_multiple"] == "1.00"


def test_target_indexes_follow_the_engine_filter_priceless_and_duplicates():
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": None}, {"price": 110}, {"price": 110}, {"price": 120}])
    item = {}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("TP1", 5, "110")], {}, "COMPLETED", T)
    m = item["measurement"]
    assert [t["level"] for t in m["targets"]] == ["110.00", "120.00"] and [t["hit"] for t in m["targets"]] == [True, False]
    assert m["targets_renumbered"] is True and "تُرقَّم" in measurement_card(m)


def test_end_to_end_replay_item_to_card_activation_risk():
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as F
    sig = SimpleNamespace(side="LONG", entry=100, stop_loss=90, targets=[{"price": 110}, {"price": 120}])
    run = SimpleNamespace(result_json={"activation_risk": True})
    item = {"replay_status": "COMPLETED", "coverage_status": "FULL", "coverage_ratio": 1.0}
    F._attach_measurement(item, sig, [ev("ACTIVATED", 0, "100"), ev("SL", 5, "90")], {"run": run}, "COMPLETED", T)
    text = _card(_CAND, closed_result={"stated_result_pct": "12", "exit_price": None}, replay_result=item).text
    assert "أخفت لمس سعر الدخول" in text and "لا يمكن التحقق" in text and "يختلف" not in text
