"""Historical adapter batch 2026-12-29: the AI reading is the record.

Contract decision documented here and in historical_ai_first_adapter: an
entry-leg blocker (MULTI_ENTRY) may only come from the reading's own
contract -- a declared multi-level plan (entry_kind LADDER / entry_levels)
that is incomplete or geometrically inconsistent. A local entry-line or
market-word template never reshapes levels and never supplies/drops/
replaces the market. A market absent from the reading stays absent (None);
an unread number stays named unread information. But stated evidence the
reading did not carry -- an entry level (UNREAD_ENTRY_LEVEL) or a stated
market (MARKET_NOT_CARRIED) -- is a named hold: nothing is supplied, yet
the record does not progress to simulation (never on an assumed market)
until the analyst confirms.
"""
import asyncio

from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services.historical_ai_routing import (
    NO_LOCAL, route_text_ai_first_verified)
from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_structured_review import source_review

READING = {"asset": "BTCUSDT", "side": "LONG", "entry": "46568",
           "stop_loss": "44200", "market": "SPOT",
           "targets": [{"price": "48200", "close_percent": 100, "pct_observed": True}]}


def _authoritative(text, reading):
    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(text),
              "final_reading": reading}
    return adapter.authoritative_record(record, text)


def test_spot_consumed_from_reading_even_with_template_disabled(monkeypatch):
    monkeypatch.setattr(adapter, "market_statement", lambda _text: None)
    out = _authoritative("🪙 السوق Spot.\nBTCUSDT LONG\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)",
                         dict(READING))
    assert out["reading"]["market"] == "SPOT"
    assert ("MARKET_CONFLICT", "market") not in out["structured_review"]["issues"]


def test_market_phrasing_template_cannot_match_still_survives():
    # No market word the template knows; the AI read Spot and Spot stands.
    text = "BTCUSDT LONG — شراء الأصل نفسه مباشرة دون عقود\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    assert adapter.market_statement(text) is None
    out = _authoritative(text, dict(READING))
    assert out["reading"]["market"] == "SPOT"
    assert out["structured_review"]["issues"] == []


def test_market_conflict_named_never_replaced_or_dropped():
    text = "BTCUSDT LONG Spot\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    out = _authoritative(text, {**READING, "market": "FUTURES"})
    assert out["reading"]["market"] == "FUTURES"
    assert ("MARKET_CONFLICT", "market") in out["structured_review"]["issues"]
    assert out["needs_review"] is True


def test_absent_market_stays_absent_despite_declared_word():
    # The template fills nothing (market stays None) -- but the stated
    # market the reading did not carry is a named hold, not silence.
    text = "BTCUSDT LONG Spot\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    reading = {k: v for k, v in READING.items() if k != "market"}
    out = _authoritative(text, reading)
    assert out["reading"]["market"] is None
    assert ("MARKET_NOT_CARRIED", "market") in out["structured_review"]["path_issues"]
    assert ("MARKET_CONFLICT", "market") not in out["structured_review"]["issues"]
    assert out["needs_review"] is True and out["provisional"] is False


def _no_market_record(text, reading):
    return {"mode": "AI_FIRST", "outcome": "AI_PARSED",
            "raw_text_sha256": raw_text_sha256(text), "final_reading": reading}


