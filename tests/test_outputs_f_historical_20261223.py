"""Outputs F: historical face now, over the existing measurement engine."""
from datetime import datetime, timedelta, timezone

from capitalguard.application.services.summary_contract import summarize_measurements
from capitalguard.interfaces.telegram.measurement_card import measurement_card
from capitalguard.interfaces.telegram.presentation_adapter import (
    build_batch_summary, build_single_result_card,
)

CAND = {"asset": "BTCUSDT", "side": "LONG", "market": "FUTURES", "entry": "100",
        "stop_loss": "95", "targets": [{"price": "105", "close_percent": 50},
                                       {"price": "110", "close_percent": 50}]}


def _measurement(status="OPEN", value="2.50", residual="50.00", realized="50.00", **extra):
    m = {"status": status, "pnl_pct": value, "r_multiple": "0.50",
         "realized_pct": realized, "residual_pct": residual,
         "targets": [{"n": 1, "level": "105", "hit": True, "planned_pct": "5.00", "planned_r": "1.00"},
                     {"n": 2, "level": "110", "hit": False, "planned_pct": "10.00", "planned_r": "2.00"}],
         "timeline": [{"event": "ENTRY", "time": "2025-01-01T00:00:00+00:00", "price": "100"}],
         "duration_min": 120, "time_to_entry_min": 30, "candles_used": 10,
         "mfe_pct": "6.00", "mfe_r": "1.20", "mae_pct": "2.00", "mae_r": "0.40",
         "result_contract": {"availability": "PARTIAL_REALIZED_ONLY" if status == "OPEN" else "MEASURED",
                             "value": value, "complete": status != "OPEN",
                             "residual_pct": residual, "realized_pct": realized,
                             "r_multiple": {"value": "0.50", "partial": status == "OPEN"}}}
    m.update(extra)
    return m


def _card(replay, cand=None, actions=None, ts="2025-01-01T00:00:00+00:00"):
    return build_single_result_card(
        cand or dict(CAND), temporal_route="HISTORICAL_CANDIDATE",
        source_timestamp=ts, source_title="قناة المصدر",
        replay_result=replay, allowed_actions=actions or ["WATCH", "DISMISS"],
        callback_data_factory=lambda a: a)


def test_partial_qualified_title_first_with_remainder_no_extraction_head():
    view = _card({"measurement": _measurement(), "replay_status": "COMPLETED"})
    first = view.text.splitlines()[0]
    assert "BTCUSDT" in first and "LONG" in first and "Futures" in first
    assert "جزئياً" in first and "+2.50%" in first and "المتبقي 50% مفتوح" in first
    assert "تم استخراج التوصية" not in view.text
    for internal in ("<b>القياس</b>", "<b>المال</b>", "<b>التوزيع</b>"):
        assert internal not in view.text
    # active tail with realized + remainder, Arabic buttons present
    assert view.text.rstrip().endswith("المتبقي <code>50.00%</code> مفتوح")
    labels = [b.text for row in view.reply_markup.inline_keyboard for b in row]
    assert any("مراقبة" in label for label in labels)


def test_closed_no_orphan_cancel_button():
    view = _card({"measurement": _measurement(status="CLOSED_TARGETS", value="7.50",
                                               residual="0.00", realized="100.00"),
                  "replay_status": "COMPLETED"})
    assert "مغلقة كلياً" in view.text.splitlines()[0] and "+7.50%" in view.text.splitlines()[0]
    assert "DISMISS" not in view.actions
    labels = [b.text for row in (view.reply_markup.inline_keyboard if view.reply_markup else []) for b in row]
    assert "إلغاء" not in labels


def test_age_source_one_named_zone_no_utc_mix():
    old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat()
    view = _card({"measurement": _measurement(), "replay_status": "COMPLETED"}, ts=old)
    assert "قبل سنة" in view.text and "بتوقيت عدن" in view.text and "قناة المصدر" in view.text
    assert "UTC" not in view.text


def test_assumed_market_not_in_main_identity_correction_declared():
    cand = {k: v for k, v in CAND.items() if k != "market"}
    view = _card({"measurement": _measurement(), "replay_status": "COMPLETED",
                  "assumed_market": "FUTURES", "market_fallback": True}, cand=cand)
    first = view.text.splitlines()[0]
    assert "Futures" not in first and "غير محدد" not in view.text
    assert "افتراضاً معلناً" in view.text and "بطاقة يدوية موثقة" in view.text


