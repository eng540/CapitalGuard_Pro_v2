"""Reviewer final HOLD on d06eef52, groups 2-3 (entries are covered by
test_outputs_e_entry_literal_20261224.py):

- PLAN native refused finer written shares / a raw finer remainder
  before the ordered planner; the native follower compared and
  subtracted the raw ledger remainder; the ordinary final TP replaced
  the written allocation with the full raw remainder.
- Settlement: a stuck ACTIVE 0.00 row with no provable price stayed
  silently ACTIVE; the alert evaluator required a valid formed level
  even when the recorded TP proved the price, dispatched native rows
  before stuck settlement, the native ordinary planner refused 0.00,
  and followers closed by source propagation only.

Prices are realistic for the test day: BTCUSDT 47,762.94 on Binance at
2026-12-24 07:16 UTC; entry/stop/targets sit around it.
"""
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1, TP2, TP3 = "47763", "46800", "48600", "49500", "50400"


def _scope_for(session):
    @contextlib.contextmanager
    def scope():
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
    return scope


def _life(notices=None):
    notices = notices if notices is not None else []
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: notices.append(
        (a[3] if len(a) > 3 else None, (k.get("payload") or {}).get("text", ""))))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock(
        side_effect=lambda *a, **k: notices.append(("direct", str(a))))
    return life


def _rec(session, tg_id, ref, targets, *, open_size="100", **kw):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal(open_size), **kw)
    session.add(rec)
    session.commit()
    return user, rec


def _events(session, rec_id):
    return session.query(RecommendationEvent).filter(
        RecommendationEvent.recommendation_id == rec_id).order_by(
        RecommendationEvent.id).all()


def test_native_follower_remaining_is_stepwise_stored():
    def ev(pct, price):
        return SimpleNamespace(
            event_type="SOURCE_PARTIAL", id=0, event_timestamp=None,
            event_data={"price": price, "lifecycle_close_percent": pct,
                        "mode": "NATIVE_BREAKOUT",
                        "original_close_percent": pct})
    trade = SimpleNamespace(
        entry=Decimal(ENTRY), side="LONG",
        open_size_percent=Decimal("33.34"),
        events=[ev("33.333", TP1), ev("33.333", TP2)])
    # Raw ledger remainder quantized once is 33.33 and used to reject
    # this correctly stored follower; stepwise stored is 33.34.
    assert LifecycleService._native_follower_remaining(trade) == Decimal("33.34")


@pytest.mark.asyncio
async def test_plan_finer_shares_plan_target_then_stop(db_session):
    """33.333 + 66.667 (total exactly 100) with a proven stop: the
    ordered planner sees the target (stored remainder 66.67) and then
    the stop, instead of refusing before planning."""
    from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect as Effect

    plan = EntryPlan.from_terms(
        [{"price": ENTRY, "weight": "50"}, {"price": "47000", "weight": "50"}])
    user = UserRepository(db_session).find_or_create(
        telegram_id=833001, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref="REC-EFIN/PLAN", analyst_id=user.id, asset="BTCUSDT",
        side="LONG", entry=Decimal(ENTRY), stop_loss=Decimal("46000"),
        market="Futures",
        targets=[{"price": TP1, "close_percent": "33.333"},
                 {"price": TP2, "close_percent": "66.667"}],
        status=RecommendationStatusEnum.PENDING,
        open_size_percent=Decimal("100"),
        native_order_kind="PLAN", native_price_policy="ENGINE_PLAN",
        native_acceptance_revision="synthetic-plan-finer",
        is_shadow=False,
        native_eligible_at=datetime.fromtimestamp(4_000, tz=timezone.utc),
        entry_plan_terms=plan.as_terms())
    db_session.add(rec)
    db_session.flush()
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="CREATED_PENDING", event_data={}))
    db_session.commit()
    rec_id, revision = rec.id, "synthetic-plan-finer"
    life = _life()
    life.outbox_service = None
    effects = (
        Effect("fill-a", 1, "FILL", Decimal(ENTRY), leg=0),
        Effect("fill-b", 2, "FILL", Decimal("47000"), leg=1),
        Effect("target-1", 3, "TARGET", Decimal(TP1), target=1,
               close_share=Decimal("33.333")),
    )
    row = life.repo.get_for_update(db_session, rec_id)
    # SQLite drops tzinfo; production PG returns it aware.
    row.native_eligible_at = datetime.fromtimestamp(4_000, tz=timezone.utc)
    assert life._stage_ordered_entry_plan_locked(db_session, row, revision, effects)
    db_session.commit()
    row = db_session.get(Recommendation, rec_id)
    assert row.status == RecommendationStatusEnum.ACTIVE
    assert Decimal(str(row.open_size_percent)) == Decimal("66.67")
    partial = [e for e in _events(db_session, rec_id) if e.event_type == "PARTIAL"]
    assert len(partial) == 1
    assert partial[0].event_data["notice_remaining_pct"] == "66.67"

    stop = Effect("stop", 4, "STOP", Decimal("46000"))
    row = life.repo.get_for_update(db_session, rec_id)
    row.native_eligible_at = datetime.fromtimestamp(4_000, tz=timezone.utc)
    assert life._stage_ordered_entry_plan_locked(db_session, row, revision, (stop,))
    db_session.commit()
    row = db_session.get(Recommendation, rec_id)
    assert row.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(row.open_size_percent)) == Decimal("0")
    assert Decimal(str(row.exit_price)) == Decimal("46000")