def test_stated_spot_absent_from_reading_holds_never_assumed_futures(monkeypatch):
    # Reviewer HOLD 2 reproduction (2026-12-29): the text states SPOT, the
    # AI reading carries no market, and the assumed-market policy is on
    # (DIRECT_AUTO passes FUTURES as the default). The record must hold by
    # name -- never simulate on the assumed FUTURES series. The template
    # still supplies nothing: the reading's market stays absent.
    from capitalguard.config import settings
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES")
    text = "BTCUSDT LONG Spot\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    reading = {k: v for k, v in READING.items() if k != "market"}
    record = _no_market_record(text, reading)
    out = adapter.authoritative_record(record, text)
    assert out["reading"]["market"] is None  # template fills nothing
    assert ("MARKET_NOT_CARRIED", "market") in out["structured_review"]["path_issues"]
    assert ("MARKET_CONFLICT", "market") not in out["structured_review"]["issues"]
    assert out["needs_review"] is True and out["provisional"] is False
    projection = projection_from_record(out, {}, "FUTURES")  # DIRECT_AUTO default
    assert projection["status"] != "SUCCESS"
    assert projection["canonical"]["market"] is None  # no assumed FUTURES stands in
    assert projection["market_resolution"]["source"] == "NOT_CARRIED"
    # The adapted boundary holds the same way (not provisional-ok).
    assert ("MARKET_NOT_CARRIED", "market") in adapter.blockers(record, text)
    assert adapter.adapt(record, text) is None
    assert any("السوق" in line for line in adapter.review_reason_lines(record, text))


def test_stated_futures_absent_from_reading_holds_the_same(monkeypatch):
    # Mirror: text states FUTURES, reading carries no market. Same named
    # hold even when the assumed policy would name SPOT -- and the hold does
    # not depend on the assumption coincidentally matching either.
    from capitalguard.config import settings
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "SPOT")
    text = "BTCUSDT LONG Futures\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    reading = {k: v for k, v in READING.items() if k != "market"}
    out = adapter.authoritative_record(_no_market_record(text, reading), text)
    assert out["reading"]["market"] is None
    assert ("MARKET_NOT_CARRIED", "market") in out["structured_review"]["path_issues"]
    assert out["needs_review"] is True and out["provisional"] is False
    projection = projection_from_record(out, {}, "SPOT")
    assert projection["status"] != "SUCCESS"
    assert projection["canonical"]["market"] is None


def test_stated_spot_with_leverage_never_infers_futures(monkeypatch):
    # Leverage in the reading must not infer FUTURES over a stated SPOT the
    # reading failed to carry: the hold nulls the canonical market.
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record)
    text = "BTCUSDT LONG Spot\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    reading = {k: v for k, v in READING.items() if k != "market"}
    reading["leverage"] = 10
    out = adapter.authoritative_record(_no_market_record(text, reading), text)
    assert ("MARKET_NOT_CARRIED", "market") in out["structured_review"]["path_issues"]
    projection = projection_from_record(out, {}, "FUTURES")
    assert projection["status"] != "SUCCESS"
    assert projection["canonical"]["market"] is None


def test_silent_text_absent_market_keeps_assumed_default_rule(monkeypatch):
    # The assumed-market default governs a post that does not mention the
    # market at all: no hold, policy default applies exactly as before.
    from capitalguard.config import settings
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES")
    text = "BTCUSDT LONG\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    assert adapter.market_statement(text) is None
    reading = {k: v for k, v in READING.items() if k != "market"}
    out = adapter.authoritative_record(_no_market_record(text, reading), text)
    assert out["reading"]["market"] is None
    assert ("MARKET_NOT_CARRIED", "market") not in out["structured_review"]["issues"]
    assert out["needs_review"] is False
    projection = projection_from_record(out, {}, "FUTURES")
    assert projection["status"] == "SUCCESS"
    assert projection["canonical"]["market"] == "FUTURES"
    assert projection["market_resolution"]["source"] == "POLICY_DEFAULT"


def test_entry_line_number_never_generates_multi_entry():
    # Entry-line template evidence the reading does not carry: no MULTI_ENTRY
    # and no reshaped levels -- but a named hold (UNREAD_ENTRY_LEVEL) stops
    # progress until the analyst confirms the plan (reviewer HOLD 2026-12-29).
    text = ("BTCUSDT LONG\nEntry 1 - 46568 (60%)\nEntry 2 - 45400 (40%)\n"
            "SL: 44200\nTP1: 48200 (100%)")
    review = source_review({"final_reading": {**READING, "entry_kind": "LIMIT"}}, text)
    assert ("MULTI_ENTRY", "entry") not in review["issues"]
    assert ("UNREAD_ENTRY_LEVEL", "entry") in review["path_issues"]
    assert review["entry_levels_all"] == [] and review["entry_levels"] == []
    assert review["entry_evidence_unread"] is True
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED",
              "unread_numbers": ["45400"], "final_reading": dict(READING)}
    assert ("MULTI_ENTRY", "entry") not in adapter.blockers(record, text)
    assert ("UNREAD_ENTRY_LEVEL", "entry") in adapter.blockers(record, text)
    assert any("45400" in line for line in adapter.unused_number_lines(record))