def test_targets_numbered_lines_not_block_and_defined_terms():
    view = _card({"measurement": _measurement(planned_rr="2.00"), "replay_status": "COMPLETED"})
    assert "الهدف 1" in view.text and "الهدف 2" in view.text
    for raw in ("R:R", "Replay", "Evidence", "1H"):
        assert raw not in view.text
    assert "العائد مقابل المخاطرة المخطط" in view.text
    assert "أقصى صعود لصالح الصفقة" in view.text and "أقصى تراجع ضد الصفقة" in view.text


def test_no_permanent_unavailable_box_and_claim_sentence():
    text = measurement_card(_measurement(candles_used=0),
                            verdict=("DIFFER", "CLAIM_PROFIT_MEASURED_LOSS"),
                            stated_pct="10.00")
    assert "لا شموع محفوظة" not in text
    assert "الادعاء مقابل القياس" in text and "ما ادّعاه المصدر قورن بما قيس عندنا" in text


def test_batch_summary_slim_denominator_no_ref_equal_split_outside():
    contract = summarize_measurements(
        [_measurement(status="CLOSED_TARGETS", value="7.50", residual="0.00", realized="100.00",
                      equal_split_scenario={"pnl_pct": "7.50"}),
         _measurement(status="CLOSED_STOP", value="-5.00", residual="0.00", realized="100.00",
                      equal_split_scenario={"pnl_pct": "-5.00"})],
        scope={"kind": "batch"}, received=2)
    assert contract["outcome"]["equal_split_scenario"]["outside_denominator"] is True
    assert contract["outcome"]["equal_split_scenario"]["count"] == 2
    view = build_batch_summary(
        {"source_title": "قناة", "review_state": "DRY_RUN", "review_batch_ref": "HIMP-SECRET"},
        contract=contract)
    assert "HIMP-SECRET" not in view.text and "مرجع الدفعة" not in view.text
    assert "سيناريو منفصل بتوزيع متساوٍ" in view.text and "خارج النتيجة الرسمية والمقام" in view.text
    assert "متعادلة 0" not in view.text and "لا استبعادات" not in view.text
    assert "مقام" in view.text  # denominator honesty stays


def test_batch_order_wording_is_record_not_arrival():
    view = build_batch_summary({"total_records": 2, "complete_records": 2},
                               extracted_items=[dict(CAND), dict(CAND)])
    assert "بوقت نشرها في المصدر" in view.text and "ترتيب الوصول" not in view.text


def test_title_qualifies_mismatched_reused_plan_not_this_reading():
    view = _card({"measurement": _measurement(status="CLOSED_TARGETS", value="8.00",
                                              residual="0.00", realized="100.00"),
                  "replay_status": "COMPLETED",
                  "record_reuse": "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH"})
    first = view.text.splitlines()[0]
    assert "لا نتيجة للقراءة الحالية" in first and "خطة سابقة مختلفة" in first
    assert "مغلقة كلياً" not in first and "+8.00%" not in first


def test_title_closed_unverifiable_partial_is_not_active():
    m = _measurement(status="CLOSED_UNVERIFIABLE", value="2.50", residual="50.00", realized="50.00")
    view = _card({"measurement": m, "replay_status": "COMPLETED_UNVERIFIABLE",
                  "coverage_status": "PARTIAL_WINDOW"})
    first = view.text.splitlines()[0]
    assert "نشطة" not in first and "تعذر التحقق" in first and "تغطية جزئية" in first


def test_assumed_market_from_candidate_without_replay_assumption_is_declared():
    cand = dict(CAND, market="SPOT", market_source="ASSUMED")
    view = _card({"measurement": _measurement(), "replay_status": "COMPLETED"}, cand=cand)
    assert "قيس على Spot افتراضاً معلناً" in view.text
    assert "Futures" not in view.text.splitlines()[0]


def test_assumed_identity_never_contradicts_measured_series():
    cand = dict(CAND, market="FUTURES", market_source="ASSUMED")
    view = _card({"measurement": _measurement(), "replay_status": "COMPLETED",
                  "assumed_market": "SPOT", "market_fallback": True}, cand=cand)
    assert "قيس على Spot افتراضاً معلناً" in view.text
    identity = [ln for ln in view.text.splitlines() if "شراء" in ln]
    assert identity and all("Futures" not in ln for ln in identity)


def test_empty_batch_is_named_no_sample_never_zero_of_zero():
    contract = summarize_measurements([], scope={"kind": "batch"}, received=0)
    view = build_batch_summary({"total_records": 0}, contract=contract)
    assert "لا عينة" in view.text
    assert "0 من 0" not in view.text and "مغلقة مقاسة: 0" not in view.text
