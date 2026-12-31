"""Architecture acceptance tests (blueprint 2026-12-30, section 6.5 + phase gate).

Independent of the phase-1 implementation files: these tests pin the
governing reference behaviour every migration phase must reproduce exactly
(financial correctness), plus bounded in-memory checks only: re-reading a
serialized effect ledger three times in this process, isolation
(market/symbol scope), and the deterministic reducer alone over 2000
rounds. Explicit limits: the three in-memory re-reads do not prove a
process kill, a restart, or durable checkpoints, and the 2000-round timing
measures the reducer only, not system throughput or capacity. Durable
continuity and performance claims belong to the phase implementations and
their live proofs. They exercise the existing deterministic engine only;
no lifecycle rule is changed here.
"""
import time
from dataclasses import replace
from decimal import Decimal

from capitalguard.domain.entry_plan import (
    EntryPlan,
    EntryPlanEffect as Effect,
    ordered_entry_plan,
)
from capitalguard.domain.scalar_crossing import ScalarCrossing

D = Decimal

ZONE = EntryPlan.from_terms([{"price": "48600", "price_to": "48200"}])
WEIGHTED = EntryPlan.from_terms(
    [{"price": "48600", "weight": "60"}, {"price": "48200", "weight": "40"}]
)
WEIGHTED_WEB = EntryPlan.from_terms(
    [{"price": "1530", "weight": "60"}, {"price": "1525", "weight": "40"}]
)


def fill(pos, leg, price):
    return Effect(f"fill-{leg}-{pos}", pos, "FILL", D(price), leg=leg)


def target(pos, number, price, share):
    return Effect(f"tp{number}-{pos}", pos, "TARGET", D(price),
                  target=number, close_share=D(share))


def stop(pos, price, **kw):
    return Effect(f"stop-{pos}", pos, "STOP", D(price), **kw)


# --- Financial correctness: fixed reference set (blueprint 4.1 / 6.5) ---

def test_zone_fills_100pct_at_first_touched_edge_only():
    state = ordered_entry_plan(ZONE, (fill(1, 0, "48600"),))
    assert state.funded_share == 100 and state.entry_basis == D("48600")
    # Passing the far edge afterwards is not a second fill or an average.
    assert ordered_entry_plan(
        ZONE, (fill(1, 0, "48600"), fill(2, 0, "48200"))) is None
    # A midpoint fill is never invented.
    assert ordered_entry_plan(ZONE, (fill(1, 0, "48400"),)) is None


def test_zone_untouched_produces_no_fill():
    state = ordered_entry_plan(ZONE, ())
    assert state.funded_share == 0 and state.fills == () and state.exits == ()


def test_weighted_funded_unfunded_declared_and_basis():
    first = ordered_entry_plan(WEIGHTED, (fill(1, 0, "48600"),))
    assert first.funded_share == 60  # 40% unfunded stays declared, not normalized
    full = ordered_entry_plan(
        WEIGHTED, (fill(1, 0, "48600"), fill(2, 1, "48200")))
    assert full.funded_share == 100 and full.entry_basis == D("48440")
    web = ordered_entry_plan(
        WEIGHTED_WEB, (fill(1, 0, "1530"), fill(2, 1, "1525")))
    assert web.entry_basis == D("1528")


def test_weighted_reference_result_exact():
    state = ordered_entry_plan(WEIGHTED, (
        fill(1, 0, "48600"), fill(2, 1, "48200"),
        target(3, 1, "49400", "50"), target(4, 2, "49900", "50")))
    assert state.closed_share == 100 and state.cancelled == ()
    result = state.planned_return_pct(WEIGHTED, "LONG")
    assert result.quantize(D("0.0001")) == D("2.4996")


def test_stop_below_second_leg_fills_it_first_then_closes_full():
    # Continuous market: reaching 47800 crosses 48200 first (blueprint 4.1).
    assert ordered_entry_plan(
        WEIGHTED, (fill(1, 0, "48600"), stop(2, "47800"))) is None
    state = ordered_entry_plan(WEIGHTED, (
        fill(1, 0, "48600"), fill(2, 1, "48200"), stop(3, "47800")))
    assert state.funded_share == 100 and state.cancelled == ()
    assert state.exits == ((D("47800"), D(100)),)  # written stop governs
    assert state.planned_return_pct(WEIGHTED, "LONG").quantize(
        D("0.0001")) == D("-1.3196")


def test_target_before_second_leg_cancels_it_funded_only():
    state = ordered_entry_plan(WEIGHTED, (
        fill(1, 0, "48600"), target(2, 1, "49400", "50"),
        stop(3, "47800")))
    assert state.cancelled == (1,) and state.funded_share == 60
    assert state.planned_return_pct(WEIGHTED, "LONG") == 0


def test_gap_over_second_leg_and_stop_needs_proof_not_invention():
    # Unproven order stays pending (None), never an invented result.
    assert ordered_entry_plan(
        WEIGHTED, (fill(1, 0, "48600"), stop(2, "47800"))) is None
    proven = ordered_entry_plan(WEIGHTED, (
        fill(1, 0, "48600"),
        stop(2, "47800", unfilled_at_stop=(1,),
             stop_exception="ORDERED_GAP")))
    assert proven.funded_share == 60 and proven.cancelled == (1,)


