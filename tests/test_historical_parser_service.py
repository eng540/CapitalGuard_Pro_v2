"""Stage 8: HistoricalParserService is evidence marking only.

The local parse() reading decision is deleted (owner 2026-12-22 19:52:
AI alone interprets). These pins keep the deterministic target-token
evidence behavior and prove no reading values are extracted.
"""
from decimal import Decimal

from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository


def parser():
    return HistoricalParserService(ParsingService(ParsingRepository))


def test_evidence_never_extracts_a_reading():
    result = parser().evidence(
        "#BTCUSDT LONG Entry: 65000 Stop: 64000 TP1: 66000@50% TP2: 67000@50%")
    assert result.parse_status == "UNPARSED"
    assert result.parser_path == "evidence_marking"
    assert not hasattr(parser(), "parse")
    for key in ("asset", "side", "entry", "stop_loss", "targets"):
        assert key not in result.data, key
    assert result.data["target_tokens"] == ["66000@50%", "67000@50%"]


def test_evidence_closing_facts_and_unbound_percentages():
    result = parser().evidence(
        "#LSKUSDT LONG TRADE CLOSED Result: +0.95% Exit: 0.19500 "
        "Entry: 0.21000 Stop: 0.19500 TP1: 0.22000 TP2: 0.24000")
    assert result.data["exit_price"] == Decimal("0.19500")
    assert result.data["reported_pnl_pct"] == Decimal("0.95")


def test_evidence_non_signal_text_marks_nothing():
    result = parser().evidence("announcement: maintenance window tomorrow")
    assert result.parse_status == "UNPARSED"
    assert result.data["target_tokens"] == []
    assert result.data["exit_price"] is None


def _prices(text):
    svc = ParsingService(ParsingRepository)
    tokens = parser().evidence(text).data["target_tokens"]
    return [t["price"] for t in svc._parse_targets_list(tokens)]


def test_target_marker_followed_by_a_list_keeps_every_price():
    assert _prices("BTCUSDT LONG entry 60000 stop 59500 tp 60500 61000") == [Decimal("60500"), Decimal("61000")]
    assert _prices("شراء ETHUSDT دخول 3000 وقف 2900 هدف 3100 3200") == [Decimal("3100"), Decimal("3200")]
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 Targets: 3100, 3200, 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]


def test_leverage_and_multiplier_words_after_a_target_are_not_targets():
    assert _prices("ETHUSDT LONG entry 100 sl 90 TP 110 leverage 10x") == [Decimal("110")]
    assert _prices("ETHUSDT LONG entry 100 sl 90 tp 110 5x") == [Decimal("110")]


def test_follow_on_numbers_with_unit_words_are_not_targets():
    for tail in ("20 pips", "15 min", "2 hours", "3 days", "1 lots", "5x", "30%", "15m", "20 usdt",
                 "20 usd", "50 dollars", "2 contracts", "100$"):
        assert _prices(f"ETHUSDT LONG entry 100 sl 90 tp 110 {tail}") == [Decimal("110")], tail


def test_follow_on_numbers_must_be_in_range_of_the_first_target():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 2024") == [Decimal("3100")]
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 4") == [Decimal("3100")]
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 3200 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]


def test_m_and_b_suffix_on_follow_on_numbers_is_not_read_but_k_is():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 tp 3100 15m") == [Decimal("3100")]
    assert _prices("BTCUSDT LONG entry 60K sl 59K tp 61K 62K") == [Decimal("61000"), Decimal("62000")]


def test_and_wa_thumma_are_separators():
    assert _prices("ETHUSDT LONG entry 3000 sl 2900 Targets 3100, 3200 and 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]
    assert _prices("شراء ETHUSDT دخول 3000 وقف 2900 هدف 3100 و 3200 ثم 3300") == [Decimal("3100"), Decimal("3200"), Decimal("3300")]


def test_k_suffix_target_token_not_truncated():
    assert _prices("#BTCUSDT LONG Entry 77K SL 76K TP 78K Leverage 5X") == [Decimal("78000")]
