"""A stated entry range (0.0220-0.0230) is shown as a range; nothing else about the stored entry changes."""
from decimal import Decimal
import sys, pathlib
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
from capitalguard.interfaces.telegram.historical_forwarding_handler import _card_data_with_reading
from capitalguard.interfaces.telegram.presentation_adapter import build_card

BASE = {"asset": "XUSDT", "side": "LONG", "entry": "0.022", "stop_loss": "0.0215", "targets": [{"price": "0.025", "close_percent": 100}]}


def test_range_high_accepts_only_a_finite_different_positive_number():
    f = S._entry_range_high
    assert f("0.0230", "0.0220") == "0.0230"
    for bad in (None, "", "abc", "NaN", "Infinity", "0.0220", "0", "-1", True):
        assert f(bad, "0.0220") is None
    assert f("0.0230", None) is None


def test_card_shows_the_range_and_says_which_value_is_stored():
    text = build_card({**BASE, "entry_high": "0.0230"}).text
    assert "0.022 - 0.0230" in text and "(منطقة دخول كما كُتبت)" in text and "الحد الأول" not in text


def test_card_without_a_range_is_unchanged():
    text = build_card(BASE).text
    assert "نطاق" not in text and "الدخول: <code>0.022</code>" in text


def test_reading_card_gets_the_range_only_when_both_sources_agree_on_the_entry():
    mat = {"entry": "0.022", "entry_high": "0.0230", "market": "FUTURES"}
    assert _card_data_with_reading(BASE, mat, dict(BASE), "SUCCESS").get("entry_high") == "0.0230"
    other = {**BASE, "entry": "0.5"}
    assert "entry_high" not in _card_data_with_reading(other, mat, dict(other), "SUCCESS")


def test_ai_service_drops_a_bad_entry_high_and_the_prompt_asks_for_the_range():
    src = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert "entry_high" in src and "Entry range" in src
    assert '"entry_high": str(data.get("entry_high"))' in pathlib.Path("ai_service/main.py").read_text()


def test_range_high_sanity_wild_value_and_wrong_side_of_the_stop_are_dropped():
    f = S._entry_range_high
    assert f("22", "0.022", "LONG", "0.0215") is None          # 1000x
    assert f("0.0230", "0.022", "LONG", "0.0215") == "0.0230"
    assert f("0.0230", "0.022", "LONG", "0.0250") is None       # LONG: high must be above the stop
    assert f("0.0210", "0.022", "SHORT", "0.0230") == "0.0210"
    assert f("0.0240", "0.022", "SHORT", "0.0230") is None      # SHORT: high must be below the stop
    assert f("0.0100", "0.022", "LONG", "0.0005") is None       # below 0.5x
    assert f("0.0220000", "0.022") is None                      # equal as Decimal, not as text


def test_ai_service_applies_the_same_sanity_to_entry_high():
    src = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert "entry_val / 2 <= _eh <= entry_val * 2" in src and "_eh <= sl_val" in src and "_eh >= sl_val" in src
