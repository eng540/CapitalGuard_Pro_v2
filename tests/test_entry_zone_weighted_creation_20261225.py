"""Creation package after G: zone + multi-level weighted entry, both markets.

Owner decisions carried: zone is one 100% order at the first touched edge;
weighted legs may exceed two with partial stated weights and a declared
unfunded remainder; one result basis on planned capital present and
historical with funded/unfunded declared; a stop beyond a deeper leg fills
that leg first in a continuous market (no cancellation at the stop), a
target exit before the deeper fill cancels it, and a gap/candle-close order
is proved by evidence or held, never guessed.
"""
from decimal import Decimal

import pytest

from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect as Effect, ordered_entry_plan

D = Decimal
THREE = EntryPlan.from_terms([
    {"price": "100", "weight": "40"}, {"price": "95", "weight": "35"},
    {"price": "90", "weight": "25"}])
PARTIAL = EntryPlan.from_terms([
    {"price": "100", "weight": "40.25"}, {"price": "95", "weight": "35.25"},
    {"price": "90", "weight": "10"}])


def fill(leg, price, pos):
    return Effect(f"venue-{pos}", pos, "FILL", D(price), leg=leg)


def test_three_weighted_legs_partial_weights_declared_remainder():
    assert THREE.planned_share == 100
    assert PARTIAL.planned_share == D("85.50")
    assert D(100) - PARTIAL.planned_share == D("14.50")
    state = ordered_entry_plan(PARTIAL, (fill(0, 100, 1), fill(1, 95, 2), fill(2, 90, 3)))
    assert state.funded_share == D("85.50") and state.cancelled == ()


def test_written_share_precision_and_unstated_distinct_from_zero():
    with pytest.raises(ValueError):
        EntryPlan.from_terms([{"price": "100", "weight": "33.333"},
                              {"price": "95", "weight": "66.67"}])
    unstated = EntryPlan.from_terms([{"price": "100", "weight": None},
                                     {"price": "95", "weight": "40"}])
    assert unstated.weights_stated is False and unstated.planned_share is None
    assert unstated.as_terms()["legs"][0]["weight"] is None
    explicit_zero = EntryPlan.from_terms([{"price": "100", "weight": "0"},
                                          {"price": "95", "weight": "40"}])
    assert explicit_zero.as_terms()["legs"][0]["weight"] == "0"
    with pytest.raises(ValueError):
        EntryPlan.from_terms([{"price": "100", "weight": "60"},
                              {"price": "95", "weight": "50"}])


def test_zone_is_one_hundred_percent_order_first_edge_only():
    zone = EntryPlan.from_terms([{"price": "1495", "price_to": "1480", "weight": "100"}])
    assert zone.is_zone and zone.planned_share == 100
    assert ordered_entry_plan(zone, (fill(0, 1495, 1),)).entry_basis == 1495
    assert ordered_entry_plan(zone, (fill(0, 1480, 1),)).entry_basis == 1480
    assert ordered_entry_plan(zone, (fill(0, "1487.5", 1),)) is None  # no midpoint
    with pytest.raises(ValueError):
        EntryPlan.from_terms([{"price": "1495", "price_to": "1480", "weight": "60"}])
    with pytest.raises(ValueError):  # zone plus weighted legs is not a zone
        EntryPlan.from_terms([{"price": "1495", "price_to": "1480", "weight": "50"},
                              {"price": "1400", "weight": "50"}])


def test_stop_beyond_deeper_legs_fills_them_first_no_cancellation():
    stop = Effect("venue-stop", 9, "STOP", D(80))
    # Continuous move to the stop without the deeper fills is unproved.
    assert ordered_entry_plan(THREE, (fill(0, 100, 1), stop)) is None
    full = ordered_entry_plan(THREE, (fill(0, 100, 1), fill(1, 95, 2), fill(2, 90, 3), stop))
    assert full.funded_share == 100 and full.cancelled == ()
    assert full.entry_basis == D("95.75")
    # Proven gap exception: unfilled legs named by evidence, then cancelled.
    gap = Effect("venue-gap-stop", 9, "STOP", D(80),
                 unfilled_at_stop=(1, 2), stop_exception="ORDERED_GAP")
    partial = ordered_entry_plan(THREE, (fill(0, 100, 1), gap))
    assert partial.funded_share == 40 and partial.cancelled == (1, 2)