def test_multi_target_shares_close_declared_only_denominator_fixed():
    plan = EntryPlan.from_terms([{"price": "100"}])
    state = ordered_entry_plan(plan, (
        fill(1, 0, "100"), target(2, 1, "110", "50")))
    assert state.closed_share == 50 and state.remaining_planned_share == 50
    # Over-closing beyond the funded quantity is rejected whole.
    assert ordered_entry_plan(plan, (
        fill(1, 0, "100"), target(2, 1, "110", "50"),
        target(3, 2, "120", "60"))) is None


def test_jump_over_two_targets_records_crossing_order():
    plan = EntryPlan.from_terms([{"price": "100"}])
    state = ordered_entry_plan(plan, (
        fill(1, 0, "100"), target(2, 1, "110", "50"),
        target(3, 2, "120", "50")))
    assert [price for price, _ in state.exits] == [D("110"), D("120")]
    # Same effects out of venue order are not a valid ledger prefix.
    assert ordered_entry_plan(plan, (
        fill(1, 0, "100"), target(3, 2, "120", "50"),
        target(2, 1, "110", "50"))) is None


def test_stop_jump_then_return_closes_at_written_stop():
    plan = EntryPlan.from_terms([{"price": "100"}])
    state = ordered_entry_plan(plan, (fill(1, 0, "100"), stop(2, "90")))
    assert state.exits == ((D("90"), D(100)),)
    assert state.planned_return_pct(plan, "LONG") == D("-10")


def test_short_reference_result():
    plan = EntryPlan.from_terms([{"price": "100"}])
    state = ordered_entry_plan(plan, (
        fill(1, 0, "100"), target(2, 1, "90", "100")))
    assert state.planned_return_pct(plan, "SHORT") == D("10")


# --- Bounded in-memory re-read only: not process kill or durable checkpoints ---

REFERENCE_EFFECTS = (
    fill(1, 0, "48600"), fill(2, 1, "48200"),
    target(3, 1, "49400", "50"), target(4, 2, "49900", "50"),
)


def test_in_memory_serialized_ledger_reread_three_times_reproduces_state():
    before = ordered_entry_plan(WEIGHTED, REFERENCE_EFFECTS)
    records = [effect.as_record() for effect in REFERENCE_EFFECTS]
    # Three in-memory re-reads only; no process is killed or restarted here.
    for _ in range(3):
        restored = tuple(Effect.from_record(r) for r in records)
        assert ordered_entry_plan(WEIGHTED, restored) == before


def test_exact_retry_is_idempotent_no_second_financial_effect():
    once = ordered_entry_plan(WEIGHTED, REFERENCE_EFFECTS)
    retried = ordered_entry_plan(
        WEIGHTED, REFERENCE_EFFECTS + REFERENCE_EFFECTS)
    assert retried == once
    assert retried.planned_return_pct(WEIGHTED, "LONG") == \
        once.planned_return_pct(WEIGHTED, "LONG")


def test_changed_repeat_rejects_whole_prefix():
    changed = replace(REFERENCE_EFFECTS[0], price=D("48200"))
    assert ordered_entry_plan(
        WEIGHTED, (changed,) + REFERENCE_EFFECTS[1:]) is None


# --- Isolation: market/symbol scope never crosses ---

def test_crossing_evidence_bound_to_its_own_market():
    payload = {"scalar_source_market": "Spot", "venue_ts": 1_700_000_000_000,
               "agg_id": 42, "replay": True}
    # A Spot print cannot prove a Futures crossing, and vice versa.
    assert ScalarCrossing.from_stream_point(
        payload, "Futures", "BTCUSDT", D("100"), D("100"), D("100")) is None
    spot = ScalarCrossing.from_stream_point(
        payload, "Spot", "BTCUSDT", D("100"), D("100"), D("100"))
    assert spot.record()["market"] == "Spot"
    assert spot.record()["source"] == "ORDERED_REPLAY_AGGTRADE"


def test_degraded_scope_is_per_symbol():
    from capitalguard.application.services.alert_service import AlertService

    service = AlertService.__new__(AlertService)
    service._degraded_symbols = {"BTCUSDT"}
    service._symbol_queues = {}
    assert service.degraded_symbols() == ["BTCUSDT"]
    assert "ETHUSDT" not in service.degraded_symbols()


# --- Reducer-only timing: not system throughput or capacity ---

def test_reducer_only_2000_rounds_timing_bound():
    rounds = 2000
    started = time.perf_counter()
    for _ in range(rounds):
        state = ordered_entry_plan(WEIGHTED, REFERENCE_EFFECTS)
        assert state.planned_return_pct(WEIGHTED, "LONG").quantize(
            D("0.0001")) == D("2.4996")
    elapsed = time.perf_counter() - started
    # Reducer alone, in-process: no I/O, feed, database, or capacity claim.
    assert elapsed < 5.0, f"{rounds} reducer-only rounds took {elapsed:.2f}s"