def test_unread_second_entry_level_holds_authoritative_record():
    # Reviewer HOLD reproduction: a complete reading that did not carry the
    # second entry price must not come out SUCCESS on the historical
    # materialization path; it waits for analyst confirmation.
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record)
    text = ("BTCUSDT LONG Spot\nEntry 1 - 46568 (60%)\nEntry 2 - 45400 (40%)\n"
            "SL: 44200\nTP1: 48200 (100%)")
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "needs_review": True,
              "unread_numbers": ["45400"],
              "raw_text_sha256": raw_text_sha256(text),
              "final_reading": {**READING, "entry_kind": "LIMIT"}}
    out = adapter.authoritative_record(record, text)
    assert ("UNREAD_ENTRY_LEVEL", "entry") in out["structured_review"]["path_issues"]
    assert out["needs_review"] is True and out["provisional"] is False
    assert out["reading"]["entry"] == "46568"  # value kept, never reshaped
    assert "entry_levels" not in out["reading"]
    projection = projection_from_record(out, {}, None)
    assert projection["status"] != "SUCCESS"
    assert projection["reading_needs_review"] is True
    assert projection["reading_provisional"] is False
    # The adapted (non-authoritative) boundary holds the same way: the hold
    # is not provisional-ok, so adapt() does not release it for simulation.
    assert adapter.adapt(record, text) is None
    assert any("45400" in line or "مستوى دخول" in line
               for line in adapter.review_reason_lines(record, text))


def test_reading_declared_ladder_without_levels_still_blocks():
    # The blocker remains when the reading's own contract declares the
    # multi-level plan but does not carry its levels.
    text = "BTCUSDT LONG\nEntry: 46568\nSL: 44200\nTP1: 48200 (100%)"
    review = source_review({"final_reading": {**READING, "entry_kind": "LADDER"}}, text)
    assert ("MULTI_ENTRY", "entry") in review["issues"]


def test_zone_reading_never_reshaped_by_entry_template():
    text = ("BTCUSDT LONG\nEntry 1 - 46568 (50%)\nEntry 2 - 45400 (50%)\n"
            "SL: 44200\nTP1: 48200 (100%)")
    reading = {**READING, "entry_kind": "ZONE", "entry_high": "45400"}
    review = source_review({"final_reading": reading}, text)
    assert review["entry_levels_all"] == [] and review["entry_levels"] == []
    assert ("MULTI_ENTRY", "entry") not in review["issues"]
    # Both zone bounds are carried (entry + entry_high): no unread hold.
    assert review["entry_evidence_unread"] is False
    assert ("UNREAD_ENTRY_LEVEL", "entry") not in review["issues"]


def test_routing_never_reasks_for_template_market():
    # Complete reading contract, market absent, text declares Spot: the loop
    # breaks on the reading contract alone -- no template market_carried.
    text = "BTCUSDT LONG Spot\nEntry: 46568\nSL: 44200\nTP1: 48200"
    calls = []

    async def ai_call(_text):
        calls.append(1)
        return {"status": "success", "data": {
            "asset": "BTCUSDT", "side": "LONG", "entry": 46568,
            "stop_loss": 44200, "targets": [{"price": 48200}]}}

    decision, unread = asyncio.run(route_text_ai_first_verified(NO_LOCAL, text, ai_call))
    assert len(calls) == 1
    assert decision.outcome == "AI_PARSED" and unread == []
    assert decision.data.get("market") in (None, "")
