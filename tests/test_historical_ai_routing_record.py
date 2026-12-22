"""Routing record: JSON-safe, values only, UNRESOLVED fails closed, allocation provenance explicit (phase 1)."""
import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services import historical_ai_routing_record as rec
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))
BARE = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120 70%"
MARK = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 @ 30\nTP2: 120 @ 70"
PLAIN = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110\nTP2: 120"


class Spy:
    def __init__(self, reply):
        self.reply = reply

    async def __call__(self, text):
        return self.reply


def _reply(pcts=(50, 50)):
    return {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": 100, "stop_loss": 90,
            "targets": [{"price": 110, "close_percent": pcts[0]}, {"price": 120, "close_percent": pcts[1]}]}}


def _record(text, reply, model_info=None):
    local = PARSER.evidence(text)
    d = asyncio.run(r.route_text_ai_first(local, text, Spy(reply)))
    return d, rec.build_routing_record(d, raw_text=text, local_data=local.data, model_info=model_info)


def test_record_is_json_serializable_and_carries_no_raw_text():
    d, record = _record(BARE, _reply())
    blob = json.dumps(record)
    assert "Entry: 100" not in blob and "raw_text" not in record["local_reading"]
    assert record["raw_text_sha256"] == rec.raw_text_sha256(BARE)


def test_model_split_is_never_rewritten_from_source_text():
    # Bare "30%"/"70%" in the source are evidence only (owner 2026-12-22
    # 19:52): local code never rewrites the AI reading's split. The model's
    # unverified 50/50 stays as read, unobserved, for the gate to flag/block.
    d, record = _record(BARE, _reply((50, 50)))
    assert d.outcome == r.AI_PARSED
    assert [t["close_percent"] for t in d.data["targets"]] == [50.0, 50.0]
    assert [t["pct_observed"] for t in d.data["targets"]] == [False, False]
    assert record["allocation_provenance"] == [rec.PARSER_DEFAULT, rec.PARSER_DEFAULT]


def test_source_stated_bare_allocation_is_resolved_with_marker_provenance():
    d, record = _record(BARE, _reply((30, 70)))
    assert record["resolution"] == rec.RESOLVED and record["unresolved_reasons"] == []
    assert record["allocation_provenance"] == [rec.SOURCE_MARKER, rec.SOURCE_MARKER]
    assert rec.needs_review(record) is False


def test_at_marker_allocation_read_by_the_model_is_resolved():
    # "@ N" stated splits are read by the model and stand as read; the single record labels them PARSER_DEFAULT
    # (the bare-% rewrite marker does not cover "@ N" — pre-existing labelling, values unaffected).
    d, record = _record(MARK, _reply((30, 70)))
    assert record["resolution"] == rec.RESOLVED
    assert [t["close_percent"] for t in d.data["targets"]] == [30.0, 70.0]
    assert record["allocation_provenance"] == [rec.PARSER_DEFAULT, rec.PARSER_DEFAULT]


def test_model_supplied_split_without_source_percentages_is_labelled_default():
    # No percentages in the source: the model's split stands, labelled PARSER_DEFAULT (not read from the source).
    d, record = _record(PLAIN, _reply((50, 50)))
    assert d.outcome == r.AI_PARSED
    assert record["allocation_provenance"] == [rec.PARSER_DEFAULT, rec.PARSER_DEFAULT]
    assert record["resolution"] == rec.RESOLVED


def test_provider_failure_fallback_is_unresolved_with_failure_class_only():
    local = PARSER.evidence(PLAIN)
    d = asyncio.run(r.route_text_ai_first(local, PLAIN, Spy({"status": "error", "error_code": "provider_unavailable"})))
    record = rec.build_routing_record(d, raw_text=PLAIN, local_data=local.data)
    assert record["resolution"] == rec.UNRESOLVED and record["failure_class"] == "AI_PROVIDER_UNAVAILABLE"
    assert record["unresolved_reasons"] == ["AI_PROVIDER_UNAVAILABLE"]


