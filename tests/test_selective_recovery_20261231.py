"""Selective hierarchical recovery: proof rules per influencer kind,
candle boundaries, gap state machine, capture-before-evaluation.

Final architecture audit 2026-12-31 sections 3, 4.2, 4.4, 8.
"""
from decimal import Decimal

import pytest

from capitalguard.application.services.selective_recovery_service import (
    MarketGapRepository, SelectiveRecoveryService)
from capitalguard.domain.selective_recovery import (
    AbsenceEvidence, AggPrint, Candle, GapCause, GapState, Influencer,
    InfluencerKind as IK, MarketGap, PathKind, PeriodClass,
    RecommendationSnapshot, RecoveryError, UnprovableReason,
    build_proof_plan, classify_candle, merge_print_copies, order_gaps,
    retention_escalation, verify_agg_sequence, verify_candle_set)

SCOPE = ("binance", "futures", "BTCUSDT")
T0 = 1_700_000_000_000
MIN = 60_000


def candle(start=T0, o="100", h="101", l="99", c="100.5", v="10",
           final=True, price_type="TRADE", symbol="BTCUSDT",
           market="futures"):
    return Candle("binance", market, symbol, start, start + MIN,
                  Decimal(o), Decimal(h), Decimal(l), Decimal(c),
                  Decimal(v), final, price_type)


def snap(influencers, path=PathKind.SCALAR, **kw):
    kw.setdefault("start_state_proven", True)
    kw.setdefault("conditions_versioned_throughout", True)
    kw.setdefault("external_events_resolved", True)
    return RecommendationSnapshot("r1", path, tuple(influencers), **kw)


def inf(kind, level=None, **kw):
    return Influencer(kind, "r1",
                      Decimal(level) if level is not None else None, **kw)


def gap(**kw):
    kw.setdefault("start_agg_id", 1000)
    kw.setdefault("end_agg_id_exclusive", 2000)
    kw.setdefault("start_time_ms", T0)
    kw.setdefault("end_time_ms_exclusive", T0 + MIN)
    return MarketGap("binance", "futures", "BTCUSDT",
                     GapCause.ID_JUMP, **kw)


def classify(c, s):
    return classify_candle(c, SCOPE, [s])


# ---------------------------------------------------------- candle proof

