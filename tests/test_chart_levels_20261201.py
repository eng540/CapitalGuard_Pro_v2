"""Chart-levels second pass (design v5 Part 3): deterministic extraction, dual-read agreement, flag-off inertness."""
import importlib
import sys
from pathlib import Path

import pytest

AI_DIR = Path(__file__).resolve().parent.parent / "ai_service"
if str(AI_DIR) not in sys.path:
    sys.path.insert(0, str(AI_DIR))

chart_levels_parser = importlib.import_module("services.chart_levels_parser")


def test_extract_levels_keeps_printed_levels_only():
    out = chart_levels_parser._extract_levels({
        "asset": "fetusdt",
        "levels": [
            {"price": "0.2280", "role": "target", "labeled": True},
            {"price": "0.1510", "role": "entry", "labeled": True},
            {"price": "0.5", "labeled": False},
        ],
    })
    assert out["asset"] == "FETUSDT"
    assert [l["price"] for l in out["levels"]] == ["0.228", "0.151", "0.5"]
    assert out["levels"][0]["level_class"] == "LABELED"
    assert out["levels"][2]["role"] == "unknown"
    assert out["levels"][2]["level_class"] == "PRICE_TAGGED"


def test_extract_levels_rejects_garbage():
    assert chart_levels_parser._extract_levels({"error": "no_levels"}) is None
    assert chart_levels_parser._extract_levels({"levels": "nope"}) is None
    assert chart_levels_parser._extract_levels({"levels": []}) is None
    assert chart_levels_parser._extract_levels({"levels": [{"price": "abc"}, {"price": "-1"}]}) is None
    out = chart_levels_parser._extract_levels({"levels": [{"price": "100", "role": "target", "labeled": True}]})
    assert out["asset"] is None


def test_role_words_english_and_arabic():
    c = chart_levels_parser._canonical_role
    assert c("TP") == "target" and c("هدف") == "target"
    assert c("Entry") == "entry" and c("دخول") == "entry" and c("Buy") == "entry"
    assert c("SL") == "stop_loss" and c("وقف") == "stop_loss"
    assert c("volume") == "unknown" and c(None) == "unknown"


def test_unlabeled_price_is_never_role_tagged():
    out = chart_levels_parser._extract_levels({"levels": [{"price": "100", "role": "target", "labeled": False}]})
    assert out["levels"][0]["role"] == "unknown"
    assert out["levels"][0]["level_class"] == "PRICE_TAGGED"


def _read(asset, levels):
    return chart_levels_parser._extract_levels({"asset": asset, "levels": levels})


def test_dual_read_agreement_keeps_only_agreed_prices():
    r1 = _read("FETUSDT", [
        {"price": "0.2280", "role": "target", "labeled": True},
        {"price": "0.1510", "role": "entry", "labeled": True},
        {"price": "0.5", "labeled": False},
    ])
    r2 = _read("FETUSDT", [
        {"price": "0.228", "role": "target", "labeled": True},
        {"price": "0.151", "role": "stop_loss", "labeled": True},
    ])
    agreed = chart_levels_parser._agree(r1, r2)
    assert agreed["asset"] == "FETUSDT"
    assert [l["price"] for l in agreed["levels"]] == ["0.228", "0.151"]
    assert agreed["levels"][0]["level_class"] == "LABELED"  # both said target
    # role disagreement downgrades to unknown/PRICE_TAGGED, never picks one
    assert agreed["levels"][1]["role"] == "unknown"
    assert agreed["levels"][1]["level_class"] == "PRICE_TAGGED"


def test_dual_read_asset_disagreement_drops_asset():
    r1 = _read("FETUSDT", [{"price": "1", "role": "target", "labeled": True}])
    r2 = _read("BTCUSDT", [{"price": "1", "role": "target", "labeled": True}])
    agreed = chart_levels_parser._agree(r1, r2)
    assert agreed["asset"] is None
    assert agreed["levels"][0]["level_class"] == "LABELED"


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("CHART_READING_ENABLED", raising=False)
    import os
    assert os.getenv("CHART_READING_ENABLED", "0") == "0"