def test_same_source_guard_detects_a_changed_message():
    d, record = _record(BARE, _reply((30, 70)))
    assert rec.same_source(record, BARE) is True
    assert rec.same_source(record, BARE + " ") is False
    assert rec.same_source({}, BARE) is False


def test_needs_review_fails_closed_on_missing_malformed_or_old_version():
    assert rec.needs_review(None) is True
    assert rec.needs_review({}) is True
    assert rec.needs_review({"version": "old", "resolution": rec.RESOLVED}) is True
    assert rec.needs_review({"version": rec.ROUTING_RECORD_VERSION, "resolution": "RESOLVED "}) is True


def test_model_info_is_recorded_as_given_and_optional():
    d, record = _record(BARE, _reply((30, 70)), model_info={"model": "m1", "provider": "p1", "version": "2"})
    assert record["model_info"] == {"model": "m1", "provider": "p1", "version": "2"}
    d2, record2 = _record(BARE, _reply((30, 70)))
    assert record2["model_info"] is None


def test_final_remainder_of_a_source_stated_split_is_resolved():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 30%\nTP2: 120"
    d, record = _record(text, _reply((30, 70)))
    assert d.outcome == r.AI_PARSED and record["resolution"] == rec.RESOLVED
    assert [t["close_percent"] for t in d.data["targets"]] == [30.0, 70.0]


def test_repeated_values_matching_the_source_split_are_resolved():
    text = "BTCUSDT LONG\nEntry: 100\nSL: 90\nTP1: 110 50%\nTP2: 120"
    d, record = _record(text, _reply((50, 50)))
    assert d.outcome == r.AI_PARSED and record["resolution"] == rec.RESOLVED


def test_remainder_requires_every_other_allocation_to_be_source_stated():
    prov = rec.allocation_provenance(
        {"targets": [{"price": 1, "close_percent": 0.0, "pct_observed": False}, {"price": 2, "close_percent": 0.0, "pct_observed": False},
                     {"price": 3, "close_percent": 100.0, "pct_observed": False}], "unbound_pct_tokens": [20.0]},
        [{"price": 1, "close_percent": 20.0}, {"price": 2, "close_percent": 30.0}, {"price": 3, "close_percent": 50.0}])
    assert prov == [rec.SOURCE_BARE_TOKEN, rec.MODEL_INFERRED, rec.MODEL_INFERRED]


def test_plain_drops_raw_message_text_at_any_depth():
    assert rec._plain({"a": {"raw_text": "secret", "b": [{"raw_text": "x", "c": 1}]}}) == {"a": {"b": [{"c": 1}]}}


def _manual(outcome, conflicts=(), failure=None):
    targets = [{"price": Decimal("110"), "close_percent": 30.0}, {"price": Decimal("120"), "close_percent": 70.0}]
    return r.RoutingDecision(outcome, True, "PARSED", "x", {"asset": "A", "side": "LONG", "entry": Decimal("100"),
                             "stop_loss": Decimal("90"), "targets": targets}, failure, conflicts=tuple(conflicts))


def test_conflicts_alone_make_a_record_unresolved_even_with_a_clean_looking_outcome():
    local = PARSER.evidence(MARK).data
    record = rec.build_routing_record(_manual(r.AI_PARSED, conflicts=("entry",)), raw_text=MARK, local_data=local)
    assert record["resolution"] == rec.UNRESOLVED


def test_remainder_must_sum_to_exactly_100():
    prov = rec.allocation_provenance(
        {"targets": [{"price": 1, "close_percent": 0.0, "pct_observed": False}, {"price": 2, "close_percent": 0.0, "pct_observed": False},
                     {"price": 3, "close_percent": 100.0, "pct_observed": False}], "unbound_pct_tokens": [20.0, 30.0]},
        [{"price": 1, "close_percent": 20.0}, {"price": 2, "close_percent": 30.0}, {"price": 3, "close_percent": 40.0}])
    assert prov == [rec.SOURCE_BARE_TOKEN, rec.SOURCE_BARE_TOKEN, rec.MODEL_INFERRED]


