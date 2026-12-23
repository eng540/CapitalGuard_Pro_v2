"""Separated target tokens are marked as evidence, never read locally.

Contract: local interpreters were abolished by the owner's decision of
2026-12-22 19:52 (Aden) — AI alone interprets/reads, system logic never
interprets (repair plan stage 8). ``HistoricalParserService.parse`` was
deleted with that decision; what remains is deterministic evidence
marking via ``evidence()``: it flags the target tokens stated in the
source text (slash/comma/pipe/label separated, never dates or tiny
numbers) so an AI reading can be checked against them, but it fills no
asset/side/entry/stop/target value into a reading.
"""
import pytest
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository


def _evidence(text):
    parser = HistoricalParserService(ParsingService(ParsingRepository))
    assert not hasattr(parser, "parse")  # no local reading path (2026-12-22 19:52)
    evidence = parser.evidence(text)
    assert evidence.parse_status == "UNPARSED"
    assert evidence.parser_path == "evidence_marking"
    # Evidence marking only: no reading fields are extracted locally.
    for field in ("asset", "side", "entry", "stop_loss", "targets"):
        assert field not in evidence.data
    return evidence.data["target_tokens"]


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
def test_separated_targets_all_marked_as_evidence(text, expected):
    assert _evidence(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("BTC LONG entry 100 tp 110 / 25 Oct sl 95", ["110"]),
        ("BTC LONG entry 100 tp 110 / 3 sl 95", ["110"]),
        ("BTC LONG entry 100 tp 110 / 120 - 130 sl 95", ["110"]),
    ],
)
def test_slash_does_not_take_dates_or_tiny_numbers(text, expected):
    assert _evidence(text) == expected
