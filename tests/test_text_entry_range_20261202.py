"""A range stated on an entry line of the message text ("Entry: a - b") yields the second price; display only."""
import pytest
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S

f = S._text_entry_range_second


@pytest.mark.parametrize("text", [
    "BTCUSDT LONG FUTURES\nEntry: 70,000 - 70,300\nStop: 69,500",
    "📍 Entry: 70000 – 70300", "الدخول: 70000 إلى 70300", "Entry : 70000-70300", "**Entry:** 70000 to 70300"[:0] or "Entry: 70000 to 70300",
])
def test_strict_entry_line_range_is_read(text):
    assert f(text, "70000") == "70300"


@pytest.mark.parametrize("text", [
    "Entry: 70000", "Entry: 70,000 - 70,300 then 71,000", "Entry: 69000 - 70300",
    "TP: 70000 - 70300", "Entry 70000 - 70300", "Entry: 70000 - 70300\nBuy: 70000 - 70500", "", None,
])
def test_anything_else_is_not_a_range(text):
    assert f(text, "70000") is None


def test_needs_a_valid_entry_and_validation_stays_with_range_high():
    assert f("Entry: 70000 - 70300", None) is None
    assert f("Entry: 70000 - 70300", "abc") is None
    assert S._entry_range_high(f("Entry: 70000 - 70300", "70000"), "70000", "LONG", "69500") == "70300"
    assert S._entry_range_high(f("Entry: 70000 - 70300", "70000"), "70000", "LONG", "71000") is None
    assert S._entry_range_high(f("Entry: 70000 - 99999999", "70000"), "70000", "LONG", "69500") is None


@pytest.mark.parametrize("text", [
    "Entry: 70000 - 70300\nEntry: 69000 - 70500",
    "Entry: 70000 - 70300\nBuy zone: 68000 - 68500",
])
def test_every_range_line_must_agree_on_one_pair(text):
    assert f(text, "70000") is None


def test_same_pair_repeated_is_still_a_range():
    assert f("Entry: 70000 - 70300\nBuy: 70,000 - 70,300", "70000") == "70300"


@pytest.mark.parametrize("second", ["70", "7030", "7", "700000"])
def test_second_price_far_from_the_entry_is_dropped(second):
    assert S._entry_range_high(f(f"Entry: 70000 - {second}", "70000"), "70000", "LONG", "69500") is None


def _mat(db_session, caption, salt, image_extra=None):
    from tests.test_historical_semantic_materialization_service import _image_result, _revision
    img = _image_result(entry="100", stop_loss="90", target="110", asset="SHELL / TetherUS · 2ساعة · Binance", side="LONG")
    img["data"].update(image_extra or {})
    rev = _revision(db_session, caption, salt)
    return S().materialize_revision(db_session, revision_id=rev.id, image_result=img, default_market="FUTURES")


def test_text_range_reaches_canonical_entry_high(db_session):
    r = _mat(db_session, "#shell $shell\nEntry: 100 - 103", "a1" * 32)
    assert r["canonical"]["entry"] == "100" and r["canonical"]["entry_high"] == "103"


def test_image_range_wins_over_the_text_range(db_session):
    r = _mat(db_session, "#shell $shell\nEntry: 100 - 103", "b2" * 32, {"entry_high": "105"})
    assert r["canonical"]["entry_high"] == "105"


def test_no_range_text_leaves_no_entry_high(db_session):
    r = _mat(db_session, "#shell $shell", "c3" * 32)
    assert "entry_high" not in r["canonical"]
