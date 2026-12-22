"""Owner rule 2026-12-21: the user receives a result, not a work statement.
Inference/assumption/candle-source/basis stay in the record and analysis
layer; main cards show asset, direction, market, entry, stop, targets,
state, result and denominator only."""
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from capitalguard.interfaces.telegram.text_signal_handler import render_preview_card

FORBIDDEN = ("مستنتج", "افتراضي", "قرينة", "مصدر سعر", "سوق الشمعة", "طريقة القراءة",
             "سلسلة أسعار", "الأساس:", "لم يُذكر في النص", "غير مذكور في الرسالة")


def test_preview_card_is_clean_values_only():
    card = render_preview_card({
        "asset": "ETHUSDT", "side": "SHORT", "market": "Futures", "order_type": "LIMIT",
        "entry": "3050", "entry_high": 3083, "stop_loss": 3100, "stop_close": "1d",
        "targets": [{"price": 2900}, {"price": 2800}, {"price": 2700}],
        "inferred": {"market": "الاتجاه بيع SHORT"},
        "inference_notes": ["الاتجاه مؤكد بقرينة الأسعار"],
        "entry_market_source": {"asset": "ETHUSDT", "market": "FUTURES", "price": "3050",
                                "interval": "1m", "candle_at": "2026-12-21T17:20:00+00:00"},
    })
    for fragment in ("ETHUSDT", "SHORT", "Futures", "3050", "3100", "2900"):
        assert fragment in card
    for fragment in FORBIDDEN:
        assert fragment not in card, fragment


def test_historical_result_card_is_clean_with_result_and_denominator():
    card = build_single_result_card(
        {"asset": "ETHUSDT", "side": "SHORT", "market": "FUTURES",
         "market_source": "ASSUMED", "entry": "2920.72", "entry_high": "3083",
         "stop_loss": "3100", "targets": [{"price": 2900, "close_percent": 100}]},
        temporal_route="HISTORICAL_CANDIDATE",
        provenance={"reading_source": "ai", "intake_scope": "VERIFIED_DIRECT_CHANNEL_TEXT"},
        entry_note="الدخول من شمعة وقت النشر",
        replay_result={"replay_status": "COMPLETED", "market_assumed": True,
                       "assumed_market": "FUTURES",
                       "measurement": {"status": "CLOSED_TARGETS", "pnl_pct": "0.67",
                                       "r_multiple": "0.67",
                                       "result_contract": {"availability": "MEASURED",
                                                           "value": "0.67", "denominator": 1,
                                                           "basis": "MEASURED"}}}).text
    for fragment in ("ETHUSDT", "SHORT", "Futures", "2920.72", "المقام"):
        assert fragment in card
    for fragment in FORBIDDEN:
        assert fragment not in card, fragment


def test_duplicate_historical_card_shows_complete_clean_result():
    # Re-forward of an already registered post: the prior record's market,
    # measured numbers and daily-close stop nature are values on the card,
    # with no internal codes and no work statement.
    card = build_single_result_card(
        {"asset": "ETHUSDT", "side": "SHORT", "market": None,
         "entry": "2920.72", "entry_high": "3083", "stop_loss": "3100",
         "stop_close": "1d",
         "targets": [{"price": 2900}, {"price": 2800}, {"price": 2700}]},
        temporal_route="HISTORICAL_CANDIDATE",
        replay_result={"status": "ALREADY_REGISTERED", "duplicate": True,
                       "replay_status": "COMPLETED", "assumed_market": "FUTURES",
                       "lifecycle_status": "CLOSED_TARGETS", "coverage_status": "FULL",
                       "measurement": {"status": "CLOSED_TARGETS", "pnl_pct": "0.67",
                                       "r_multiple": "0.67",
                                       "result_contract": {"availability": "MEASURED",
                                                           "value": "0.67", "denominator": 1,
                                                           "basis": "MEASURED"}}}).text
    for fragment in ("ETHUSDT", "SHORT", "Futures", "2920.72", "3083", "منطقة دخول", "3100", "إغلاق يومي",
                     "+0.67%", "المقام", "قبل الرسوم والتمويل والانزلاق"):
        assert fragment in card, fragment
    for fragment in (*FORBIDDEN, "السوق غير محدد", "CLOSED_TARGETS", "FULL", "دورة الحياة"):
        assert fragment not in card, fragment


def test_financial_result_lines_carry_no_internal_codes():
    from capitalguard.interfaces.telegram.financial_timeline import format_financial_replay_result
    text = "\n".join(format_financial_replay_result(
        {"lifecycle_status": "CLOSED_TARGETS", "replay_status": "COMPLETED",
         "coverage_status": "FULL", "net_pnl_pct": "0.67"}))
    assert "+0.67%" in text
    for fragment in ("CLOSED_TARGETS", "FULL", "دورة الحياة", "التغطية:"):
        assert fragment not in text, fragment
