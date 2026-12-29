"""Market-statement detector breadth (reviewer non-blocking note 2026-12-30).

The detector in historical_ai_first_adapter.market_statement is evidence
only (MARKET_NOT_CARRIED / MARKET_CONFLICT holds); it never supplies or
replaces the AI reading's market. But it was too broad: ordinary words --
"future" (the future), "تنبيه فوري" (an instant alert), "spot the
breakout" (notice the breakout) -- were read as a stated SPOT/FUTURES
market, which can hold or conflict a record whose post never stated a
market. Only clear market statements count now; explicit Spot/Futures/
فوري/عقود آجلة forms keep working exactly as before.
"""
import pytest

from capitalguard.application.services.historical_ai_first_adapter import (
    market_conflict, market_statement, stated_market)

SIGNAL = "BTCUSDT LONG\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"


@pytest.mark.parametrize("phrase", [
    "future",                       # reviewer example, verbatim
    "in the future we may add more targets",
    "future targets will be announced later",
    "تنبيه فوري",                    # reviewer example, verbatim
    "تنبيه فوري: اقترب السعر من الدخول",
    "التنبيه الفوري يصلك عند التفعيل",
    "إشعار فوري عند ضرب الهدف",
    "دخول فوري عند كسر القمة",
    "spot the breakout",            # reviewer example, verbatim
    "spot the breakout above 47000",
    "can you spot the difference",
    "on the spot",
])
def test_ordinary_words_are_not_a_stated_market(phrase):
    assert market_statement(f"{phrase}\n{SIGNAL}") is None
    assert stated_market(f"{phrase}\n{SIGNAL}") is None


@pytest.mark.parametrize("phrase,expected", [
    ("Spot", "SPOT"),
    ("BTCUSDT LONG Spot", "SPOT"),
    ("السوق Spot", "SPOT"),
    ("Market: Spot", "SPOT"),
    ("spot market", "SPOT"),
    ("سبوت", "SPOT"),
    ("السوق الفوري", "SPOT"),
    ("سوق فوري", "SPOT"),
    ("فوري Spot", "SPOT"),
    ("Futures", "FUTURES"),
    ("BTCUSDT LONG Futures", "FUTURES"),
    ("Market: Futures", "FUTURES"),
    ("futures market", "FUTURES"),
    ("فيوتشر", "FUTURES"),
    ("العقود الآجلة", "FUTURES"),
    ("عقود آجلة", "FUTURES"),
    ("العقود الآجلة Futures", "FUTURES"),
    ("perp", "FUTURES"),
    ("perpetual", "FUTURES"),
])
def test_explicit_market_statements_still_count(phrase, expected):
    assert market_statement(f"{phrase}\n{SIGNAL}") == expected


def test_both_markets_still_a_named_conflict():
    assert market_statement(f"Spot and Futures\n{SIGNAL}") == "BOTH"
    assert market_conflict({"market": "SPOT"}, f"Spot and Futures\n{SIGNAL}") is True


def test_ordinary_words_never_conflict_with_the_reading():
    # A reading that carries FUTURES must not be conflicted by an instant
    # alert line, and a SPOT reading not by "future"/"spot the breakout".
    assert market_conflict({"market": "FUTURES"}, f"تنبيه فوري\n{SIGNAL}") is False
    assert market_conflict({"market": "SPOT"}, f"future\n{SIGNAL}") is False
    assert market_conflict({"market": "FUTURES"}, f"spot the breakout\n{SIGNAL}") is False