@pytest.mark.asyncio
async def test_native_ordinary_final_tp_preserves_written_allocation(db_session):
    """Terminal final TP: the written 99.999% allocation is recorded,
    never replaced by the full raw remainder (100%)."""
    _user, rec = _rec(db_session, 833002, "REC-EFIN/TP",
                      [{"price": TP1, "close_percent": "99.999"}])
    rec.native_order_kind = "BREAKOUT"
    rec.profit_stop_active = False
    rec.profit_stop_mode = "NONE"
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="ACTIVATED",
        event_data={"revision": "rev-final", "mode": "NATIVE_BREAKOUT",
                    "contract_price": ENTRY}))
    db_session.commit()
    life = _life()
    checkpoint = SimpleNamespace(sequence=0, venue_ts_ms=0, price=Decimal(ENTRY))
    item = SimpleNamespace(
        kind="TARGET", target_index=1, written_price=Decimal(TP1),
        observation=SimpleNamespace(sequence=1, venue_ts_ms=1000,
                                    price=Decimal(TP1)))

    def planner(*, points, side, stop, pending_targets):
        if not points or points == (checkpoint,):
            return []
        return [item]

    applied = await life._stage_native_ordinary_exits(
        db_session, rec, "rev-final", {}, "2026-12-24T09:00:00+00:00",
        "digest", (item.observation,), checkpoint,
        lambda obs: {"sequence": obs.sequence}, planner)
    assert applied is True
    close = [e for e in _events(db_session, rec.id)
             if e.event_type == "FINAL_CLOSE"]
    assert len(close) == 1
    assert close[0].event_data["original_close_percent"] == "99.999"
    assert close[0].event_data["remaining_close_percent"] == "99.999"


@pytest.mark.asyncio
async def test_native_ordinary_stuck_zero_settles_from_recorded_evidence(db_session):
    _user, rec = _rec(db_session, 833003, "REC-EFIN/STUCK",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    rec.native_order_kind = "BREAKOUT"
    rec.profit_stop_active = False
    rec.profit_stop_mode = "NONE"
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="ACTIVATED",
                            event_data={"revision": "rev-stuck",
                                        "mode": "NATIVE_BREAKOUT",
                                        "contract_price": ENTRY}),
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1),
                                        "mode": "NATIVE_BREAKOUT",
                                        "revision": "rev-stuck",
                                        "sequence": 7}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "original_close_percent": "99.999",
                                        "mode": "NATIVE_BREAKOUT",
                                        "revision": "rev-stuck",
                                        "sequence": 7, "target_index": 1}),
    ])
    db_session.commit()
    life = _life()
    applied = await life._stage_native_ordinary_exits(
        db_session, rec, "rev-stuck", {}, "2026-12-24T09:00:00+00:00",
        "digest", (), SimpleNamespace(sequence=0),
        lambda obs: {}, lambda **kw: [])
    assert applied is True
    assert rec.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(rec.exit_price)) == Decimal(TP1)
    closes = [e for e in _events(db_session, rec.id)
              if e.event_type == "FINAL_CLOSE"]
    assert len(closes) == 1
    assert closes[0].event_data["original_close_percent"] == "99.999"


