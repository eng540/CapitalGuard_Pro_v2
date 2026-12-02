import pytest
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository


def _targets(text):
    parser = HistoricalParserService(ParsingService(ParsingRepository))
    return [str(t["price"]) for t in (parser.parse(text).data or {}).get("targets", [])]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("BTCUSDT LONG FUTURES. Entry 81500. Targets 82000 / 82500 / 83000. Stop 81000. Posted 2026-10-20 13:00 UTC.", ["82000", "82500", "83000"]),
        ("BTCUSDT LONG FUTURES. Entry 82700. Targets 83100 / 83300. Stop 82500.", ["83100", "83300"]),
        ("BTCUSDT LONG FUTURES. Entry 81500. Targets 82000, 82500, 83000. Stop 81000.", ["82000", "82500", "83000"]),
        ("BTC LONG entry 100 tp 110 | 120 | 130 sl 95", ["110", "120", "130"]),
        ("FETUSDT LONG SPOT\nEntry 0.151\nTP1: 0.228\nTP2: 0.245\nTP3: 0.272\nTP4: 0.29\nTP5: 0.38\nSL 0.144", ["0.228", "0.245", "0.272", "0.29", "0.38"]),
    ],
)
def test_separated_targets_all_extracted(text, expected):
    assert _targets(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("BTC LONG entry 100 tp 110 / 25 Oct sl 95", ["110"]),
        ("BTC LONG entry 100 tp 110 / 3 sl 95", ["110"]),
        ("BTC LONG entry 100 tp 110 / 120 - 130 sl 95", ["110"]),
    ],
)
def test_slash_does_not_take_dates_or_tiny_numbers(text, expected):
    assert _targets(text) == expected
