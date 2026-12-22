"""Stage-1 data contract (owner decisions 2026-12-22 19:37 + 19:52 Aden).

19:52: local interpreters are cancelled as reading decision-makers. Raw-text
evidence only flags/blocks; a share/level/weight enters the saved contract
only when the AI reading itself carries it (with evidence) or a documented
human correction does.

Realistic prices: BTCUSDT 45,523.37 and ETHUSDT 1,474.99, Finnhub Binance
quote snapshot 2026-12-22 16:34:10 UTC (19:34 Aden). Levels below sit around
that live market, as real recommendations do.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select

from capitalguard.application.services.historical_ai_first_adapter import authoritative_record
from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.historical_semantic_materialization_service import (
    HistoricalSemanticMaterializationService,
)
from capitalguard.application.services.historical_structured_review import source_review
from capitalguard.application.services.position_returns import INCOMPLETE, position_result
from capitalguard.application.services.replay_measurement import Levels, measure
from capitalguard.domain.data_contract import classify_entry_weights, classify_shares, EntryLevel, TargetLevel
from capitalguard.infrastructure.db.models import HistoricalSignal
from capitalguard.infrastructure.market.historical_ohlcv_provider import MarketCandle
from tests.test_historical_forwarding_auto_progression import FakeProvider, _auto_batch

T = datetime(2026, 12, 22, 16, 34, tzinfo=timezone.utc)
D = Decimal


def ev(kind, minute, price):
    return {"type": kind, "timestamp": T + timedelta(minutes=minute), "price": str(price)}


def reading(targets=(("46400", None), ("47300", None)), **kw):
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
            "market": "FUTURES",
            "targets": [{"price": p, **({"close_percent": s, "pct_observed": True} if s is not None else {})}
                        for p, s in targets]}
    base.update(kw)
    return {"final_reading": base}


# --- evidence binding: decorated / slash / Each / risk percent ---

@pytest.mark.parametrize("text", [
    "🎯 TP1: 46400 (50%)\n✅ TP2: 47300 / 50%",
    "TP1 46400 (50%) / TP2 47300 (50%)",
    "TP1 46400 / TP2 47300 / 50% each",
    "Targets: 46400 / 47300 (50% each)",
    "الهدف 1: 46400 (50%)\nالهدف 2: 47300 (50%)",
    "TP1 46400\nTP2 47300\nلكل هدف 50%",
])
def test_share_lines_absent_from_ai_reading_never_enter_contract(text):
    # The raw lines state 50/50, but the AI reading carries no share: local
    # evidence only flags (money blocked, path runs) and adds no value.
    review = source_review(reading(), text)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "UNKNOWN" and review["path_issues"] == []
    assert review["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
    assert review["share_evidence_unread"] is True
    assert [(t["n"], t["share_pct"], t["share_source"]) for t in shares["targets"]] == [
        (1, None, "UNKNOWN"), (2, None, "UNKNOWN")]


@pytest.mark.parametrize("text", [
    "🎯 TP1: 46400 (50%)\n✅ TP2: 47300 / 50%",
    "TP1 46400 (50%) / TP2 47300 (50%)",
    "TP1 46400 / TP2 47300 / 50% each",
    "Targets: 46400 / 47300 (50% each)",
    "الهدف 1: 46400 (50%)\nالهدف 2: 47300 (50%)",
    "TP1 46400\nTP2 47300\nلكل هدف 50%",
])
def test_ai_carried_shares_bind_to_their_target_with_evidence(text):
    review = source_review(reading(targets=(("46400", "50"), ("47300", "50"))), text)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "COMPLETE" and review["issues"] == []
    assert review["explicit_target_shares_matched"] is True
    assert [(t["n"], t["share_pct"], t["share_source"]) for t in shares["targets"]] == [
        (1, "50", "STATED"), (2, "50", "STATED")]
    assert all(t["evidence"] for t in shares["targets"])


def test_risk_percent_is_never_a_target_share():
    review = source_review(reading(), "TP1 46400\nTP2 47300\nRisk 2%\nالمخاطرة 1%")
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "UNKNOWN"
    assert all(t["share_pct"] is None for t in shares["targets"])  # unknown is null, never 0


def test_partial_shares_stay_as_written_with_declared_remainder():
    text = "TP1 46400 (50%)\nTP2 47300 (30%)"
    absent = source_review(reading(), text)  # stated in raw, absent from AI: flag only
    assert absent["data_contract"]["shares"]["status"] == "UNKNOWN"
    assert [t["share_pct"] for t in absent["data_contract"]["shares"]["targets"]] == [None, None]
    assert absent["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
    review = source_review(reading(targets=(("46400", "50"), ("47300", "30"))), text)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "PARTIAL_DECLARED" and shares["total_pct"] == "80"
    assert shares["unallocated_pct"] == "20" and shares["residual_pct"] == "20"
    assert review["path_issues"] == [] and review["money_issues"] == []


def test_over_and_conflicting_shares_block_money_not_path():
    absent = source_review(reading(), "TP1 46400 (60%)\nTP2 47300 (60%)")
    assert absent["data_contract"]["shares"]["status"] == "UNKNOWN"  # raw 60/60 never enters
    assert [t["share_pct"] for t in absent["data_contract"]["shares"]["targets"]] == [None, None]
    over = source_review(reading(targets=(("46400", "60"), ("47300", "60"))),
                         "TP1 46400 (60%)\nTP2 47300 (60%)")
    assert over["data_contract"]["shares"]["status"] == "OVER_100"
    assert over["path_issues"] == [] and over["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
    conflict = source_review(reading(targets=(("46400", "50"), ("47300", "50"))),
                             "TP1 46400 (50%)\nTP1 47300 (50%)")
    assert conflict["data_contract"]["shares"]["status"] == "CONFLICTING"
    assert conflict["path_issues"] == []
    # AI value disagreeing with its target's evidence: kept, marked, money blocked.
    mismatch = source_review(reading(targets=(("46400", "40"), ("47300", "60"))),
                             "TP1 46400 (50%)\nTP2 47300 (50%)")
    assert [t["share_pct"] for t in mismatch["data_contract"]["shares"]["targets"]] == ["40", "60"]
    assert mismatch["data_contract"]["shares"]["status"] == "CONFLICTING"


# --- measurement semantics ---

BASE = dict(side="LONG", entry=D("45523"), stop=D("44200"), targets=(D("46400"), D("47300")))


def test_partial_declared_measured_realized_only_outside_denominator():
    m = measure(Levels(**BASE, close_pcts=(D("0.5"), D("0.3"))),
                [ev("ACTIVATED", 0, 45523), ev("TP1", 10, 46400), ev("TP2", 20, 47300)])
    assert m["status"] == "CLOSED_TARGETS" and m["pnl_pct"] == "2.13"
    assert m["realized_pct"] == "80.00" and m["residual_pct"] == "20.00" and m["unallocated_pct"] == "20.00"
    c = m["result_contract"]
    assert c["availability"] == "PARTIAL_REALIZED_ONLY" and c["denominator"] == 0 and c["complete"] is False
    assert m["axes"]["lifecycle"] == "CLOSED_TARGETS"
    assert m["axes"]["share_source"]["status"] == "PARTIAL_DECLARED"


def test_absent_shares_equal_scenario_separate_outside_denominator():
    m = measure(Levels(**BASE), [ev("ACTIVATED", 0, 45523), ev("TP1", 10, 46400), ev("TP2", 20, 47300)])
    assert m["pnl_pct"] is None and m["result_contract"]["availability"] == "SHARES_UNKNOWN"
    assert m["result_contract"]["denominator"] == 0
    scenario = m["equal_split_scenario"]
    assert scenario["official"] is False and scenario["denominator"] == 0
    assert scenario["shares_pct"] == ["50.00", "50.00"] and scenario["pnl_pct"] == "2.92"


def test_over_shares_path_and_hits_run_money_blocked():
    m = measure(Levels(**BASE, close_pcts=(D("0.6"), D("0.6"))),
                [ev("ACTIVATED", 0, 45523), ev("TP1", 10, 46400)])
    assert m["status"] == "OPEN" and m["targets"][0]["hit"] is True
    assert m["pnl_pct"] is None and m["pnl_note"] == "SHARES_INVALID"
    assert m["unallocated_pct"] == "-20"  # declared, never hidden or normalized


def test_weighted_entry_three_levels_funded_as_written():
    m = measure(Levels(**BASE, close_pcts=(D("0.5"), D("0.5")),
                       entry_levels=((D("45523"), D("0.4")), (D("44800"), D("0.35")), (D("44500"), D("0.25")))),
                [ev("ACTIVATED", 0, 45523), ev("ENTRY2", 5, 44800), ev("ENTRY3", 8, 44500),
                 ev("TP1", 10, 46400), ev("TP2", 20, 47300)])
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert m["funded_pct"] == "100.00" and m["result_contract"]["denominator"] == 1
    assert m["axes"]["entry_weights"]["status"] == "COMPLETE" and m["axes"]["entry_weights"]["level_count"] == 3


def test_entry_without_weights_activations_recorded_return_unresolved():
    m = measure(Levels(**BASE, close_pcts=(D("0.5"), D("0.5")),
                       entry_levels=((D("45523"), None), (D("44800"), None), (D("44500"), None))),
                [ev("ACTIVATED", 0, 45523), ev("ENTRY2", 5, 44800), ev("ENTRY3", 8, 44500),
                 ev("TP1", 10, 46400)])
    assert m["pnl_pct"] is None and m["r_multiple"] is None
    assert m["pnl_note"] == "ENTRY_WEIGHTS_UNRESOLVED"
    assert m["result_contract"]["availability"] == "ENTRY_WEIGHTS_UNRESOLVED"
    assert m["result_contract"]["denominator"] == 0
    assert [a["n"] for a in m["activations"]] == [1, 2, 3]
    est = m["estimated_first_level_r"]
    assert est["official"] is False and est["denominator"] == 0 and est["value"] == "0.33"
    assert m["residual_pct"] is None and m["unallocated_pct"] is None  # unknown, not zero


def test_target_before_entry_ignored_and_stop_before_entry_invalidates():
    m = measure(Levels(**BASE, close_pcts=(D("0.5"), D("0.5"))),
                [ev("TP1", -5, 46400), ev("ACTIVATED", 0, 45523), ev("TP2", 20, 47300)])
    assert m["targets"][0]["hit"] is False and m["targets"][1]["hit"] is True
    assert m["pre_entry_target_events"] == ["TP1"]
    dead = measure(Levels(**BASE, close_pcts=(D("0.5"), D("0.5"))),
                   [ev("SL", -5, 44200), ev("ACTIVATED", 0, 45523), ev("TP1", 10, 46400)])
    assert dead["status"] == "INVALIDATED_PRE_ENTRY" and dead["result_contract"]["denominator"] == 0


def test_stop_wrong_side_never_yields_positive_r():
    m = measure(Levels("LONG", D("45523"), D("46400"), (D("47300"),), (D("1"),)),
                [ev("ACTIVATED", 0, 45523), ev("TP1", 10, 47300)])
    assert m["r_multiple"] is None and m["planned_rr"] is None and m["pnl_note"] == "NO_RISK_BASIS"


def test_f19_incomplete_exits_outside_denominator_last_exit_labeled():
    res = position_result(D("45523"), "LONG", [{"price": "46400", "pct": "50"}])
    assert res["basis"] == INCOMPLETE and res["weighted_price_return_pct"] is None
    assert res["denominator_eligible"] is False and res["last_exit_basis"] == "LAST_EXIT_ONLY"
    assert res["last_exit_price_return_pct"] is not None and res["closed_pct"] == D("50")


def test_classify_axes_directly():
    assert classify_shares([TargetLevel(1, D("46400")), TargetLevel(2, D("47300"))])["status"] == "UNKNOWN"
    axis = classify_entry_weights([EntryLevel(i, D(p), None) for i, p in enumerate(
        ("45523", "44800", "44500", "44300"), 1)])
    assert axis["status"] == "UNKNOWN" and axis["level_count"] == 4 and axis["return_unresolved"] is True


# --- real path: text evidence -> authoritative record -> projection -> materialize -> replay -> measure ---

def _candles(rows):
    return [MarketCandle(asset="BTCUSDT", market="Futures", open_time=T + timedelta(minutes=i),
                         open=o, high=h, low=lo, close=c, volume=1, data_source="FAKE")
            for i, (o, h, lo, c) in enumerate(rows)]


def _run_path(db_session, text, final_reading, candles):
    batch, receipt, revision, _projection = _auto_batch(db_session, raw_text=text, source_time=T)
    record = {"mode": "AI_FIRST", "final_reading": final_reading,
              "raw_text_sha256": raw_text_sha256(text)}
    receipt.metadata_json = {**(receipt.metadata_json or {}), "intake_mode": "DIRECT_AUTO",
                             "ai_routing": record}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id)
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=T + timedelta(minutes=30),
        limit=100, provider=FakeProvider(candles))
    return projection, result


def test_real_path_partial_shares_replay_and_measure(db_session):
    text = ("BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\n"
            "🎯 TP1: 46400 (50%)\n✅ TP2: 47300 (30%)")
    # AI reading itself carries the observed shares: they travel as written.
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES",
             "targets": [{"price": "46400", "close_percent": 50, "pct_observed": True},
                         {"price": "47300", "close_percent": 30, "pct_observed": True}]}
    candles = _candles([(45523, 45600, 45400, 45550), (45550, 46500, 45500, 46450),
                        (46450, 47400, 46400, 47350)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] == "SUCCESS"
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert [t["close_percent"] for t in signal.targets] == [50.0, 30.0]  # as written, no normalization
    m = item["measurement"]
    assert m["shares_axis"]["status"] == "PARTIAL_DECLARED"
    assert m["residual_pct"] == "20.00" and m["result_contract"]["denominator"] == 0


def test_real_path_share_lines_absent_from_ai_never_saved(db_session):
    # Same share lines, AI reading without shares: path runs, money blocked,
    # and the saved signal carries null shares — local extraction adds none.
    text = ("BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\n"
            "🎯 TP1: 46400 (50%)\n✅ TP2: 47300 (30%)")
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "targets": [{"price": "46400"}, {"price": "47300"}]}
    candles = _candles([(45523, 45600, 45400, 45550), (45550, 46500, 45500, 46450),
                        (46450, 47400, 46400, 47350)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] == "SUCCESS"
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert [t["close_percent"] for t in signal.targets] == [None, None]
    m = item["measurement"]
    assert m["pnl_pct"] is None and m["result_contract"]["denominator"] == 0


def test_real_path_unknown_shares_stay_null_and_scenario_separate(db_session):
    text = "BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\nTP1: 46400\nTP2: 47300\nRisk 2%"
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "targets": [{"price": "46400"}, {"price": "47300"}]}
    candles = _candles([(45523, 45600, 45400, 45550), (45550, 46500, 45500, 46450),
                        (46450, 47400, 46400, 47350)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] == "SUCCESS"
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert [t["close_percent"] for t in signal.targets] == [None, None]  # null, never 0, no equal split stored
    m = item["measurement"]
    assert m["pnl_pct"] is None and m["equal_split_scenario"]["official"] is False
    assert m["result_contract"]["denominator"] == 0


def test_real_path_three_entry_levels_absent_from_ai_never_saved(db_session):
    # Raw text states three levels; the AI reading carries only the scalar
    # entry. Local evidence blocks (MULTI_ENTRY) and adds no level/weight:
    # nothing is saved or simulated on the first level alone.
    text = ("BTCUSDT LONG Futures\nEntry 1 - 45523\nEntry 2 - 44800\nEntry 3 - 44500\n"
            "Stop Loss: 44200\nTP1: 46400 (50%)\nTP2: 47300 (50%)")
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "entry_kind": "LADDER",
             "targets": [{"price": "46400", "close_percent": 50, "pct_observed": True},
                         {"price": "47300", "close_percent": 50, "pct_observed": True}]}
    candles = _candles([(45523, 45600, 45400, 45500), (45500, 45550, 44750, 44900),
                        (44900, 45000, 44450, 44600), (44600, 46500, 44550, 46450)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] != "SUCCESS", projection
    review = projection["structured_review"]
    assert ("MULTI_ENTRY", "entry") in review["path_issues"]
    assert review["entry_evidence_unread"] is True
    assert review["entry_levels"] == [] and review["entry_levels_all"] == []
    assert review["entry_legs"] == []
    assert "entry_levels" not in (projection.get("canonical") or {})
    assert result["items"][0]["status"] not in {"REPLAYED", "REPLAY_PARTIAL"}
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []


def test_real_path_three_entry_levels_carried_by_ai_without_weights(db_session):
    # The AI reading itself carries all three levels (no weights): the path
    # runs per level and the aggregate return stays unresolved. Raw weights
    # are absent here; stated raw weights would likewise never be copied in.
    text = ("BTCUSDT LONG Futures\nEntry 1 - 45523\nEntry 2 - 44800\nEntry 3 - 44500\n"
            "Stop Loss: 44200\nTP1: 46400 (50%)\nTP2: 47300 (50%)")
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "entry_kind": "LADDER",
             "entry_levels": [{"price": "45523"}, {"price": "44800"}, {"price": "44500"}],
             "targets": [{"price": "46400", "close_percent": 50, "pct_observed": True},
                         {"price": "47300", "close_percent": 50, "pct_observed": True}]}
    candles = _candles([(45523, 45600, 45400, 45500), (45500, 45550, 44750, 44900),
                        (44900, 45000, 44450, 44600), (44600, 46500, 44550, 46450)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] == "SUCCESS", projection
    item = result["items"][0]
    assert item["status"] in {"REPLAYED", "REPLAY_PARTIAL"}, item  # TP2 still open at window end
    m = item["measurement"]
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert [leg["weight_pct"] for leg in m["entry_levels"]] == [None, None, None]
    assert m["pnl_pct"] is None and m["pnl_note"] == "ENTRY_WEIGHTS_UNRESOLVED"
    assert m["estimated_first_level_r"]["official"] is False


def test_raw_weights_absent_from_ai_never_enter_contract():
    text = ("Entry 1 - 45523 (40%)\nEntry 2 - 44800 (35%)\nEntry 3 - 44500 (25%)\n"
            "TP1: 46400 (50%)\nTP2: 47300 (50%)")
    rec = reading(targets=(("46400", "50"), ("47300", "50")), entry_kind="LADDER",
                  entry_levels=[{"price": "45523"}, {"price": "44800"}, {"price": "44500"}])
    review = source_review(rec, text)
    assert review["entry_levels"] == []  # no weighted contract from raw weights
    assert review["entry_levels_all"] == [
        {"price": "45523", "weight_pct": None}, {"price": "44800", "weight_pct": None},
        {"price": "44500", "weight_pct": None}]
    assert review["money_issues"] == [("ENTRY_WEIGHTS_UNRESOLVED", "entry")]
    assert review["data_contract"]["entry_weights"]["status"] == "UNKNOWN"


def test_documented_human_correction_values_enter_contract():
    text = "Entry 1 - 45523\nEntry 2 - 44800\nTP1: 46400\nTP2: 47300"
    rec = {"mode": "CORRECTED_DRAFT", "reading_source": "user_corrected",
           "final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": "45523",
                             "stop_loss": "44200", "market": "FUTURES", "entry_kind": "LADDER",
                             "entry_levels": [{"price": "45523", "weight_pct": "60"},
                                              {"price": "44800", "weight_pct": "40"}],
                             "targets": [{"price": "46400", "close_percent": 50},
                                         {"price": "47300", "close_percent": 50}]}}
    review = source_review(rec, text)
    assert review["issues"] == []
    assert review["entry_levels"] == [{"price": "45523", "weight_pct": "60"},
                                      {"price": "44800", "weight_pct": "40"}]
    assert [t["share_source"] for t in review["data_contract"]["shares"]["targets"]] == [
        "USER_CORRECTED", "USER_CORRECTED"]


def test_authoritative_shares_absent_from_ai_flagged_never_filled():
    text = "BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\nTP1: 46400 (60%)\nTP2: 47300 (60%)"
    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(text),
              "final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": "45523",
                                "stop_loss": "44200", "market": "FUTURES",
                                "targets": [{"price": "46400"}, {"price": "47300"}]}}
    out = authoritative_record(record, text)
    assert out["needs_review"] is False and out["provisional"] is True  # money-only flag, path runs
    assert [t["pct"] for t in out["reading"]["target_levels"]] == [None, None]  # raw 60/60 never enters
    record["final_reading"]["targets"] = [
        {"price": "46400", "close_percent": 60, "pct_observed": True},
        {"price": "47300", "close_percent": 60, "pct_observed": True}]
    carried = authoritative_record(record, text)
    assert carried["needs_review"] is False and carried["provisional"] is True
    assert [t["pct"] for t in carried["reading"]["target_levels"]] == ["60", "60"]


def test_local_fallback_frozen_never_a_reading_decision():
    # Owner 2026-12-22 19:52: AI alone interprets/reads; local fallback frozen as decision,
    # provenance tag only, waits for AI or documented human correction.
    from capitalguard.application.services.historical_ai_first_adapter import authoritative_record, blockers
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    text = "BTCUSDT LONG FUTURES\nEntry: 45523\nStop Loss: 44200\nTP1: 46400 (50%)\nTP2: 47300 (50%)"
    record = {"mode": "LOCAL_FALLBACK", "raw_text_sha256": raw_text_sha256(text),
              "final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": 45523, "stop_loss": 44200,
                                "market": "FUTURES",
                                "targets": [{"price": 46400, "close_percent": 50, "pct_observed": True},
                                            {"price": 47300, "close_percent": 50, "pct_observed": True}]}}
    assert blockers(record, text) == [("NOT_AI_FIRST", "record")]
    rec = authoritative_record(record, text)
    assert rec["reading_source"] == "local_fallback"  # historical reader version tag, record unchanged
    assert rec["needs_review"] is True
    assert ("AI_READING_UNAVAILABLE", "reading") in rec["structured_review"]["path_issues"]
    assert [t["pct"] for t in rec["reading"]["target_levels"]] == [None, None]  # local values never enter


# --- routing path: _mark_stated_splits marks/blocks only, never fills ---

def _route(text, targets):
    import asyncio
    from unittest.mock import AsyncMock
    from capitalguard.application.services.historical_ai_routing import NO_LOCAL, route_text_ai_first
    reply = {"status": "success", "data": {
        "asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
        "market": "FUTURES", "targets": targets}}
    return asyncio.run(route_text_ai_first(NO_LOCAL, text, AsyncMock(return_value=reply)))


_ROUTE_TEXT = ("BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\n"
               "🎯 TP1: 46400 (50%)\n✅ TP2: 47300 (50%)")


def test_route_printed_shares_absent_from_ai_stay_null_and_flagged():
    # Raw text prints 50/50; the AI reading carries no share (and, in the
    # second form, only the parser default). Local code copies nothing in.
    for targets in ([{"price": "46400"}, {"price": "47300"}],
                    [{"price": "46400", "close_percent": 0},
                     {"price": "47300", "close_percent": 100}]):
        decision = _route(_ROUTE_TEXT, targets)
        assert decision.outcome == "AI_PARSED"
        assert [t["close_percent"] for t in decision.data["targets"]] == [None, None]
        assert [t["pct_observed"] for t in decision.data["targets"]] == [False, False]
        record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(_ROUTE_TEXT),
                  "final_reading": decision.data}
        review = source_review(record, _ROUTE_TEXT)
        assert review["share_evidence_unread"] is True  # local evidence flags only
        assert review["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
        assert review["path_issues"] == []
        shares = review["data_contract"]["shares"]
        assert shares["status"] == "UNKNOWN"
        assert [t["share_pct"] for t in shares["targets"]] == [None, None]
    # The absent shares yield only the separate equal-split scenario.
    m = measure(Levels(**BASE, close_pcts=(None, None)),
                [ev("ACTIVATED", 0, 45523), ev("TP1", 10, 46400), ev("TP2", 20, 47300)])
    assert m["pnl_pct"] is None and m["result_contract"]["denominator"] == 0
    assert m["equal_split_scenario"]["official"] is False
    assert m["equal_split_scenario"]["denominator"] == 0


def test_route_ai_carried_shares_marked_observed_not_filled():
    decision = _route(_ROUTE_TEXT, [{"price": "46400", "close_percent": 50},
                                    {"price": "47300", "close_percent": 50}])
    assert [t["close_percent"] for t in decision.data["targets"]] == [50.0, 50.0]
    assert [t["pct_observed"] for t in decision.data["targets"]] == [True, True]
    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(_ROUTE_TEXT),
              "final_reading": decision.data}
    review = source_review(record, _ROUTE_TEXT)
    assert review["issues"] == [] and review["data_contract"]["shares"]["status"] == "COMPLETE"


def test_route_absent_shares_enter_only_via_documented_human_correction():
    decision = _route(_ROUTE_TEXT, [{"price": "46400"}, {"price": "47300"}])
    assert [t["close_percent"] for t in decision.data["targets"]] == [None, None]
    corrected = {"mode": "CORRECTED_DRAFT", "reading_source": "user_corrected",
                 "raw_text_sha256": raw_text_sha256(_ROUTE_TEXT),
                 "final_reading": {**decision.data, "targets": [
                     {"price": "46400", "close_percent": 50},
                     {"price": "47300", "close_percent": 50}]}}
    review = source_review(corrected, _ROUTE_TEXT)
    assert review["issues"] == []
    assert [t["share_source"] for t in review["data_contract"]["shares"]["targets"]] == [
        "USER_CORRECTED", "USER_CORRECTED"]
    assert [t["share_pct"] for t in review["data_contract"]["shares"]["targets"]] == ["50", "50"]


# --- reviewer blockers on 9f77fd64: AI levels reach G5/G6; weight conflict reaches measurement ---

_LEVELS_TEXT = ("BTCUSDT LONG Futures\nEntry 1 - 45523 (40%)\nEntry 2 - 44800 (35%)\n"
                "Entry 3 - 44500 (25%)\nStop Loss: 44200\nTP1: 46400 (50%)\nTP2: 47300 (50%)")
_LEVELS_CANDLES = [(45523, 45600, 45400, 45500), (45500, 45550, 44750, 44900),
                   (44900, 45000, 44450, 44600), (44600, 46500, 44550, 46450),
                   (46450, 47400, 46400, 47350)]
_AI_LEVELS = [{"price": "45523", "weight_pct": "40"}, {"price": "44800", "weight_pct": "35"},
              {"price": "44500", "weight_pct": "25"}]


def _run_record_path(db_session, text, record, candles):
    batch, receipt, revision, _projection = _auto_batch(db_session, raw_text=text, source_time=T)
    receipt.metadata_json = {**(receipt.metadata_json or {}), "intake_mode": "DIRECT_AUTO",
                             "ai_routing": record}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id)
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=T + timedelta(minutes=30),
        limit=100, provider=FakeProvider(candles))
    return projection, result


def test_ai_reader_reply_three_levels_weights_saved_through_g5_g6(db_session):
    # Starts at the AI reader reply itself: three levels + weights must
    # survive routing, the saved record, G5 provenance and G6 measurement.
    import asyncio
    from unittest.mock import AsyncMock
    from capitalguard.application.services.historical_ai_routing import NO_LOCAL, route_text_ai_first_verified
    from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
    reply = {"status": "success", "data": {
        "asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
        "market": "FUTURES", "entry_kind": "LADDER", "entry_levels": _AI_LEVELS,
        "targets": [{"price": "46400", "close_percent": 50},
                    {"price": "47300", "close_percent": 50}]}}
    decision, unread = asyncio.run(route_text_ai_first_verified(
        NO_LOCAL, _LEVELS_TEXT, AsyncMock(return_value=reply)))
    assert decision.outcome == "AI_PARSED" and unread == []
    assert [(str(lv["price"]), str(lv["weight_pct"])) for lv in decision.data["entry_levels"]] == [
        ("45523", "40"), ("44800", "35"), ("44500", "25")]
    decision, contract = gate_ai_decision(decision, _LEVELS_TEXT, NO_LOCAL)
    record = live_record(decision, _LEVELS_TEXT, NO_LOCAL, None, contract)
    assert record["final_reading"]["entry_levels"] == _AI_LEVELS  # saved, not dropped
    projection, result = _run_record_path(db_session, _LEVELS_TEXT, record, _candles(_LEVELS_CANDLES))
    assert projection["status"] == "SUCCESS", projection
    assert projection["canonical"]["entry_levels"] == _AI_LEVELS
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalars().one()
    assert bridge.provenance_json["entry_levels"] == _AI_LEVELS  # G5 saved them
    m = item["measurement"]
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]  # G6 activations
    assert [leg["weight_pct"] for leg in m["entry_levels"]] == ["40.00", "35.00", "25.00"]
    assert m["funded_pct"] == "100.00" and m["pnl_pct"] is not None and m["r_multiple"] is not None
    assert m["result_contract"]["denominator"] == 1


def test_ai_service_reader_carries_entry_levels_to_response():
    # The ai-service reader itself: model JSON -> normalized data -> API shape.
    import json as _json
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
    from services.llm_parser import _classify_llm_output
    import main as ai_main
    raw = _json.dumps({"asset": "BTCUSDT", "side": "LONG", "entry": 45523, "stop_loss": 44200,
                       "market": "FUTURES", "entry_kind": "LADDER", "entry_levels": [
                           {"price": 45523, "weight_pct": 40}, {"price": 44800, "weight_pct": 35},
                           {"price": 44500, "weight_pct": None}],
                       "targets": [{"price": 46400, "close_percent": 50},
                                   {"price": 47300, "close_percent": 50}]})
    verdict, data = _classify_llm_output(raw)
    assert verdict == "ok"
    assert [(str(lv["price"]), lv["weight_pct"]) for lv in data["entry_levels"]] == [
        ("45523", 40.0), ("44800", 35.0), ("44500", None)]  # absent weight stays null
    serialized = ai_main._serialize_data_for_response(data)
    assert serialized["entry_levels"] == [
        {"price": "45523", "weight_pct": "40.0"}, {"price": "44800", "weight_pct": "35.0"},
        {"price": "44500", "weight_pct": None}]
    assert ai_main.ParsedDataResponse(**serialized).entry_levels[2].weight_pct is None


def test_single_truth_entries_reach_reading_and_g5_g6(db_session):
    # Single-Truth reader reply: entries (price+pct) must land in
    # reading.entry_levels, and an already-saved record carrying only
    # record.entries must still be consumed by projection/G5/G6.
    import asyncio
    from capitalguard.application.services.historical_single_truth import (
        entry_levels_from_entries, projection_from_record, route_text_single_truth)

    async def call(text, feedback=None):
        return {"message_kind": "SIGNAL", "entry_kind": "LADDER",
                "asset": {"value": "BTCUSDT", "evidence": "BTCUSDT"},
                "side": {"value": "LONG", "source": "STATED", "evidence": "LONG"},
                "entries": [{"price": "45523", "pct": 40, "evidence": "Entry 1 - 45523 (40%)"},
                            {"price": "44800", "pct": 35, "evidence": "Entry 2 - 44800 (35%)"},
                            {"price": "44500", "pct": 25, "evidence": "Entry 3 - 44500 (25%)"}],
                "stop_loss": {"value": "44200", "evidence": "Stop Loss: 44200"},
                "targets": [{"price": "46400", "pct": 50, "evidence": "TP1: 46400 (50%)"},
                            {"price": "47300", "pct": 50, "evidence": "TP2: 47300 (50%)"}],
                "market": {"value": "FUTURES", "evidence": "Futures"},
                "leverage": {"value": None, "evidence": ""}}
    decision, record = asyncio.run(route_text_single_truth(_LEVELS_TEXT, call, max_reasks=0))
    assert decision.outcome == "AI_PARSED", record
    assert record["reading"]["entry_levels"] == _AI_LEVELS
    assert decision.data["entry_levels"] == _AI_LEVELS
    # Already-saved shape: reading without entry_levels, entries only.
    saved = {**record, "reading": {k: v for k, v in record["reading"].items() if k != "entry_levels"}}
    assert entry_levels_from_entries(saved["entries"]) == _AI_LEVELS
    projection = projection_from_record(saved, {}, None)
    assert projection["canonical"]["entry_levels"] == _AI_LEVELS
    proj, result = _run_record_path(db_session, _LEVELS_TEXT, saved, _candles(_LEVELS_CANDLES))
    assert proj["status"] == "SUCCESS", proj
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalars().one()
    assert bridge.provenance_json["entry_levels"] == _AI_LEVELS
    m = item["measurement"]
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert m["pnl_pct"] is not None and m["result_contract"]["denominator"] == 1


def test_entry_weight_conflict_activations_stay_official_money_blocked(db_session):
    # AI weights (50/30/20) conflict with the written weights (40/35/25):
    # structured_review detects it, the flag travels record -> G5 -> G6
    # events -> measurement; price activations stay, official PnL/R are
    # blocked and the result is outside the denominator.
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "entry_kind": "LADDER",
             "entry_levels": [{"price": "45523", "weight_pct": "50"},
                              {"price": "44800", "weight_pct": "30"},
                              {"price": "44500", "weight_pct": "20"}],
             "targets": [{"price": "46400", "close_percent": 50, "pct_observed": True},
                         {"price": "47300", "close_percent": 50, "pct_observed": True}]}
    review = source_review({"final_reading": final}, _LEVELS_TEXT)
    assert review["entry_weights_conflicting"] is True
    assert review["money_issues"] == [("ENTRY_WEIGHTS_INVALID", "entry")]
    assert review["path_issues"] == []
    record = {"mode": "AI_FIRST", "final_reading": final,
              "raw_text_sha256": raw_text_sha256(_LEVELS_TEXT)}
    out = authoritative_record(record, _LEVELS_TEXT)
    assert out["reading"]["entry_weights_conflicting"] is True
    assert out["reading"]["entry_levels"] == final["entry_levels"]  # AI values kept, never replaced
    projection, result = _run_record_path(db_session, _LEVELS_TEXT, record, _candles(_LEVELS_CANDLES))
    assert projection["status"] == "SUCCESS", projection
    assert projection["canonical"]["entry_weights_conflicting"] is True
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    from capitalguard.infrastructure.db.models import (
        HistoricalSignalEvent, HistoricalSignalMaterialization)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalars().one()
    assert bridge.provenance_json["entry_weights_conflicting"] is True
    events = db_session.execute(select(HistoricalSignalEvent)).scalars().all()
    assert [e.event_type for e in events if e.event_type.startswith("ENTRY")] == ["ENTRY2", "ENTRY3"]
    assert any((e.event_data or {}).get("entry_weights_conflicting") for e in events)
    m = item["measurement"]
    assert [a["n"] for a in m["activations"]] == [1, 2, 3]  # price activations stay
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert m["pnl_pct"] is None and m["r_multiple"] is None  # official money blocked
    assert m["pnl_note"] == "ENTRY_WEIGHTS_INVALID"
    assert m["entry_weights_axis"]["status"] == "CONFLICTING"
    assert m["result_contract"]["denominator"] == 0  # outside the denominator
    # Reputation (denominator consumer) sees the same flag via event data.
    from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert HistoricalReputationService._pnl_percent(signal, events) is None


def test_single_truth_entry_weight_conflict_path_runs_money_blocked(db_session):
    # Single-Truth path: prices are proven correct, only the entry weights
    # conflict (AI 50/30/20 vs written 40/35/25). The reader is re-asked;
    # when the conflict remains after the re-reads it is money-only, never a
    # reading failure: simulation/activations run through G5/G6, official
    # PnL/R stay blocked and the result is outside the denominator.
    import asyncio
    from capitalguard.application.services.historical_single_truth import (
        projection_from_record, route_text_single_truth)
    calls = []

    async def call(text, feedback=None):
        calls.append(feedback)
        return {"message_kind": "SIGNAL", "entry_kind": "LADDER",
                "asset": {"value": "BTCUSDT", "evidence": "BTCUSDT"},
                "side": {"value": "LONG", "source": "STATED", "evidence": "LONG"},
                "entries": [{"price": "45523", "pct": 50, "evidence": "Entry 1 - 45523 (40%)"},
                            {"price": "44800", "pct": 30, "evidence": "Entry 2 - 44800 (35%)"},
                            {"price": "44500", "pct": 20, "evidence": "Entry 3 - 44500 (25%)"}],
                "stop_loss": {"value": "44200", "evidence": "Stop Loss: 44200"},
                "targets": [{"price": "46400", "pct": 50, "evidence": "TP1: 46400 (50%)"},
                            {"price": "47300", "pct": 50, "evidence": "TP2: 47300 (50%)"}],
                "market": {"value": "FUTURES", "evidence": "Futures"},
                "leverage": {"value": None, "evidence": ""}}
    decision, record = asyncio.run(route_text_single_truth(_LEVELS_TEXT, call))
    assert len(calls) == 3 and "PCT_NOT_IN_EVIDENCE" in calls[1]  # re-read attempted first
    assert decision.outcome == "AI_PARSED" and decision.parse_status == "PARSED", record
    assert record["needs_review"] is False
    assert record["reading"]["entry_weights_conflicting"] is True
    assert decision.data["entry_weights_conflicting"] is True
    # AI weights kept as read, never replaced by the written ones.
    assert [lv["weight_pct"] for lv in record["reading"]["entry_levels"]] == ["50", "30", "20"]
    projection, result = _run_record_path(db_session, _LEVELS_TEXT, record, _candles(_LEVELS_CANDLES))
    assert projection["status"] == "SUCCESS", projection
    assert projection["canonical"]["entry_weights_conflicting"] is True
    item = result["items"][0]
    assert item["status"] == "REPLAYED", item
    from capitalguard.infrastructure.db.models import (
        HistoricalSignalEvent, HistoricalSignalMaterialization)
    bridge = db_session.execute(select(HistoricalSignalMaterialization)).scalars().one()
    assert bridge.provenance_json["entry_weights_conflicting"] is True
    events = db_session.execute(select(HistoricalSignalEvent)).scalars().all()
    assert [e.event_type for e in events if e.event_type.startswith("ENTRY")] == ["ENTRY2", "ENTRY3"]
    assert any((e.event_data or {}).get("entry_weights_conflicting") for e in events)
    m = item["measurement"]
    assert [a["n"] for a in m["activations"]] == [1, 2, 3]  # price activations stay
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert m["pnl_pct"] is None and m["r_multiple"] is None  # official money blocked
    assert m["pnl_note"] == "ENTRY_WEIGHTS_INVALID"
    assert m["entry_weights_axis"]["status"] == "CONFLICTING"
    assert m["result_contract"]["denominator"] == 0  # outside the denominator
    # Already-saved shape (pre-fix record: needs_review, weight reasons only,
    # no flag on the reading) must not block the path either, and the flag
    # must still reach G5 provenance.
    saved = {**record, "needs_review": True,
             "reading": {k: v for k, v in record["reading"].items()
                         if k != "entry_weights_conflicting"}}
    saved_projection = projection_from_record(saved, {}, None)
    assert saved_projection["status"] == "SUCCESS", saved_projection
    assert saved_projection["canonical"]["entry_weights_conflicting"] is True

    # Faithful weights whose written sum is not 100 (40/35/20) likewise:
    # re-asked, then path-flagged money-only, never a reading failure.
    sum_text = _LEVELS_TEXT.replace("Entry 3 - 44500 (25%)", "Entry 3 - 44500 (20%)")
    sum_calls = []

    async def sum_call(text, feedback=None):
        sum_calls.append(feedback)
        reply = await call(text, feedback)
        for level, pct in zip(reply["entries"], (40, 35, 20)):
            level["pct"] = pct
        reply["entries"][2]["evidence"] = "Entry 3 - 44500 (20%)"
        return reply
    decision2, record2 = asyncio.run(route_text_single_truth(sum_text, sum_call))
    assert len(sum_calls) == 3 and "PCT_SUM" in sum_calls[1]
    assert decision2.parse_status == "PARSED" and record2["needs_review"] is False
    assert record2["reading"]["entry_weights_conflicting"] is True
