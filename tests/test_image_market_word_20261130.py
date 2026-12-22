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


def test_image_and_caption_that_disagree_give_no_market_not_the_default():
    assert S._market_value("caption says futures", {"market": "SPOT"}) is None
    assert S._market_value("caption says futures", {"market": "SPOT"}, "FUTURES") is None   # the default never settles it
    assert S._market_value("caption says spot", {"market": "PERP"}, "SPOT") is None


def test_image_and_caption_that_agree_or_one_only():
    assert S._market_value("spot trade", {"market": "SPOT"}, "FUTURES") == "SPOT"
    assert S._market_value("futures", {"market": "perp"}) == "FUTURES"
    assert S._market_value(None, {"market": "SPOT"}, "FUTURES") == "SPOT"


def _proj(raw_text, image_market, default="FUTURES"):
    from types import SimpleNamespace as NS
    def row(i, ft, val):
        return NS(id=i, field_type=ft, value_json=val, normalized_value=val, span_text=str(val), status="CANDIDATE",
                  review_status="PENDING", provenance_json={"modality": "IMAGE"}, extractor_version="t")
    rows = [row(1, "ASSET", "ETHUSDT"), row(2, "DIRECTION", "LONG"), row(3, "ENTRY", "3000"), row(4, "STOP_LOSS", "2900"), row(5, "TARGET", "3200")]
    payload = {"asset": "ETH/USDT", "market": image_market, "entry": "3000"}
    return S()._build_projection(rows, raw_text=raw_text, image_payload=payload, default_market=default)


def test_projection_conflict_when_image_and_caption_markets_differ():
    out = _proj("#ETH futures", "SPOT")
    assert out["status"] == "CONFLICT" and "market" in out["conflicting_fields"]
    assert out["canonical"]["market"] is None and out["market_resolution"]["source"] == "CONFLICT"


def test_projection_image_market_is_explicit_and_marked_as_from_the_image():
    out = _proj("#ETH", "SPOT")
    assert out["canonical"]["market"] == "SPOT"
    assert out["market_resolution"] == {"value": "SPOT", "source": "EXPLICIT", "stated_in": "IMAGE"}
    caption = _proj("#ETH spot", None)
    assert caption["market_resolution"]["stated_in"] == "CAPTION"
    assert "market" not in out["conflicting_fields"]


def test_card_says_the_market_came_from_the_image():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _mark_market_assumption
    out = _mark_market_assumption({"asset": "ETHUSDT", "market": "SPOT"}, {"market_resolution": {"source": "EXPLICIT", "stated_in": "IMAGE"}})
    assert out["market_source"] == "IMAGE"
    cap = _mark_market_assumption({"asset": "ETHUSDT", "market": "SPOT"}, {"market_resolution": {"source": "EXPLICIT", "stated_in": "CAPTION"}})
    assert "market_source" not in cap
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    card = build_single_result_card({**out, "side": "LONG", "entry": "3000", "stop_loss": "2900", "targets": [{"price": "3200"}]}, source_title="s")
    assert "(مذكور في الصورة)" not in card.text and "السوق: <code>SPOT</code>" in card.text


def test_market_in_the_ai_response_schema_reaches_the_materializer():
    from ai_service.schemas import ParseResponse
    resp = ParseResponse(status="success", parser_path_used="vision", data={"asset": "ETH/USDT", "side": "LONG", "entry": "3000", "stop_loss": "2900",
                         "targets": [{"price": "3200", "close_percent": 0.0}], "market": "SPOT"})
    payload = S._image_payload(resp.model_dump())
    assert payload["market"] == "SPOT" and S._market_value("#ETH", payload) == "SPOT"
def test_no_image_market_keeps_old_behaviour():
    assert S._market_value("LONG", None) is None
    assert S._market_value("LONG", {}, "FUTURES") == "FUTURES"


def test_vision_prompt_asks_for_a_printed_market_only():
    text = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert 'return "market" as "SPOT" or "FUTURES"' in text
    assert "Never infer it" in text


@pytest.mark.parametrize("caption,expected", [
    ("BTCUSDT_PERP long", "FUTURES"), ("btc perps setup", "FUTURES"), ("perpetual swap", "FUTURES"),
    ("PERPLEXITY coin", None), ("superperp token", None), ("PERPETUALS", None), ("spot only", "SPOT"),
])
def test_perp_words_are_whole_words_or_the_underscore_pair_form(caption, expected):
    assert S._market_value(caption, None) == expected