@pytest.mark.parametrize("kind,level", [
    (IK.ENTRY_LIMIT, "90"), (IK.ENTRY_STOP_MARKET, "110"),
    (IK.TARGET, "110"), (IK.STOP, "90"), (IK.INVALIDATION, "90"),
    (IK.TARGET_BEFORE_ENTRY, "110"), (IK.BREAKEVEN, "110"),
    (IK.FIXED_EXIT, "90"), (IK.ZONE_EDGE, "90"), (IK.WEIGHTED_LEG, "90"),
])
def test_final_candle_excludes_when_free_of_every_influencer(kind, level):
    v = classify(candle(), snap([inf(kind, level)]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT


@pytest.mark.parametrize("kind", [
    IK.ENTRY_LIMIT, IK.TARGET, IK.STOP, IK.INVALIDATION,
    IK.TARGET_BEFORE_ENTRY, IK.BREAKEVEN, IK.FIXED_EXIT])
def test_single_scalar_influencer_touched_is_candle_proven(kind):
    v = classify(candle(), snap([inf(kind, "100.5")]))
    assert v.classification is PeriodClass.CANDLE_PROVEN
    assert v.touched == (kind.value,)


def test_level_exactly_on_candle_boundary_counts_as_touched():
    for level in ("99", "101"):  # low / high exactly
        v = classify(candle(), snap([inf(IK.TARGET, level)]))
        assert v.classification is PeriodClass.CANDLE_PROVEN
    v = classify(candle(), snap([inf(IK.TARGET, "101.0001")]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT


def test_two_influencers_in_one_candle_order_unproven():
    v = classify(candle(), snap([inf(IK.TARGET, "100.8"),
                                 inf(IK.STOP, "99.2")]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    assert "multiple_influencers_order_unproven" in v.reasons


def test_entry_plus_invalidation_in_one_candle_ambiguous():
    v = classify(candle(), snap([inf(IK.ENTRY_LIMIT, "99.5"),
                                 inf(IK.INVALIDATION, "99.1")]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_weighted_leg_vs_target_order_unproven():
    v = classify(candle(), snap([inf(IK.WEIGHTED_LEG, "99.5"),
                                 inf(IK.TARGET, "100.8")],
                                path=PathKind.PLAN))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_plan_leg_range_touch_does_not_prove_exact_print():
    v = classify(candle(), snap([inf(IK.WEIGHTED_LEG, "100.5")],
                                path=PathKind.PLAN))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    assert "plan_exact_print_unproven_by_candle" in v.reasons


def test_zone_both_edges_in_one_candle_ambiguous():
    v = classify(candle(), snap([inf(IK.ZONE_EDGE, "99.5"),
                                 inf(IK.ZONE_EDGE, "100.5")],
                                path=PathKind.PLAN))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_native_limit_exact_print_unproven_by_candle():
    v = classify(candle(), snap([inf(IK.ENTRY_LIMIT, "100.5")],
                                path=PathKind.NATIVE))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_stop_market_first_price_matters_needs_agg_unless_opened_beyond():
    i = inf(IK.ENTRY_STOP_MARKET, "100.5", price_outcome_matters=True)
    v = classify(candle(), snap([i]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    v = classify(candle(o="102", h="103", l="101.5", c="102.5"), snap([i]))
    assert v.classification is PeriodClass.CANDLE_PROVEN
    assert v.proven_price == Decimal("102")


@pytest.mark.parametrize("kind", [IK.ENTRY_MARKET, IK.MANUAL, IK.CREATION,
                                  IK.EDIT])
def test_administrative_kinds_never_proven_or_excluded_by_candle(kind):
    v = classify(candle(), snap([inf(kind, at_time_ms=T0 + 1000)]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_manual_outside_period_does_not_block_exclusion():
    v = classify(candle(), snap([inf(IK.MANUAL, at_time_ms=T0 - 1000),
                                 inf(IK.TARGET, "110")]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT


def test_expiry_inside_or_on_boundary_needs_agg():
    for at in (T0 + 1000, T0, T0 + MIN):
        v = classify(candle(), snap([inf(IK.EXPIRY, at_time_ms=at),
                                     inf(IK.ENTRY_LIMIT, "90")]))
        assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    v = classify(candle(), snap([inf(IK.EXPIRY, at_time_ms=T0 + 2 * MIN),
                                 inf(IK.ENTRY_LIMIT, "90")]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT


def test_candle_close_condition_proven_by_final_candle_only():
    i = inf(IK.CANDLE_CLOSE, "100", close_op="<=")
    v = classify(candle(c="99.5"), snap([i], path=PathKind.PLAN))
    assert v.classification is PeriodClass.CANDLE_PROVEN
    assert v.proven_price == Decimal("99.5")
    v = classify(candle(c="100.5"), snap([i], path=PathKind.PLAN))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT
    # Close condition plus a stop touched inside: order/price unproven.
    v = classify(candle(c="99.5"),
                 snap([i, inf(IK.STOP, "99.2")], path=PathKind.PLAN))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_trailing_peak_fold_is_state_change_not_exclusion():
    i = inf(IK.TRAILING, trailing_distance="10", trailing_peak="105",
            trailing_stop="95")
    # high 120 candidate stop 110, low 111 > 110: no exit any order.
    v = classify(candle(o="115", h="120", l="111", c="118"), snap([i]))
    assert v.classification is PeriodClass.STATE_FOLD
    assert v.folded_peak == Decimal("120")
    assert v.folded_stop == Decimal("110")


def test_trailing_peak_then_fall_order_unproven():
    i = inf(IK.TRAILING, trailing_distance="10", trailing_peak="105",
            trailing_stop="95")
    v = classify(candle(o="110", h="120", l="100", c="118"), snap([i]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    assert "trailing_peak_vs_fall_order_unproven" in v.reasons


def test_trailing_no_new_peak_and_stop_safe_excludes():
    i = inf(IK.TRAILING, trailing_distance="10", trailing_peak="105",
            trailing_stop="95")
    v = classify(candle(), snap([i]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT


def test_trailing_unknown_start_state_ambiguous():
    i = inf(IK.TRAILING, trailing_distance="10")
    v = classify(candle(), snap([i]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


@pytest.mark.parametrize("c,reason", [
    (candle(final=False), "candle_not_final"),
    (candle(v="0"), "candle_zero_volume_range_unproven"),
    (candle(price_type="MARK"), "candle_price_type_not_governing"),
    (candle(market="spot"), "candle_source_mismatch"),
    (candle(o="105"), "candle_ohlc_inconsistent"),
])
def test_unusable_candle_never_excludes(c, reason):
    v = classify(c, snap([inf(IK.TARGET, "110")]))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    assert reason in v.reasons


@pytest.mark.parametrize("kw", [
    {"start_state_proven": False},
    {"conditions_versioned_throughout": False},
    {"external_events_resolved": False},
])
def test_unproven_preconditions_block_exclusion(kw):
    v = classify(candle(), snap([inf(IK.TARGET, "110")], **kw))
    assert v.classification is PeriodClass.AMBIGUOUS_NEEDS_AGG


def test_after_terminal_period_needs_no_recovery():
    v = classify(candle(), snap([inf(IK.TARGET, "100.5")],
                                terminal_at_ms=T0 - 1))
    assert v.classification is PeriodClass.AFTER_TERMINAL


# -------------------------------------------------------------- proof plan

def test_plan_requests_agg_only_for_ambiguous_periods():
    g = gap(end_time_ms_exclusive=T0 + 3 * MIN)
    candles = [candle(T0),                       # quiet: excluded
               candle(T0 + MIN, h="111"),        # target+stop both hit
               candle(T0 + 2 * MIN)]             # quiet: excluded
    s = snap([inf(IK.TARGET, "110"), inf(IK.STOP, "90")])
    # middle candle low 99 does not hit stop; make both hit:
    candles[1] = candle(T0 + MIN, o="100", h="111", l="89", c="100")
    plan = build_proof_plan(g, candles, [s])
    assert plan.coverage_complete
    assert [p.classification for p in plan.periods] == [
        PeriodClass.EXCLUDED_NO_EFFECT,
        PeriodClass.AMBIGUOUS_NEEDS_AGG,
        PeriodClass.EXCLUDED_NO_EFFECT]
    assert len(plan.capture_tasks) == 1
    task = plan.capture_tasks[0]
    assert (task.start_ms, task.end_ms_exclusive) == (T0 + MIN, T0 + 2 * MIN)
    assert task.needs_context_prints


def test_plan_coverage_hole_and_partial_edges_are_ambiguous():
    g = gap(end_time_ms_exclusive=T0 + 3 * MIN)
    plan = build_proof_plan(g, [candle(T0), candle(T0 + 2 * MIN)],
                            [snap([inf(IK.TARGET, "110")])])
    assert not plan.coverage_complete
    assert plan.needs_agg
    assert any("candle_coverage_hole" in p.reasons for p in plan.periods)
    # Gap boundary cutting a candle: partial edge, never divided.
    g2 = gap(start_time_ms=T0 + 30_000, end_time_ms_exclusive=T0 + MIN)
    plan2 = build_proof_plan(g2, [candle(T0)],
                             [snap([inf(IK.TARGET, "110")])])
    assert plan2.periods[0].classification is PeriodClass.AMBIGUOUS_NEEDS_AGG
    assert "partial_edge_candle" in plan2.periods[0].reasons


def test_plan_requires_proven_time_bounds():
    with pytest.raises(RecoveryError):
        build_proof_plan(gap(end_time_ms_exclusive=None), [], [])


# ------------------------------------------------------------- gap entity

def test_state_machine_happy_path_and_illegal_skips():
    g = gap()
    with pytest.raises(RecoveryError):
        g.transition(GapState.CAPTURING)      # SUSPECTED -> CAPTURING
    with pytest.raises(RecoveryError):
        g.transition(GapState.EVALUATING)
    g.transition(GapState.OPEN)
    with pytest.raises(RecoveryError):
        g.transition(GapState.VERIFIED_READY)  # skip capture/verify
    g.transition(GapState.CAPTURING)
    g.transition(GapState.CAPTURED_UNVERIFIED)
    with pytest.raises(RecoveryError):
        g.assert_evaluable()
    g.transition(GapState.VERIFIED_READY)
    g.assert_evaluable()
    g.transition(GapState.EVALUATING)
    with pytest.raises(RecoveryError):
        g.transition(GapState.CLOSED_PROVEN)  # no disposition invented
    g.transition(GapState.CLOSED_PROVEN, disposition="stop_close_proven")
    assert g.is_terminal
    with pytest.raises(RecoveryError):
        g.transition(GapState.OPEN)


def test_capture_refused_until_gap_end_proven():
    g = gap(end_agg_id_exclusive=None, end_time_ms_exclusive=None)
    g.transition(GapState.OPEN)
    with pytest.raises(RecoveryError):
        g.transition(GapState.CAPTURING)
    g.extend(end_agg_id_exclusive=2000, end_time_ms_exclusive=T0 + MIN)
    g.transition(GapState.CAPTURING)


def test_gap_never_shrinks_and_merge_keeps_origins():
    g = gap()
    with pytest.raises(RecoveryError):
        g.extend(end_agg_id_exclusive=1500)
    other = gap(start_agg_id=1500, end_agg_id_exclusive=3000,
                start_time_ms=T0 + MIN, end_time_ms_exclusive=T0 + 2 * MIN)
    other.gap_id = 7
    merged = g.merge(other)
    assert (merged.start_agg_id, merged.end_agg_id_exclusive) == (1000, 3000)
    assert merged.origin_ids == (7,)
    far = gap(start_agg_id=5000, end_agg_id_exclusive=6000)
    with pytest.raises(RecoveryError):
        g.merge(far)


def test_unprovable_only_on_proven_absence_not_transport():
    g = gap(state=GapState.OPEN)
    with pytest.raises(RecoveryError):
        g.transition(GapState.UNPROVABLE,
                     absence=AbsenceEvidence(transport_failure=True))
    with pytest.raises(RecoveryError):
        g.transition(GapState.UNPROVABLE, absence=AbsenceEvidence(
            reason=UnprovableReason.PROVEN_ABSENT_REPEATED,
            proven_absent_count=2))
    with pytest.raises(RecoveryError):
        g.transition(GapState.UNPROVABLE, absence=AbsenceEvidence(
            reason=UnprovableReason.RETENTION_EXPIRED_NO_ARCHIVE,
            retention_expired=True, self_archive_available=True))
    assert g.state is GapState.OPEN  # refusals changed nothing
    g.transition(GapState.UNPROVABLE, absence=AbsenceEvidence(
        reason=UnprovableReason.PROVEN_ABSENT_REPEATED,
        proven_absent_count=3))
    assert g.unprovable_reason is UnprovableReason.PROVEN_ABSENT_REPEATED


def test_closed_no_effect_requires_all_excluded_plan():
    g = gap(state=GapState.EVALUATING)
    with pytest.raises(RecoveryError):
        g.transition(GapState.CLOSED_NO_EFFECT)
    plan = build_proof_plan(gap(), [candle()], [snap([inf(IK.TARGET, "110")])])
    assert plan.all_excluded_no_effect
    g.transition(GapState.CLOSED_NO_EFFECT, proof_plan=plan)


def test_priority_retention_deadline_then_decisiveness():
    now = T0
    soon = gap(start_time_ms=T0, financial_decisiveness=0)
    later_decisive = gap(start_time_ms=T0 + 10 * MIN,
                         end_time_ms_exclusive=T0 + 11 * MIN,
                         financial_decisiveness=99)
    same_deadline_decisive = gap(start_time_ms=T0,
                                 financial_decisiveness=5)
    ordered = order_gaps([later_decisive, soon, same_deadline_decisive], now)
    assert ordered == [same_deadline_decisive, soon, later_decisive]
    overdue = gap(start_time_ms=T0 - 48 * 60 * MIN,
                  end_time_ms_exclusive=T0 - 48 * 60 * MIN + MIN)
    assert order_gaps([soon, overdue], now)[0] is overdue
    assert retention_escalation(overdue, now) == \
        "retention_deadline_passed_uncaptured"


# --------------------------------------------------------- evidence verify

def prints(first, count, start_ms=T0):
    return [AggPrint(first + i, Decimal("100") + i, start_ms + i)
            for i in range(count)]


def test_agg_continuity_fingerprint_and_hole_detection():
    ok = verify_agg_sequence(prints(1000, 5), expected_first_id=1000,
                             expected_end_id_exclusive=1005,
                             predecessor_id=999, successor_id=1005)
    assert ok.ok and ok.count == 5 and len(ok.fingerprint) == 64
    hole = verify_agg_sequence(prints(1000, 4), expected_first_id=1000,
                               expected_end_id_exclusive=1005)
    assert not hole.ok and any(r.startswith("id_hole") for r in hole.reasons)
    bad_pred = verify_agg_sequence(prints(1000, 5), expected_first_id=1000,
                                   expected_end_id_exclusive=1005,
                                   predecessor_id=900)
    assert not bad_pred.ok


def test_conflicting_duplicate_quarantined_never_picked():
    a = AggPrint(1000, "100", T0)
    b = AggPrint(1000, "101", T0)
    merged, quarantined = merge_print_copies([a, b, AggPrint(1001, "100", T0)])
    assert quarantined == (1000,)
    assert [p.agg_id for p in merged] == [1001]
    merged2, q2 = merge_print_copies([a, AggPrint(1000, "100", T0)])
    assert q2 == () and len(merged2) == 1


def test_candle_set_verification():
    candles = [candle(T0), candle(T0 + MIN)]
    ok = verify_candle_set(candles, gap_scope=SCOPE, start_ms=T0,
                           end_ms_exclusive=T0 + 2 * MIN)
    assert ok.ok
    bad = verify_candle_set([candle(T0, final=False)], gap_scope=SCOPE,
                            start_ms=T0, end_ms_exclusive=T0 + MIN)
    assert not bad.ok and "candle_not_final" in bad.reasons


# --------------------------------------------------- capture before eval

def ambiguous_job(service, g=None):
    g = g or gap(state=GapState.OPEN)
    s = snap([inf(IK.TARGET, "110"), inf(IK.STOP, "90")])
    plan = service.plan(g, [candle(h="111", l="89")], [s])
    assert plan.needs_agg
    return g, plan


def test_capture_oldest_deadline_first_and_no_evaluation_during_capture():
    service = SelectiveRecoveryService()
    newer = gap(state=GapState.OPEN, start_time_ms=T0 + 60 * MIN,
                end_time_ms_exclusive=T0 + 61 * MIN)
    older = gap(state=GapState.OPEN)
    jobs = []
    for g in (newer, older):
        s = snap([inf(IK.TARGET, "110"), inf(IK.STOP, "90")])
        c = candle(g.start_time_ms, h="111", l="89")
        jobs.append((g, service.plan(g, [c], [s])))
    fetched = []

    def fetch(task, g):
        fetched.append(g.start_time_ms)
        return prints(1000, 3)

    service.capture(jobs, fetch, now_ms=T0)
    assert fetched == [T0, T0 + 60 * MIN]  # oldest retention first
    assert older.state is GapState.CAPTURED_UNVERIFIED
    with pytest.raises(RecoveryError):
        older.assert_evaluable()  # captured != verified != evaluable


def test_transport_failure_returns_to_open_never_unprovable():
    service = SelectiveRecoveryService()
    g, plan = ambiguous_job(service)

    def fetch(task, gap_):
        raise ConnectionError("down")

    service.capture([(g, plan)], fetch, now_ms=T0)
    assert g.state is GapState.OPEN
    assert "transport_failure" in g.held_reason


def test_verify_then_evaluate_through_existing_engine_only():
    service = SelectiveRecoveryService()
    g, plan = ambiguous_job(service)
    captured = service.capture([(g, plan)],
                               lambda t, gg: prints(1000, 1000), now_ms=T0)
    evidence = captured[id(g)]
    # Unproven id range: verification refuses, back to CAPTURING.
    assert not service.verify(g, plan, evidence, now_ms=T0)
    assert g.state is GapState.CAPTURING
    g.transition(GapState.CAPTURED_UNVERIFIED)
    ranges = {(T0, T0 + MIN): (1000, 2000, 999, 2000)}
    assert service.verify(g, plan, evidence, expected_agg_ranges=ranges,
                          now_ms=T0)
    assert g.state is GapState.VERIFIED_READY
    # Held disposition: named, back to VERIFIED_READY, nothing invented.
    assert service.evaluate(g, plan, evidence, lambda *a: None) is None
    assert g.state is GapState.VERIFIED_READY
    assert g.held_reason == "evaluation_held_no_disposition"
    out = service.evaluate(g, plan, evidence,
                           lambda *a: "stop_close_proven")
    assert out == "stop_close_proven"
    assert g.state is GapState.CLOSED_PROVEN


def test_evaluate_refused_before_verified_ready():
    service = SelectiveRecoveryService()
    g, plan = ambiguous_job(service)
    with pytest.raises(RecoveryError):
        service.evaluate(g, plan, [], lambda *a: "x")


def test_all_excluded_plan_closes_no_effect_without_engine():
    service = SelectiveRecoveryService()
    g = gap(state=GapState.OPEN)
    plan = service.plan(g, [candle()], [snap([inf(IK.TARGET, "110")])])
    captured = service.capture([(g, plan)], lambda t, gg: [], now_ms=T0)
    assert g.state is GapState.CAPTURED_UNVERIFIED
    assert service.verify(g, plan, captured[id(g)], now_ms=T0)
    called = []
    out = service.evaluate(g, plan, [], lambda *a: called.append(1))
    assert out == "no_effect_proven" and not called
    assert g.state is GapState.CLOSED_NO_EFFECT


# -------------------------------------------------------------- persistence

def test_gap_and_evidence_manifest_persist_round_trip():
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.models.market_gap import (
        MarketGapEvidenceRow, MarketGapRow)
    engine = sqlalchemy.create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[MarketGapRow.__table__,
                        MarketGapEvidenceRow.__table__])
    session = sessionmaker(bind=engine)()
    repo = MarketGapRepository(session)
    service = SelectiveRecoveryService(repo)
    g, plan = ambiguous_job(service)
    repo.save(g, plan)
    session.commit()
    assert g.gap_id is not None
    loaded = repo.get(g.gap_id)
    assert loaded.scope == SCOPE and loaded.state is g.state
    assert loaded.start_agg_id == 1000
    captured = service.capture([(g, plan)],
                               lambda t, gg: prints(1000, 1000), now_ms=T0)
    ranges = {(T0, T0 + MIN): (1000, 2000, 999, 2000)}
    assert service.verify(g, plan, captured[id(g)],
                          expected_agg_ranges=ranges, now_ms=T0)
    session.commit()
    rows = session.query(MarketGapEvidenceRow).all()
    kinds = {(r.kind, r.verified) for r in rows}
    assert ("proof_plan", True) in kinds and ("agg", True) in kinds
    assert repo.get(g.gap_id).state is GapState.VERIFIED_READY
    assert [x.gap_id for x in repo.open_gaps(T0)] == [g.gap_id]


def test_short_directional_crossing_and_opened_beyond():
    # SHORT target below: candle entirely below it opened beyond.
    i = inf(IK.TARGET, "90", direction="SHORT", price_outcome_matters=True)
    v = classify(candle(o="88", h="89", l="87", c="88.5"), snap([i]))
    assert v.classification is PeriodClass.CANDLE_PROVEN
    assert v.proven_price == Decimal("88")
    # SHORT stop above untouched by a candle below it: excluded.
    v = classify(candle(), snap([inf(IK.STOP, "110", direction="SHORT")]))
    assert v.classification is PeriodClass.EXCLUDED_NO_EFFECT
    # LONG stop gapped over at open: proven, open is first price.
    i2 = inf(IK.STOP, "95", price_outcome_matters=True)
    v = classify(candle(o="93", h="94", l="92", c="93.5"), snap([i2]))
    assert v.classification is PeriodClass.CANDLE_PROVEN
    assert v.proven_price == Decimal("93")


def test_unprovable_conflict_requires_proven_conflict():
    g = gap(state=GapState.OPEN)
    with pytest.raises(RecoveryError):
        g.transition(GapState.UNPROVABLE, absence=AbsenceEvidence(
            reason=UnprovableReason.UNRESOLVABLE_CONFLICT))
    assert g.state is GapState.OPEN
    g.transition(GapState.UNPROVABLE, absence=AbsenceEvidence(
        reason=UnprovableReason.UNRESOLVABLE_CONFLICT,
        conflict_proven=True))
    assert g.state is GapState.UNPROVABLE


def test_engine_exception_holds_gap_verified_ready_not_stuck():
    service = SelectiveRecoveryService()
    g, plan = ambiguous_job(service)
    captured = service.capture(
        [(g, plan)],
        lambda t, gg: [AggPrint(i, Decimal("100"), T0)
                       for i in range(1000, 2000)],
        now_ms=T0)
    ranges = {(T0, T0 + MIN): (1000, 2000, 999, 2000)}
    assert service.verify(g, plan, captured[id(g)],
                          expected_agg_ranges=ranges, now_ms=T0)

    def boom(*a):
        raise RuntimeError("engine down")

    with pytest.raises(RuntimeError):
        service.evaluate(g, plan, captured[id(g)], boom, now_ms=T0)
    assert g.state is GapState.VERIFIED_READY
    assert g.held_reason == "evaluation_error:RuntimeError"
    assert g.disposition is None


def test_market_gap_tables_registered_in_models_metadata():
    from capitalguard.infrastructure.db import models
    assert "market_gaps" in models.Base.metadata.tables
    assert "market_gap_evidence" in models.Base.metadata.tables
    assert models.MarketGapRow.__tablename__ == "market_gaps"
    assert models.MarketGapEvidenceRow.__tablename__ == "market_gap_evidence"
