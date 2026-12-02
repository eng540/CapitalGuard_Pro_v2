from decimal import Decimal

from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository


def parser():
    return HistoricalParserService(ParsingService(ParsingRepository))


def test_historical_parser_parses_complete_signal_without_live_creation():
    result = parser().parse(
        "#BTCUSDT LONG Entry: 65000 Stop: 64000 TP1: 66000@50% TP2: 67000@50%"
    )

    assert result.parse_status == "PARSED"
    assert result.data["asset"] == "BTCUSDT"
    assert result.data["side"] == "LONG"
    assert result.data["entry"] == Decimal("65000")
    assert result.data["stop_loss"] == Decimal("64000")
    assert len(result.data["targets"]) == 2
    assert result.confidence_score == Decimal("1.0000")


def test_historical_parser_supports_arabic_labels_and_reports_partial_data():
    result = parser().parse("#ETHUSDT شراء دخول 3000 وقف 2900")

    assert result.data["asset"] == "ETHUSDT"
    assert result.data["side"] == "LONG"
    assert result.data["entry"] == Decimal("3000")
    assert result.data["stop_loss"] == Decimal("2900")
    assert result.parse_status == "PARTIAL"
    assert "TARGETS_NOT_FOUND" in result.errors


def test_historical_parser_rejects_non_signal_text_without_side_effects():
    result = parser().parse("announcement: maintenance window tomorrow")

    assert result.parse_status == "UNPARSED"
    assert result.data["asset"] is None
    assert result.data["entry"] is None
    assert result.data["targets"] == []


def test_historical_parser_exposes_source_outcome_mismatch_for_closed_signal():
    result = parser().parse(
        "#LSKUSDT LONG TRADE CLOSED Result: +0.95% Exit: 0.19500 "
        "Entry: 0.21000 Stop: 0.19500 TP1: 0.22000@20% TP2: 0.24000@20% "
        "TP3: 0.25000@20% TP4: 0.26000@20% TP5: 0.28300@20%"
    )

    assert result.parse_status == "PARSED"
    assert result.data["financial_outcome"]["status"] == "MISMATCH"
    assert result.data["financial_outcome"]["derived_pnl_pct"] == "-7.142857142857142857142857143"
    assert "FINANCIAL_CONSISTENCY_REVIEW" in result.data["financial_outcome"]["warnings"]


def test_historical_parser_ignores_tp_markers_in_latest_updates():
    result = parser().parse(
        "#BTCUSDT LONG TRADE CLOSED Exit: 73000 Entry: 72839.20 Stop: 72000 "
        "TP1: 73000 (50%) TP2: 74000 (100%) Latest Updates: 23:05 Final Close 23:05 TP1"
    )

    assert result.parse_status == "PARSED"
    assert [item["price"] for item in result.data["targets"]] == [Decimal("73000"), Decimal("74000")]


def test_historical_parser_normalizes_k_suffix_targets_without_truncating_price():
    result = parser().parse(
        "#BTCUSDT LONG Entry 77K SL 76K TP 78K Leverage 5X"
    )

    assert result.parse_status == "PARSED"
    assert result.data["asset"] == "BTCUSDT"
    assert result.data["side"] == "LONG"
    assert result.data["entry"] == Decimal("77000")
    assert result.data["stop_loss"] == Decimal("76000")
    assert result.data["targets"][0]["price"] == Decimal("78000")
    assert result.data["financial_consistency"]["is_consistent"] is True


def test_target_marker_followed_by_a_list_keeps_every_price_and_never_reads_a_price_as_an_index():
    r = parser().parse("BTCUSDT LONG entry 60000 stop 59500 tp 60500 61000")
    assert [t["price"] for t in r.data["targets"]] == [Decimal("60500"), Decimal("61000")] and r.parse_status == "PARSED"
    r = parser().parse("شراء ETHUSDT دخول 3000 وقف 2900 هدف 3100 3200")
    assert [t["price"] for t in r.data["targets"]] == [Decimal("3100"), Decimal("3200")] and r.parse_status == "PARSED"
    r = parser().parse("ETHUSDT LONG entry 3000 sl 2900 Targets: 3100, 3200, 3300")
    assert [t["price"] for t in r.data["targets"]] == [Decimal("3100"), Decimal("3200"), Decimal("3300")]


def test_leverage_and_multiplier_words_after_a_target_are_not_targets():
    r = parser().parse("ETHUSDT LONG entry 100 sl 90 TP 110 leverage 10x")
    assert [t["price"] for t in r.data["targets"]] == [Decimal("110")]
    r = parser().parse("ETHUSDT LONG entry 100 sl 90 tp 110 5x")
    assert [t["price"] for t in r.data["targets"]] == [Decimal("110")]


def _prices(text):
    return [t["price"] for t in parser().parse(text).data["targets"]]


def test_follow_on_numbers_with_unit_words_are_not_targets():
    for tail in ("20 pips", "15 min", "2 hours", "3 days", "1 lots", "5x", "30%", "15m", "20 usdt",
                 "20 usd", "50 dollars", "2 contracts", "100$"):
        assert _prices(f"ETHUSDT LONG entry 100 sl 90 tp 110 {tail}") == [Decimal("110")], tail


def test_follow_on_numbers_must_be_in_range_of_the_first_target():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 2024") == [Decimal("3100")]   # a year
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 4") == [Decimal("3100")]      # an index number
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 3200 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]


def test_m_and_b_suffix_on_follow_on_numbers_is_not_read_but_k_is():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 15m") == [Decimal("3100")]
    assert _prices("BTCUSDT LONG entry 60K sl 59K tp 61K 62K") == [Decimal("61000"), Decimal("62000")]


def test_and_wa_thumma_are_separators():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 Targets 3100, 3200 and 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]
    assert _prices("شراء ETHUSDT دخول 3000 وقف 2900 هدف 3100 و 3200 ثم 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]
