"""Grouped HOLD on 700ddcca (reviewer message 16422), three blockers:

1) LIMIT: a PARTIAL from an older revision was accepted as the sole
   evidence for the current hit's share and closed at 2.5263%; a
   partial from the same revision and sequence at a different price
   was accepted as an independent exit completing 100%. The partial
   must prove its linkage to target, revision, sequence and price.
2) PLAN: fill existence did not prove fill validity — leg 7 of a
   one-leg plan at 2000 above the 1900 buy limit, and a sound 1880
   fill with a recorded 1900 basis, both published 1.9211%. The fill
   is verified against the plan itself and the entry basis / funded
   share are derived from the proven fills before the first exit.
3) Ordinary TP regression: price 0 (recommendation) and None/NaN
   (personal trade) entered the DB session after previously being
   refused before it. The guard is restored for the ordinary event;
   proven stuck recovery stays a separate internal path.

Case prices as in the earlier rounds: entry 1900, stop 1850,
TP1 1948, other price 1930, multi-exit 1925/1948 at 50/50.
"""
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
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_outputs_e_blockers2_20261224 import (
    ENTRY, OTHER, REVISION, STOP, TP1, _assert_unproven, _events, _life,
    _limit_rec, _plan_multi_proofs, _plan_rec, _plan_terms,
    _run_both_paths, _scope_for, _PLAN_MULTI_TARGETS,
)


# --- Blocker 1: LIMIT partial linkage, both native paths ---

@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    # Sole evidence for the current hit's share, older revision.
    ("old-revision-sole", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"revision": "rev-limit-old"})),
    # Same revision and sequence as the hit, different price: not
    # an independent exit completing 100% beside the 0.001% amount.
    ("same-sequence-other-price", dict(
        targets=[None], partial=(OTHER, "99.999"), tp_amount="0.001",
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7})),
    # Native partial at the settle price, hit sequence stated, the
    # partial states none: linkage to this hit is not proved.
    ("final-partial-no-sequence", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7})),
    # Native partial naming a target the plan does not have.
    ("foreign-target", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"target_index": 7})),
    # Price and contract price of the same partial disagree.
    ("price-contract-disagree", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"contract_price": OTHER})),
])
async def test_limit_unlinked_partial_is_unproven_either_path(
        db_session, monkeypatch, label, kwargs):
    base = 851000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB5/{label}-{suffix}", **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
