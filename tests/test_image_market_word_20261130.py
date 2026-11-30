"""The market word printed in the image (SPOT / FUTURES) is read; anything else is not a market statement."""
import pathlib

import pytest

from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S


@pytest.mark.parametrize("value,expected", [
    ("SPOT", "SPOT"), ("spot", "SPOT"), (" Spot ", "SPOT"),
    ("FUTURES", "FUTURES"), ("perp", "FUTURES"), ("Perpetual", "FUTURES"), ("USDM", "FUTURES"),
])
def test_image_market_word_is_read(value, expected):
    assert S._market_value("some caption", {"market": value}) == expected


@pytest.mark.parametrize("value", ["binance", "margin", "SPOTX", "", None, "long"])
def test_other_image_values_are_not_a_market(value):
    assert S._market_value("plain caption", {"market": value}) is None
    assert S._market_value("caption says futures", {"market": value}) == "FUTURES"   # falls through to the caption words
    assert S._market_value("caption says spot", {"market": value}) == "SPOT"


def test_image_word_wins_over_caption_word_and_default():
    assert S._market_value("caption says futures", {"market": "SPOT"}) == "SPOT"
    assert S._market_value(None, {"market": "SPOT"}, "FUTURES") == "SPOT"


def test_no_image_market_keeps_old_behaviour():
    assert S._market_value("LONG", None) is None
    assert S._market_value("LONG", {}, "FUTURES") == "FUTURES"


def test_vision_prompt_asks_for_a_printed_market_only():
    text = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert 'return "market" as "SPOT" or "FUTURES"' in text
    assert "Never infer it" in text