def test_target_before_deeper_fill_cancels_pending_legs():
    target = Effect("venue-tp", 5, "TARGET", D(110), target=1, close_share=D(50))
    state = ordered_entry_plan(THREE, (fill(0, 100, 1), target))
    assert state.cancelled == (1, 2) and state.funded_share == 40
    assert ordered_entry_plan(THREE, (fill(0, 100, 1), target, fill(1, 95, 6))) is None


def test_futures_plan_evidence_supported_with_individual_id_continuity():
    from capitalguard.application.services.native_stage_b_recovery import (
        BoundedLivePlanEvidence, LivePlanEvidenceRegistry)
    assert LivePlanEvidenceRegistry.supported("Futures", None)
    assert LivePlanEvidenceRegistry.supported("Spot", None)
    assert not LivePlanEvidenceRegistry.supported("Margin", None)
    owner = BoundedLivePlanEvidence("Futures", "ETHUSDT", "1m")
    for seq, price, first in ((1, "1500", 10), (2, "1495", 12)):
        owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": seq,
                                        "venue_ts": 1_700_000_000_000 + seq,
                                        "plan_price": price,
                                        "plan_first_trade_id": first,
                                        "plan_last_trade_id": first + 1})
    assert owner.held_reason is None and owner.accepting_new
    # Futures aggTrade omits insurance/ADL classes by design: a
    # forward individual-id jump with contiguous agg sequence is
    # natural, not missing evidence (2026-12-30 appendage).
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": 3,
                                    "venue_ts": 1_700_000_000_003,
                                    "plan_price": "1490",
                                    "plan_first_trade_id": 20,
                                    "plan_last_trade_id": 21})
    assert owner.held_reason is None and owner.accepting_new
    # A real agg discontinuity holds, no guess.
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": 5,
                                    "venue_ts": 1_700_000_000_005,
                                    "plan_price": "1480",
                                    "plan_first_trade_id": 24,
                                    "plan_last_trade_id": 25})
    assert owner.held_reason == "PLAN_STREAM_DISCONTINUITY"
    assert not owner.accepting_new
    # Governed recovery: exact resync backfill contiguous from the
    # stored tail clears the hold.
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_start"})
    for seq, price, first in ((4, "1485", 22), (5, "1480", 24)):
        owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": seq,
                                        "venue_ts": 1_700_000_000_000 + seq,
                                        "plan_price": price, "replay": True,
                                        "plan_exact_replay": True,
                                        "plan_first_trade_id": first,
                                        "plan_last_trade_id": first + 1})
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_done",
                                    "plan_resync_through": 5})
    assert owner.held_reason is None
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": 6,
                                    "venue_ts": 1_700_000_000_006,
                                    "plan_price": "1475",
                                    "plan_first_trade_id": 30,
                                    "plan_last_trade_id": 31})
    assert owner.held_reason is None and owner.accepting_new


def test_bot_preview_futures_weighted_three_legs_and_partial():
    from capitalguard.interfaces.telegram.text_signal_handler import (
        apply_preview_value_fields, canonical_entry_plan_from_preview, preview_blockers)
    preview = {"asset": "ETHUSDT", "side": "LONG", "market": "Futures",
               "order_type": "LIMIT", "entry": D(1500), "stop_loss": D(1400),
               "targets": [{"price": D(1600), "close_percent": 50},
                           {"price": D(1700), "close_percent": 50}],
               "leverage": "2"}
    edited = apply_preview_value_fields(preview, {"entry": "1495@40 1480@35 1460@10"})
    assert edited["entry_kind"] == "LADDER" and len(edited["entry_terms"]) == 3
    plan = canonical_entry_plan_from_preview(edited)
    assert plan.planned_share == 85
    assert preview_blockers(edited) == []
    zone = apply_preview_value_fields(preview, {"entry": "1495..1480"})
    assert canonical_entry_plan_from_preview(zone).is_zone
    assert preview_blockers(zone) == []
    unstated = apply_preview_value_fields(preview, {"entry": "1495@- 1480@40"})
    blockers = preview_blockers(unstated)
    assert any("غير مذكورة" in b for b in blockers)