@pytest.mark.asyncio
async def test_unprovable_stuck_saves_explicit_unproven_state_once(
        db_session, monkeypatch):
    """No recorded price and no written level: explicit unproven
    state, still ACTIVE, no guessed close, idempotent."""
    _user, rec = _rec(db_session, 833004, "REC-EFIN/UNPROVEN",
                      [{"price": None, "close_percent": "99.999"}],
                      open_size="0.00")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"mode": "AUTO"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    # Proven stuck recovery is the separate internal path (here the
    # stop writer); an ordinary TP callback with price 0 is refused
    # before any session (blocker 3 on 700ddcca).
    await life.process_sl_hit_event(rec.id, Decimal(STOP))
    await life.process_sl_hit_event(rec.id, Decimal(STOP))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    types = [e.event_type for e in _events(db_session, rec.id)]
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert types.count("LEGACY_SETTLEMENT_UNPROVEN") == 1
    assert "FINAL_CLOSE" not in types
    assert fresh.exit_price is None


@pytest.mark.asyncio
async def test_stop_callback_settles_stored_target_evidence_first(
        db_session, monkeypatch):
    """A newer stop never closes a stuck row SL_HIT: the recorded
    final target settles first at its recorded price."""
    _user, rec = _rec(db_session, 833005, "REC-EFIN/SL",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1), "mode": "AUTO"}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "lifecycle_close_percent": 99.999,
                                        "mode": "AUTO"}),
    ])
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_sl_hit_event(rec.id, Decimal(STOP))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.exit_price)) == Decimal(TP1)
    close = [e for e in _events(db_session, rec.id)
             if e.event_type == "FINAL_CLOSE"]
    assert len(close) == 1 and close[0].event_data["reason"] != "SL_HIT"


@pytest.mark.asyncio
async def test_alert_stuck_before_native_and_missing_level_uses_recorded():
    from capitalguard.application.services.alert_service import AlertService

    calls = []

    async def rec_callback(item_id, index, price, **kw):
        calls.append((item_id, index, price))

    svc = AlertService.__new__(AlertService)
    svc.lifecycle_service = SimpleNamespace(process_tp_hit_event=rec_callback)
    svc._mutated_keys = set()
    svc.native_stage_b_evidence_owner = SimpleNamespace(
        recover=AsyncMock(side_effect=AssertionError("native dispatched first")))

    trigger = {
        "id": 51, "item_type": "recommendation", "asset": "BTCUSDT",
        "side": "LONG", "market": "Spot", "entry": Decimal(ENTRY),
        "stop_loss": Decimal(STOP),
        # Formed final level missing; recorded TP proves the price.
        "targets": [{"price": Decimal(0), "close_percent": "99.999"}],
        "processed_events": {"ACTIVATED", "TP1_HIT"},
        "recorded_target_prices": {1: Decimal(TP1)},
        "status": RecommendationStatusEnum.ACTIVE,
        "native_order_kind": "BREAKOUT",
        "open_size_percent": Decimal("0.00"),
    }
    await svc._evaluate_core_triggers(trigger, Decimal("48000"), Decimal("47900"))
    assert calls == [(51, 1, Decimal(TP1))]

    # Neither recorded nor written: routes with price 0 to the locked
    # callback (explicit unproven), never a stop judgement this tick.
    calls.clear()
    trigger["recorded_target_prices"] = {}
    await svc._evaluate_core_triggers(trigger, Decimal("48000"), Decimal("46000"))
    assert calls == [(51, 1, Decimal(0))]


@pytest.mark.asyncio
async def test_follower_closes_by_own_evidence_not_source_price(db_session):
    _user, rec = _rec(db_session, 833006, "REC-EFIN/FOL",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    follower_user = UserRepository(db_session).find_or_create(
        telegram_id=833106, user_type=UserType.TRADER, first_name="F")
    follower = UserTrade(
        user_id=follower_user.id, public_ref="TRD-EFIN/FOL",
        source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION",
        asset="BTCUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP),
        targets=[{"price": TP1, "close_percent": "99.999"}],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot",
        activated_at=datetime.now(timezone.utc))
    db_session.add(follower)
    db_session.flush()
    db_session.add(UserTradeEvent(
        user_trade_id=follower.id, event_type="TP1_HIT",
        event_data={"price": TP1, "amount": 99.999, "mode": "AUTO"}))
    db_session.commit()
    life = _life()
    # Source closes at a different (stop) price; the follower's own
    # recorded final target governs its close.
    await life._sync_tracked_trades_from_recommendation(
        db_session, rec, "SOURCE_CLOSED", {"price": STOP}, mode="AUTO")
    db_session.commit()
    fresh = db_session.get(UserTrade, follower.id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.close_price)) == Decimal(TP1)


