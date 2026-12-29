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
    "future update coming soon",
    "Market: future update coming soon",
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
    ("the spot market", "SPOT"),  # reviewer HOLD 2026-12-30 02:32
    ("in the spot market", "SPOT"),
    ("سبوت", "SPOT"),
    ("السوق الفوري", "SPOT"),
    ("سوق فوري", "SPOT"),
    ("فوري Spot", "SPOT"),
    ("Futures", "FUTURES"),
    ("BTCUSDT LONG Futures", "FUTURES"),
    ("Market: Futures", "FUTURES"),
    ("Market: Future", "FUTURES"),  # reviewer HOLD 2026-12-30 02:32
    ("Market - Future", "FUTURES"),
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


def _single_truth_codes(text, market_value, evidence):
    import asyncio
    from capitalguard.application.services import single_truth_extraction as S
    reply = {"message_kind": "SIGNAL", "asset": {"value": "BTCUSDT", "evidence": "BTCUSDT"},
             "side": {"value": "LONG", "source": "INFERRED_FROM_PRICES", "evidence": ""},
             "entries": [{"price": "46568", "evidence": "Entry: 46568"}],
             "stop_loss": {"value": "44200", "evidence": "SL: 44200"},
             "targets": [{"price": "48200", "evidence": "TP1: 48200"}],
             "market": {"value": market_value, "evidence": evidence}}

    async def call(t, feedback):
        return reply
    out = asyncio.run(S.read_single_truth(text, call))
    return [f.code for f in out.failures]


def test_single_truth_accepts_the_spot_market_as_spot_evidence():
    text = f"the spot market\n{SIGNAL}"
    assert "MARKET_NOT_STATED" not in _single_truth_codes(text, "SPOT", "the spot market")


def test_single_truth_accepts_market_future_as_futures_evidence():
    text = f"Market: Future\n{SIGNAL}"
    assert "MARKET_NOT_STATED" not in _single_truth_codes(text, "FUTURES", "Market: Future")


def test_single_truth_still_rejects_ordinary_future_and_spot_verb():
    assert "MARKET_NOT_STATED" in _single_truth_codes(
        f"future update\n{SIGNAL}", "FUTURES", "future update")
    assert "MARKET_NOT_STATED" in _single_truth_codes(
        f"spot the breakout\n{SIGNAL}", "SPOT", "spot the breakout")
    assert "MARKET_NOT_STATED" in _single_truth_codes(
        f"on the spot\n{SIGNAL}", "SPOT", "on the spot")


# Reviewer HOLD 2026-12-30 02:42: the post-label exclusion after
# "Market: Future" used \s+, which crosses newlines -- a next line starting
# with Target/Price/Update erased a stated FUTURES market. The exclusion
# is same-line only, in both detectors.
@pytest.mark.parametrize("next_line", [
    "Target: 48200",
    "Price: 46568",
    "Update: entry filled",
])
def test_market_future_label_survives_next_line(next_line):
    text = f"BTCUSDT LONG\nMarket: Future\n{next_line}\n{SIGNAL}"
    assert market_statement(text) == "FUTURES"
    assert stated_market(text) == "FUTURES"
    assert "MARKET_NOT_STATED" not in _single_truth_codes(
        text, "FUTURES", "Market: Future")


@pytest.mark.parametrize("phrase", [
    "Market: Future update coming soon",
    "Market: Future price outlook",
    "Market: Future target plan",
])
def test_market_future_same_line_exclusion_still_applies(phrase):
    assert market_statement(f"{phrase}\n{SIGNAL}") is None
    assert "MARKET_NOT_STATED" in _single_truth_codes(
        f"{phrase}\n{SIGNAL}", "FUTURES", phrase)
