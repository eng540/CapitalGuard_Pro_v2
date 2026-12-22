"""Stage-1 data contract (owner decisions 2026-12-22 19:37 Aden).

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
def test_decorated_slash_each_forms_bind_share_to_its_target(text):
    review = source_review(reading(), text)
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "COMPLETE" and review["path_issues"] == []
    assert [(t["n"], t["share_pct"], t["share_source"]) for t in shares["targets"]] == [
        (1, "50", "STATED"), (2, "50", "STATED")]


def test_risk_percent_is_never_a_target_share():
    review = source_review(reading(), "TP1 46400\nTP2 47300\nRisk 2%\nالمخاطرة 1%")
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "UNKNOWN"
    assert all(t["share_pct"] is None for t in shares["targets"])  # unknown is null, never 0


def test_partial_shares_stay_as_written_with_declared_remainder():
    review = source_review(reading(), "TP1 46400 (50%)\nTP2 47300 (30%)")
    shares = review["data_contract"]["shares"]
    assert shares["status"] == "PARTIAL_DECLARED" and shares["total_pct"] == "80"
    assert shares["unallocated_pct"] == "20" and shares["residual_pct"] == "20"
    assert review["path_issues"] == [] and review["money_issues"] == []


def test_over_and_conflicting_shares_block_money_not_path():
    over = source_review(reading(), "TP1 46400 (60%)\nTP2 47300 (60%)")
    assert over["data_contract"]["shares"]["status"] == "OVER_100"
    assert over["path_issues"] == [] and over["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
    conflict = source_review(reading(), "TP1 46400 (50%)\nTP1 47300 (50%)")
    assert conflict["data_contract"]["shares"]["status"] == "CONFLICTING"
    assert conflict["path_issues"] == []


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
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "targets": [{"price": "46400"}, {"price": "47300"}]}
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


def test_real_path_three_entry_levels_without_weights(db_session):
    text = ("BTCUSDT LONG Futures\nEntry 1 - 45523\nEntry 2 - 44800\nEntry 3 - 44500\n"
            "Stop Loss: 44200\nTP1: 46400 (50%)\nTP2: 47300 (50%)")
    final = {"asset": "BTCUSDT", "side": "LONG", "entry": "45523", "stop_loss": "44200",
             "market": "FUTURES", "entry_kind": "LADDER",
             "targets": [{"price": "46400"}, {"price": "47300"}]}
    candles = _candles([(45523, 45600, 45400, 45500), (45500, 45550, 44750, 44900),
                        (44900, 45000, 44450, 44600), (44600, 46500, 44550, 46450)])
    projection, result = _run_path(db_session, text, final, candles)
    assert projection["status"] == "SUCCESS", projection
    item = result["items"][0]
    assert item["status"] in {"REPLAYED", "REPLAY_PARTIAL"}, item  # TP2 still open at window end
    m = item["measurement"]
    assert [leg["filled"] for leg in m["entry_levels"]] == [True, True, True]
    assert m["pnl_pct"] is None and m["pnl_note"] == "ENTRY_WEIGHTS_UNRESOLVED"
    assert m["estimated_first_level_r"]["official"] is False


def test_authoritative_partial_shares_provisional_path_not_review_blocked():
    text = "BTCUSDT LONG Futures\nEntry: 45523\nStop Loss: 44200\nTP1: 46400 (60%)\nTP2: 47300 (60%)"
    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(text),
              "final_reading": {"asset": "BTCUSDT", "side": "LONG", "entry": "45523",
                                "stop_loss": "44200", "market": "FUTURES",
                                "targets": [{"price": "46400"}, {"price": "47300"}]}}
    out = authoritative_record(record, text)
    assert out["needs_review"] is False and out["provisional"] is True
    assert [t["pct"] for t in out["reading"]["target_levels"]] == ["60", "60"]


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