@pytest.mark.asyncio
async def test_unprovable_follower_stays_open_with_unproven_state(db_session):
    _user, rec = _rec(db_session, 833007, "REC-EFIN/FOL2",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    follower_user = UserRepository(db_session).find_or_create(
        telegram_id=833107, user_type=UserType.TRADER, first_name="F")
    follower = UserTrade(
        user_id=follower_user.id, public_ref="TRD-EFIN/FOL2",
        source_recommendation_id=rec.id, source_type="TRACKED_RECOMMENDATION",
        asset="BTCUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP),
        targets=[{"price": None, "close_percent": "99.999"}],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot",
        activated_at=datetime.now(timezone.utc))
    db_session.add(follower)
    db_session.flush()
    db_session.add(UserTradeEvent(
        user_trade_id=follower.id, event_type="TP1_HIT",
        event_data={"mode": "AUTO"}))
    db_session.commit()
    life = _life()
    await life._sync_tracked_trades_from_recommendation(
        db_session, rec, "SOURCE_CLOSED", {"price": STOP}, mode="AUTO")
    db_session.commit()
    fresh = db_session.get(UserTrade, follower.id)
    assert fresh.status == UserTradeStatusEnum.ACTIVATED
    types = [e.event_type for e in db_session.query(UserTradeEvent).filter(
        UserTradeEvent.user_trade_id == follower.id)]
    assert types.count("LEGACY_SETTLEMENT_UNPROVEN") == 1


@pytest.mark.asyncio
async def test_native_stuck_settlement_uses_native_writer(db_session, monkeypatch):
    """Alert routing to the locked callback must not write a scalar
    AUTO FINAL_CLOSE for a native row: mode/revision/result basis are
    the native ones the native reader requires."""
    _user, rec = _rec(db_session, 833008, "REC-EFIN/NATIVE",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    rec.native_order_kind = "BREAKOUT"
    rec.native_acceptance_revision = "rev-native-stuck"
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1),
                                        "mode": "NATIVE_BREAKOUT",
                                        "revision": "rev-native-stuck",
                                        "sequence": 7}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "original_close_percent": "99.999",
                                        "mode": "NATIVE_BREAKOUT",
                                        "revision": "rev-native-stuck",
                                        "sequence": 7, "target_index": 1}),
    ])
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    close = [e for e in _events(db_session, rec.id)
             if e.event_type == "FINAL_CLOSE"]
    assert len(close) == 1
    assert close[0].event_data["mode"] == "NATIVE_BREAKOUT"
    assert close[0].event_data["revision"] == "rev-native-stuck"
    assert close[0].event_data["result_basis"] == "WEIGHTED_EXITS"
    assert close[0].event_data["original_close_percent"] == "99.999"


@pytest.mark.asyncio
async def test_protection_close_writer_checks_stuck_evidence(db_session, monkeypatch):
    """CloseAction dispatch reaches close_recommendation_async: with
    no provable price it saves unproven and does not close at the
    protection price; with a recorded price it settles there."""
    _user, rec = _rec(db_session, 833009, "REC-EFIN/PROT",
                      [{"price": None, "close_percent": "99.999"}],
                      open_size="0.00")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"mode": "AUTO"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.close_recommendation_async(
        rec.id, None, Decimal(STOP), db_session, "PROFIT_STOP_HIT",
        rebuild_alerts=False)
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    types = [e.event_type for e in _events(db_session, rec.id)]
    assert types.count("LEGACY_SETTLEMENT_UNPROVEN") == 1
    assert "FINAL_CLOSE" not in types


def test_index_serializer_carries_stuck_evidence(db_session):
    """Startup/rebuild index (list_all_active_triggers_data) carries
    open size + recorded prices and keeps missing-price slots, like
    the incremental builder."""
    _user, rec = _rec(db_session, 833010, "REC-EFIN/IDX",
                      [{"price": TP1, "close_percent": "25"},
                       {"price": None, "close_percent": "99.999"}],
                      open_size="0.00")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP2_HIT",
        event_data={"price": float(TP2), "mode": "AUTO"}))
    db_session.commit()
    rows = RecommendationRepository().list_all_active_triggers_data(db_session)
    row = next(r for r in rows if r["id"] == rec.id)
    assert row["open_size_percent"] == Decimal("0.00")
    assert row["recorded_target_prices"] == {2: Decimal(TP2)}
    assert len(row["targets"]) == 2
    assert row["targets"][1]["price"] == Decimal(0)


def test_raw_null_target_slot_keeps_index_row(db_session):
    _user, rec = _rec(db_session, 833011, "REC-EFIN/NULL", [None],
                      open_size="0.00")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"price": float(TP1), "mode": "AUTO"}))
    db_session.commit()
    rows = RecommendationRepository().list_all_active_triggers_data(db_session)
    row = next(r for r in rows if r["id"] == rec.id)
    assert row["open_size_percent"] == Decimal("0.00")
    assert row["recorded_target_prices"] == {1: Decimal(TP1)}
    assert len(row["targets"]) == 1


