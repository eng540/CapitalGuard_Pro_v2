"""Explicit market stated in the post must travel from the AI reading to the decision record."""
from capitalguard.application.services.historical_ai_first_adapter import authoritative_record
from capitalguard.application.services.historical_ai_routing import _hydrate
from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256

SAMPLE = ("BTCUSDT · بيع · العقود الآجلة\nالدخول: 46,568.00\nوقف الخسارة: 46,789.4835\n"
          "الهدف 1: 46,464.7842 · الحصة: 30%\nالهدف 2: 46,418.2263 · الحصة: 50%\n"
          "الهدف 3: 46,371.6684 · الحصة: 20%")
RAW = {"asset": "BTCUSDT", "side": "SHORT", "entry": 46568, "stop_loss": 46789.4835,
       "market": "FUTURES",
       "targets": [{"price": 46464.7842, "close_percent": 30},
                   {"price": 46418.2263, "close_percent": 50},
                   {"price": 46371.6684, "close_percent": 20}]}


def _record(text, reading):
    return {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(text), "final_reading": reading}


def test_hydrate_carries_market_on_complete_reading():
    assert _hydrate(RAW)["market"] == "FUTURES"


def test_sample_market_reaches_decision_record():
    reading = {**RAW, "targets": [{**t, "pct_observed": True} for t in RAW["targets"]]}
    out = authoritative_record(_record(SAMPLE, reading), SAMPLE)
    assert out["reading"]["market"] == "FUTURES"
    assert ("MARKET_NOT_CARRIED", "market") not in out["structured_review"]["issues"]


def test_unstated_market_not_invented():
    text = SAMPLE.replace(" · العقود الآجلة", "")
    reading = {k: v for k, v in RAW.items() if k != "market"}
    out = authoritative_record(_record(text, reading), text)
    assert out["reading"]["market"] is None
    assert ("MARKET_NOT_CARRIED", "market") not in out["structured_review"]["issues"]


def test_conflicting_market_is_named_and_reading_value_retained():
    # Template evidence names the conflict only: the reading's market is the
    # record, never dropped or replaced.
    text = SAMPLE + "\nفوري Spot"
    out = authoritative_record(_record(text, RAW), text)
    assert out["reading"]["market"] == "FUTURES"
    assert ("MARKET_CONFLICT", "market") in out["structured_review"]["issues"]
    assert out["needs_review"] is True


def test_declared_market_absent_from_reading_stays_absent():
    # The text declares Futures but the reading carries no market: it stays
    # absent (None, the template fills nothing) under the named
    # MARKET_NOT_CARRIED hold until the analyst confirms the market.
    reading = {k: v for k, v in RAW.items() if k != "market"}
    out = authoritative_record(_record(SAMPLE, reading), SAMPLE)
    assert out["reading"]["market"] is None
    assert ("MARKET_NOT_CARRIED", "market") in out["structured_review"]["path_issues"]
    assert ("MARKET_CONFLICT", "market") not in out["structured_review"]["issues"]
    assert out["needs_review"] is True and out["provisional"] is False