async def test_limit_linked_partial_closes_same_record_both_paths(
        db_session, monkeypatch):
    """Positive control: same target/revision/sequence/price partial
    is the hit's allocation and closes at 2.5263% in both paths."""
    ids = iter([851901, 852401])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB5/LINKED-{suffix}",
            targets=[None], partial=(TP1, "99.999"),
            tp_extra={"revision": REVISION, "sequence": 7},
            partial_extra={"sequence": 7, "target_index": 1}))
    closes = []
    for rec_id in rec_ids:
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        rows = _events(db_session, rec_id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["original_close_percent"] == "99.999"
        assert rows[0].event_data["weighted_price_return_pct"] == "2.5263"
        assert _events(db_session, rec_id, "LEGACY_SETTLEMENT_UNPROVEN") == []
        closes.append(rows[0].event_data)
    assert closes[0] == closes[1]


def test_settlement_builder_foreign_partial_carries_no_result():
    def event(event_id, event_type, data):
        return SimpleNamespace(id=event_id, event_type=event_type,
                               event_data=data)

    foreign = LifecycleService._stuck_settlement_ledger(
        [None],
        [event(1, "TP1_HIT", {"price": TP1, "mode": "NATIVE_LIMIT",
                              "revision": REVISION, "sequence": 7}),
         event(2, "PARTIAL", {"price": TP1, "mode": "NATIVE_LIMIT",
                              "revision": "rev-limit-old", "sequence": 7,
                              "original_close_percent": "99.999"})],
        1, Decimal(TP1), revision=REVISION, native_mode="NATIVE_LIMIT")
    assert foreign["conflict"] is True
    assert foreign["proven"] is False
    assert foreign["exits"] == []
    same_sequence = LifecycleService._stuck_settlement_ledger(
        [None],
        [event(1, "TP1_HIT", {"price": TP1, "mode": "NATIVE_LIMIT",
                              "revision": REVISION, "sequence": 7,
                              "amount": "0.001"}),
         event(2, "PARTIAL", {"price": OTHER, "mode": "NATIVE_LIMIT",
                              "revision": REVISION, "sequence": 7,
                              "original_close_percent": "99.999"})],
        1, Decimal(TP1), revision=REVISION, native_mode="NATIVE_LIMIT")
    assert same_sequence["conflict"] is True
    assert same_sequence["exits"] == []


# --- Blocker 2: PLAN fill verified against the plan, basis derived ---

def _fill(leg=0, price=ENTRY, basis=ENTRY, funded="100", position=1,
          effect_id="fill-1"):
    return {"price": price, "entry_basis": basis, "funded_share": funded,
            "plan_effect": {"id": effect_id, "position": position,
                            "kind": "FILL", "price": price, "leg": leg,
                            "target": None, "close_share": None}}


@pytest.mark.asyncio
@pytest.mark.parametrize("label,fill,terms", [
    # Reviewer case: leg 7 of a one-leg plan, 2000 above the limit.
    ("leg-7-above-limit", _fill(leg=7, price="2000"),
     _plan_terms([{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                   "price_to": None}])),
    # Right leg, price the buy-limit leg does not permit.
    ("price-above-limit", _fill(price="2000"),
     _plan_terms([{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                   "price_to": None}])),
    # Reviewer case: sound range fill at 1880, recorded basis 1900.
    ("range-fill-basis-restated", _fill(price="1880", basis=ENTRY),
     _plan_terms([{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                   "price_to": "1880"}])),
    # Sound CMP fill at 1880, recorded basis 1900.
    ("cmp-fill-basis-restated", _fill(price="1880", basis=ENTRY),
     _plan_terms([{"kind": "CMP", "price": ENTRY, "weight": "100",
                   "price_to": None}])),
    # Fill price absent where the plan must verify it.
    ("fill-price-absent", {"entry_basis": ENTRY, "funded_share": "100",
                           "price": None,
                           "plan_effect": {"kind": "FILL", "leg": 0}},
     _plan_terms([{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                   "price_to": None}])),
])
async def test_plan_invalid_fill_is_unproven(
        db_session, monkeypatch, label, fill, terms):
    first, final = _plan_multi_proofs()
    tg_id = 853000 + sum(label.encode()) % 800
    rec = _plan_rec(db_session, tg_id, f"REC-EB5/PLAN-{label}",
                    [first, final], targets=_PLAN_MULTI_TARGETS,
                    final_index=2, fill=fill, plan_terms=terms)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_range_fill_derived_basis_closes(
        db_session, monkeypatch):
    """Positive control: range fill 1880 derives basis 1880; the
    50/50 exits at 1925/1948 recompute to 3.0053% on that basis."""
    first, final = _plan_multi_proofs()
    for proof in (first, final):
        proof["entry_basis"] = "1880"
    final["weighted_price_return_pct"] = "3.0053"
    rec = _plan_rec(
        db_session, 854001, "REC-EB5/PLAN-RANGE-OK", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2,
        fill=_fill(price="1880", basis="1880"),
        plan_terms=_plan_terms(
            [{"kind": "LIMIT", "price": ENTRY, "weight": "100",
              "price_to": "1880"}]))
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["entry_basis"] == "1880"
    assert closes[0].event_data["weighted_price_return_pct"] == "3.0053"
    assert _events(db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("label,second_basis,closes", [
    # Two proven fills 1900/50 + 1880/50 derive basis 1890, funded
    # 100; exits on 1890 recompute to 2.4603%.
    ("two-leg-derived", "1890", True),
    # The second fill restating 1900 does not follow from the fills.
    ("two-leg-restated", ENTRY, False),
])
async def test_plan_two_leg_basis_derived_from_fills(
        db_session, monkeypatch, label, second_basis, closes):
    first, final = _plan_multi_proofs()
    for proof in (first, final):
        proof["entry_basis"] = "1890"
    # Two fills occupy positions 1-2; the exits follow at 3-4.
    first["plan_effect"]["position"] = 3
    final["plan_effect"]["position"] = 4
    final["weighted_price_return_pct"] = "2.4603"
    rec = _plan_rec(
        db_session, 854100 + (0 if closes else 1),
        f"REC-EB5/PLAN-{label}", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2,
        fills=[("ACTIVATED", _fill(leg=0, price=ENTRY, basis=ENTRY,
                                   funded="50")),
               ("ENTRY_LEG_FILLED",
                _fill(leg=1, price="1880", basis=second_basis,
                      funded="100", position=2, effect_id="fill-2"))],
        plan_terms=_plan_terms(
            [{"kind": "LIMIT", "price": ENTRY, "weight": "50",
              "price_to": None},
             {"kind": "LIMIT", "price": "1880", "weight": "50",
              "price_to": None}]))
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    if closes:
        fresh = db_session.get(Recommendation, rec.id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        rows = _events(db_session, rec.id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["entry_basis"] == "1890"
        assert rows[0].event_data["funded_share"] == "100"
        assert rows[0].event_data["weighted_price_return_pct"] == "2.4603"
    else:
        _assert_unproven(db_session, [rec.id])


# --- Blocker 3: ordinary TP price guard before any session ---

@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-5"),
                                 Decimal("NaN"), None])
async def test_ordinary_rec_tp_bad_price_refused_before_session(
        monkeypatch, bad):
    opened = []
    monkeypatch.setattr(
        ls_mod, "session_scope",
        lambda: opened.append(1) or (_ for _ in ()).throw(
            AssertionError("session opened")))
    life = LifecycleService(None, notifier=None)
    with pytest.raises(ValueError, match="Exit price invalid."):
        await life.process_tp_hit_event(1, 1, bad)
    assert opened == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-5"),
                                 Decimal("NaN"), None])