@pytest.mark.asyncio
async def test_plan_stuck_settlement_carries_revision_and_basis(
        db_session, monkeypatch):
    _user, rec = _rec(db_session, 833012, "REC-EFIN/PLANSTUCK",
                      [{"price": TP1, "close_percent": "99.999"}],
                      open_size="0.00")
    rec.native_order_kind = "PLAN"
    rec.native_acceptance_revision = "rev-plan-stuck"
    rec.entry_plan_terms = {
        "legs": [{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                  "price_to": None}],
        "close_interval_ms": None, "close_inclusive": True}
    effect = {"id": "target-1", "position": 3, "kind": "TARGET",
              "price": TP1, "leg": None, "target": 1,
              "unfilled_at_stop": [], "stop_exception": None,
              "close_share": "99.999", "final_candle": None}
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="ACTIVATED",
                            event_data={"mode": "NATIVE_PLAN",
                                        "revision": "rev-plan-stuck",
                                        "price": ENTRY,
                                        "plan_effect": {
                                            "id": "fill-1", "position": 1,
                                            "kind": "FILL", "price": ENTRY,
                                            "leg": 0, "target": None,
                                            "close_share": None},
                                        "entry_basis": ENTRY,
                                        "funded_share": "100"}),
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1),
                                        "mode": "NATIVE_PLAN"}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "mode": "NATIVE_PLAN",
                                        "revision": "rev-plan-stuck",
                                        "plan_effect": effect,
                                        "result_basis": "WEIGHTED_EXITS",
                                        "weighted_price_return_pct": "1.7524",
                                        "entry_basis": ENTRY,
                                        "funded_share": "100"}),
    ])
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    close = [e for e in _events(db_session, rec.id)
             if e.event_type == "FINAL_CLOSE"]
    assert len(close) == 1
    assert close[0].event_data["mode"] == "NATIVE_PLAN"
    assert close[0].event_data["revision"] == "rev-plan-stuck"
    assert close[0].event_data["result_basis"] == "WEIGHTED_EXITS"
    assert close[0].event_data["weighted_price_return_pct"] == "1.7524"


@pytest.mark.asyncio
async def test_time_based_close_checks_stuck_evidence(db_session, monkeypatch):
    _user, rec = _rec(db_session, 833013, "REC-EFIN/TIME",
                      [{"price": None, "close_percent": "99.999"}],
                      open_size="0.00")
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP1_HIT",
        event_data={"mode": "AUTO"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.close_recommendation_async(
        rec.id, None, Decimal(STOP), db_session, "TIME_BASED_CLOSE",
        rebuild_alerts=False)
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    types = [e.event_type for e in _events(db_session, rec.id)]
    assert types.count("LEGACY_SETTLEMENT_UNPROVEN") == 1
    assert "FINAL_CLOSE" not in types


@pytest.mark.asyncio
async def test_native_ordinary_null_target_uses_recorded_partial(db_session):
    _user, rec = _rec(db_session, 833014, "REC-EFIN/NULNAT", [None],
                      open_size="0.00")
    rec.native_order_kind = "LIMIT"
    rec.native_acceptance_revision = "rev-null-native"
    rec.profit_stop_active = False
    rec.profit_stop_mode = "NONE"
    db_session.add_all([
        RecommendationEvent(recommendation_id=rec.id, event_type="TP1_HIT",
                            event_data={"price": float(TP1),
                                        "mode": "NATIVE_LIMIT",
                                        "revision": "rev-null-native",
                                        "sequence": 7}),
        RecommendationEvent(recommendation_id=rec.id, event_type="PARTIAL",
                            event_data={"price": float(TP1),
                                        "original_close_percent": "99.999",
                                        "mode": "NATIVE_LIMIT",
                                        "revision": "rev-null-native",
                                        "sequence": 7, "target_index": 1}),
    ])
    db_session.commit()
    life = _life()
    applied = await life._stage_native_ordinary_exits(
        db_session, rec, "rev-null-native", {}, "2026-12-24T09:00:00+00:00",
        "digest", (), SimpleNamespace(sequence=0),
        lambda obs: {}, lambda **kw: [])
    assert applied is True
    close = [e for e in _events(db_session, rec.id)
             if e.event_type == "FINAL_CLOSE"]
    assert len(close) == 1
    assert close[0].event_data["original_close_percent"] == "99.999"
    assert close[0].event_data["result_basis"] == "WEIGHTED_EXITS"