def test_creation_levels_short_futures_and_partial_target_shares():
    from capitalguard.application.services.creation_service import CreationService
    plan = EntryPlan.from_terms([{"price": "100", "weight": "40"},
                                 {"price": "105", "weight": "35"},
                                 {"price": "110", "weight": "25"}])
    draft = {"side": "SHORT", "entry": "100", "stop_loss": "120",
             "targets": [{"price": "90", "close_percent": "40"},
                         {"price": "80", "close_percent": "30"}]}
    assert CreationService._approved_plan_levels(plan, draft)
    draft["targets"][0]["close_percent"] = None  # unstated never read as 0
    assert not CreationService._approved_plan_levels(plan, draft)


def test_web_payload_zone_and_weighted_terms():
    from capitalguard.interfaces.api.routers.webapp import WebAppSignal, _web_recommendation_from_payload
    base = dict(asset="ETHUSDT", side="LONG", market="Futures", order_type="LIMIT",
                entry=1495, stop_loss=1400, targets_raw="1600@50 1700@50",
                leverage="2", channel_ids=[-1001])
    zone = _web_recommendation_from_payload(WebAppSignal(
        **base, entry_plan={"mode": "zone", "price": "1495", "price_to": "1480"}))
    assert zone["entry_plan_terms"]["legs"] == [
        {"kind": "LIMIT", "price": "1495", "weight": "100", "price_to": "1480"}]
    weighted = _web_recommendation_from_payload(WebAppSignal(
        **base, entry_plan={"mode": "weighted", "rows": [
            {"price": "1495", "share": "40"}, {"price": "1480", "share": "35"},
            {"price": "1460", "share": "10"}]}))
    assert [leg["weight"] for leg in weighted["entry_plan_terms"]["legs"]] == ["40", "35", "10"]
    assert weighted["entry"] == D("1495")


def test_planned_capital_basis_partial_realized():
    from types import SimpleNamespace
    from capitalguard.application.services.position_returns import active_partial_realized
    rec = SimpleNamespace(side="LONG", entry=D(100000), open_size_percent=D(75),
                          events=[SimpleNamespace(event_type="PARTIAL", event_data={
                              "mode": "NATIVE_PLAN", "price": "110000",
                              "entry_basis": "100000", "funded_share": "50",
                              "plan_effect": {"kind": "TARGET", "target": 1,
                                              "close_share": "25"}})])
    out = active_partial_realized(rec)
    # 10% return on 25% of the funded 50% = 1.25% of planned capital.
    assert out["realized_on_total_pct"] == D("1.25")
    assert out["funded_share"] == 50 and out["unfunded_share"] == 50
    assert out["result_capital_basis"] == "PLANNED"


def test_bot_entry_parsers_carry_zone_and_weighted():
    from capitalguard.interfaces.telegram.parsers import (
        parse_editor_command, parse_entry_plan_token, parse_rec_command)
    zone = parse_entry_plan_token("1495..1480")
    assert zone["entry_kind"] == "ZONE" and zone["entry_terms"][0]["weight"] == Decimal("100")
    weighted = parse_entry_plan_token("1495@40+1480@35.25+1460@-")
    assert [t["weight"] for t in weighted["entry_terms"]] == [Decimal("40"), Decimal("35.25"), None]
    rec = parse_rec_command("ETHUSDT LONG 1495@40+1480@35+1460@10 1400 1600@50 1700@50")
    assert rec["entry_kind"] == "LADDER" and len(rec["entry_terms"]) == 3
    editor = parse_editor_command(
        "asset: ETHUSDT\nside: LONG\nentry: 1495 - 1480\nstop: 1400\ntargets: 1600@50 1700@50")
    assert editor["entry_kind"] == "ZONE" and editor["entry"] == Decimal("1495")


def test_governing_per_leg_result_matches_historical_replay():
    from capitalguard.domain.entry_plan import plan_planned_return_pct
    fills = [(Decimal(100), Decimal(40)), (Decimal(80), Decimal(35))]
    full = plan_planned_return_pct(fills, [(Decimal(120), Decimal(100))], "LONG")
    half = plan_planned_return_pct(fills, [(Decimal(120), Decimal(50))], "LONG")
    assert full == Decimal("25.5") and half == Decimal("12.75")