async def test_ordinary_personal_tp_bad_price_refused_before_session(
        monkeypatch, bad):
    opened = []
    monkeypatch.setattr(
        ls_mod, "session_scope",
        lambda: opened.append(1) or (_ for _ in ()).throw(
            AssertionError("session opened")))
    life = LifecycleService(None, notifier=None)
    with pytest.raises(ValueError, match="Exit price invalid."):
        await life.process_user_trade_tp_hit_event(1, 1, bad)
    assert opened == []


@pytest.mark.asyncio
async def test_stuck_recovery_via_stop_still_settles(db_session,
                                                     monkeypatch):
    """The separate recovery path: a stuck final target reached via
    the stop writer settles at the recorded price, and with no
    provable price saves the explicit unproven state — the restored
    ordinary guard never blocks it."""
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    settled = _limit_rec(
        db_session, 855001, "REC-EB5/STUCK-SL",
        targets=[{"price": TP1, "close_percent": "99.999"}])
    await life.process_sl_hit_event(settled.id, Decimal(STOP))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, settled.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.exit_price)) == Decimal(TP1)

    user = UserRepository(db_session).find_or_create(
        telegram_id=855002, user_type=UserType.ANALYST, first_name="A")
    unprovable = Recommendation(
        public_ref="REC-EB5/STUCK-SL-UNPROVEN", analyst_id=user.id,
        asset="ETHUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP), targets=[None],
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal("0.00"),
        native_order_kind="LIMIT", native_acceptance_revision=REVISION,
        profit_stop_active=False, profit_stop_mode="NONE")
    db_session.add(unprovable)
    db_session.flush()
    db_session.add(RecommendationEvent(
        recommendation_id=unprovable.id, event_type="TP1_HIT",
        event_data={"mode": "NATIVE_LIMIT", "revision": REVISION}))
    db_session.commit()
    await life.process_sl_hit_event(unprovable.id, Decimal(STOP))
    db_session.expire_all()
    fresh = db_session.get(Recommendation, unprovable.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert _events(db_session, unprovable.id, "FINAL_CLOSE") == []
    assert len(_events(
        db_session, unprovable.id, "LEGACY_SETTLEMENT_UNPROVEN")) == 1


@pytest.mark.asyncio
async def test_personal_stuck_recovery_via_stop_still_settles(
        db_session, monkeypatch):
    life = _life()
    life._notify_trade_event = AsyncMock()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    user = UserRepository(db_session).find_or_create(
        telegram_id=855101, user_type=UserType.TRADER, first_name="T")
    trade = UserTrade(
        user_id=user.id, public_ref="TRD-EB5/STUCK-SL", asset="ETHUSDT",
        side="LONG", entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=[{"price": TP1, "close_percent": "99.999"}],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot")
    db_session.add(trade)
    db_session.flush()
    db_session.add(UserTradeEvent(
        user_trade_id=trade.id, event_type="TP1_HIT",
        event_data={"price": TP1, "amount": "99.999", "mode": "AUTO"}))
    db_session.commit()
    await life.process_user_trade_sl_hit_event(trade.id, Decimal(STOP))
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade.id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.close_price)) == Decimal(TP1)
    assert fresh.pnl_percentage == Decimal("2.5263")