def test_cancelled_legs_and_held_evidence_render_on_face():
    from types import SimpleNamespace
    from capitalguard.interfaces.telegram.ui_texts import build_channel_face_text
    rec = SimpleNamespace(
        asset="ETHUSDT", side="LONG", market="Futures", order_type="LIMIT",
        entry=Decimal(100), stop_loss=Decimal(80), status="ACTIVE",
        targets=[{"price": "120", "close_percent": 50}, {"price": "130", "close_percent": 50}],
        entry_plan_terms={"legs": [
            {"kind": "LIMIT", "price": "100", "weight": "40", "price_to": None},
            {"kind": "LIMIT", "price": "95", "weight": "35", "price_to": None},
            {"kind": "LIMIT", "price": "90", "weight": "10", "price_to": None}],
            "close_interval_ms": None, "close_inclusive": True},
        native_acceptance_revision="telegram-plan:test", native_order_kind="PLAN", leverage_x=None,
        open_size_percent=Decimal(50), valid_until=None, closed_at=None,
        profit_stop_mode=None, profit_stop_active=False, profit_stop_price=None,
        events=[
            SimpleNamespace(event_type="ACTIVATED", event_data={
                "mode": "NATIVE_PLAN", "revision": "telegram-plan:test",
                "plan_effect": {"kind": "FILL", "leg": 0, "position": 1, "price": "100"},
                "entry_basis": "100", "funded_share": "40"}),
            SimpleNamespace(event_type="PARTIAL", event_data={
                "mode": "NATIVE_PLAN", "revision": "telegram-plan:test",
                "plan_effect": {"kind": "TARGET", "target": 1, "position": 2,
                                "price": "120", "close_share": "50"},
                "entry_basis": "100", "funded_share": "40",
                "cancelled_entry_legs": [1, 2]}),
            SimpleNamespace(event_type="PLAN_EVIDENCE_HELD", event_data={
                "revision": "telegram-plan:test",
                "reason": "PLAN_INDIVIDUAL_SEQUENCE_GAP"}),
        ])
    face = build_channel_face_text(rec)
    assert "Cancelled" in face and "Pending" not in face
    assert "Cancelled 45%" in face and "Unallocated 15%" in face
    assert "Evidence held" not in face  # gaps are owner-only (2026-12-30)


def test_empty_resync_cannot_claim_recovery_after_gap():
    # A real agg discontinuity holds; an empty resync cannot claim
    # recovery. (A forward individual-id jump alone on Futures is
    # the documented insurance/ADL omission, not a gap -- 2026-12-30.)
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
    owner = BoundedLivePlanEvidence("Futures", "ETHUSDT", "1m")
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": 1,
                                    "venue_ts": 1_700_000_000_001, "plan_price": "1500",
                                    "plan_first_trade_id": 10, "plan_last_trade_id": 11})
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": 3,
                                    "venue_ts": 1_700_000_000_003, "plan_price": "1495",
                                    "plan_first_trade_id": 20, "plan_last_trade_id": 21})
    assert owner.held_reason == "PLAN_STREAM_DISCONTINUITY"
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_start"})
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_done",
                                    "plan_resync_through": 1})
    assert owner.held_reason == "PLAN_STREAM_DISCONTINUITY"


def test_conflicting_replay_attempt_is_not_sealed_successful():
    from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
    owner = BoundedLivePlanEvidence("Futures", "ETHUSDT", "1m")
    def point(seq, price, first, **kw):
        owner.observe_point("Futures", {"symbol": "ETHUSDT", "agg_id": seq,
                                        "venue_ts": 1_700_000_000_000 + seq,
                                        "plan_price": price,
                                        "plan_first_trade_id": first,
                                        "plan_last_trade_id": first + 1, **kw})
    point(1, "100", 10)
    point(3, "90", 14)  # agg discontinuity -> held, head 3
    assert owner.held_reason == "PLAN_STREAM_DISCONTINUITY"
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_start"})
    point(2, "95", 12, replay=True, plan_exact_replay=True)
    point(2, "50", 12, replay=True, plan_exact_replay=True)  # conflict
    point(3, "90", 14, replay=True, plan_exact_replay=True)
    owner.observe_point("Futures", {"symbol": "ETHUSDT", "control": "resync_done",
                                    "plan_resync_through": 3})
    assert owner.held_reason == "PLAN_CONFLICTING_POINT"
