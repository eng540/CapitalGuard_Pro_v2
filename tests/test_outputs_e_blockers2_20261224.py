"""Reviewer final HOLD on d767a3c3, two blockers:

1) LIMIT shared settlement builder filled the missing share from the
   arithmetic difference with no evidence: stored 0.00, target [null]
   and hit-price proof alone recorded 100% and a weighted return in
   both native paths (recovery and repeat callback); a documented
   99.999% partial at another price attributed 0.001% to the settle
   price. No share and no weighted return without evidence for both;
   absent that, one explicit unproven state, no FINAL_CLOSE, still
   ACTIVE. Matching, missing and conflicting cases in both paths.
2) PLAN accepted proof with a 1% share for a 99.999% target and
   recorded FINAL_CLOSE at 1% with return 2.5263. Share must match
   the written level and the result contract must recompute from the
   evidenced exits; conflict is one unproven state, no FINAL_CLOSE,
   still ACTIVE.

Reviewer case prices: entry 1900, stop 1850, TP1 recorded 1948,
conflicting partial price 1930.

Follow-up HOLD (16136368): LIMIT written/documented 99.999% beside a
recorded hit amount of 1% still saved 99.999% and a return in both
paths — precedence selected a source instead of requiring agreement.
PLAN exits restating basis 1800 / funded 1% after a documented fill
at 1900 / 100%, or with exit share fields 50 beside 1, still closed.
Share sources must all agree; basis/funded bind to the documented
fills; every exit share field is verified. Conflict is one unproven
state, no FINAL_CLOSE, no return.

Grouped HOLD (fdf49114): a negative hit amount was ignored; a 0.001%
partial tied to a 99.999% hit counted as an independent exit while a
sound dust partial storing 33.33% was refused; PLAN closed with no
fill (or TARGET as the fill) and accepted WEIGHTED_EXITS at a first
50% exit; the follower SOURCE_CLOSED notice showed the last-exit
return as the result while the record stored it unavailable.
"""
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.position_returns import (
    close_fields_from_exits, recorded_recommendation_result,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1, OTHER = "1900", "1850", "1948", "1930"
REVISION = "rev-blockers2"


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


def _life():
    notices = []
    outbox = SimpleNamespace(
        enqueue_operation=lambda *a, **k: notices.append(a))
    life = LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)
    life._commit_and_dispatch = AsyncMock(
        side_effect=lambda s, obj, **kw: s.commit())
    life._send_reply = AsyncMock()
    return life


def _events(session, rec_id, event_type):
    return [e for e in session.query(RecommendationEvent).filter(
        RecommendationEvent.recommendation_id == rec_id).order_by(
        RecommendationEvent.id) if e.event_type == event_type]


# --- Blocker 1: LIMIT, no arithmetic share in either native path ---

def _limit_rec(session, tg_id, ref, *, targets, partial=None,
               tp_amount=None, tp_extra=None, partial_extra=None,
               final_index=1, extra_partials=None):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="ETHUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP), targets=targets,
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal("0.00"),
        native_order_kind="LIMIT", native_acceptance_revision=REVISION,
        profit_stop_active=False, profit_stop_mode="NONE")
    session.add(rec)
    session.flush()
    tp_data = {"price": float(TP1), "mode": "NATIVE_LIMIT"}
    if tp_amount is not None:
        tp_data["amount"] = tp_amount
    tp_data.update(tp_extra or {})
    events = [RecommendationEvent(
        recommendation_id=rec.id, event_type=f"TP{final_index}_HIT",
        event_data=tp_data)]
    if partial is not None:
        price, share = partial
        data = {"price": float(price), "mode": "NATIVE_LIMIT",
                "revision": REVISION, **(partial_extra or {})}
        if share is not None:
            data["original_close_percent"] = share
        events.append(RecommendationEvent(
            recommendation_id=rec.id, event_type="PARTIAL",
            event_data=data))
    for price, share, extra in extra_partials or []:
        data = {"price": float(price), "mode": "NATIVE_LIMIT",
                "revision": REVISION, **(extra or {})}
        if share is not None:
            data["original_close_percent"] = share
        events.append(RecommendationEvent(
            recommendation_id=rec.id, event_type="PARTIAL",
            event_data=data))
    session.add_all(events)
    session.commit()
    return rec


async def _run_both_paths(session, monkeypatch, life, make_rec,
                          final_index=1):
    """Same stored state through callback and recovery; returns both."""
    callback_rec = make_rec("CB")
    recovery_rec = make_rec("REC")
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(session))
    await life.process_tp_hit_event(
        callback_rec.id, final_index, Decimal(TP1))
    await life.process_tp_hit_event(
        callback_rec.id, final_index, Decimal(TP1))
    applied = await life._stage_native_ordinary_exits(
        session, recovery_rec, REVISION, {},
        "2026-12-24T10:04:00+00:00", "digest", (),
        SimpleNamespace(sequence=0), lambda obs: {}, lambda **kw: [])
    assert applied is True
    session.commit()
    session.expire_all()
    return callback_rec.id, recovery_rec.id


def _assert_unproven(session, rec_ids):
    for rec_id in rec_ids:
        fresh = session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.ACTIVE
        assert fresh.exit_price is None
        assert _events(session, rec_id, "FINAL_CLOSE") == []
        assert len(_events(
            session, rec_id, "LEGACY_SETTLEMENT_UNPROVEN")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    # Hit price alone, [null] target: no share evidence at all.
    ("missing", dict(targets=[None])),
    # Documented 99.999% at another price proves no 0.001% at 1948.
    ("conflicting-price", dict(
        targets=[None], partial=(OTHER, "99.999"))),
    # Written 99.999% but the only documented exit is that share at
    # another price: appending it again over-allocates the position.
    ("conflicting-written", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(OTHER, "99.999"))),
    # Documented partial far from the whole position, [null] target:
    # the missing allocation is not invented to reach 100%.
    ("partial-only", dict(targets=[None], partial=(TP1, "50"))),
    # Written share alone far from the whole position while the
    # stored size is 0.00: the rest is unevidenced.
    ("written-partial-only", dict(
        targets=[{"price": TP1, "close_percent": "50"}])),
])
async def test_limit_unproven_share_never_closes_either_path(
        db_session, monkeypatch, label, kwargs):
    base = 836000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB2/{label}-{suffix}", **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs,share", [
    # Matching documented exit counted once (accepted parity case).
    ("matching-partial", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1}), "99.999"),
    # Written share is the evidence; no partial needed.
    ("written", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}]), "99.999"),
    # Evidenced remainder: documented 99.999% at 1930 plus a recorded
    # final-target amount of 0.001% at the settle price.
    ("evidenced-remainder", dict(
        targets=[None], partial=(OTHER, "99.999"),
        tp_amount="0.001"), "0.001"),
])
async def test_limit_evidenced_share_closes_same_record_both_paths(
        db_session, monkeypatch, label, kwargs, share):
    base = 837000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB2/{label}-{suffix}", **kwargs))
    closes = []
    for rec_id in rec_ids:
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        assert Decimal(str(fresh.exit_price)) == Decimal(TP1)
        rows = _events(db_session, rec_id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["original_close_percent"] == share
        assert rows[0].event_data["result_basis"] == "WEIGHTED_EXITS"
        assert _events(db_session, rec_id, "LEGACY_SETTLEMENT_UNPROVEN") == []
        closes.append(rows[0].event_data)
    assert closes[0] == closes[1]


# --- Blocker 2: PLAN share and result-contract consistency ---

def _plan_proof(**overrides):
    proof = {
        "price": TP1,
        "mode": "NATIVE_PLAN",
        "revision": REVISION,
        "plan_effect": {
            "id": "target-1", "position": 3, "kind": "TARGET",
            "price": TP1, "leg": None, "target": 1,
            "unfilled_at_stop": [], "stop_exception": None,
            "close_share": "99.999", "final_candle": None},
        "result_basis": "WEIGHTED_EXITS",
        "weighted_price_return_pct": "2.5263",
        "entry_basis": ENTRY,
        "funded_share": "100",
    }
    proof.update(overrides)
    return proof


def _incomplete(proof):
    """An intermediate exit as the plan writer records it: incomplete
    classification, no weighted value."""
    proof["result_basis"] = "EXITS_INCOMPLETE"
    proof.pop("weighted_price_return_pct", None)
    return proof


def _plan_terms(legs):
    return {"legs": legs, "close_interval_ms": None,
            "close_inclusive": True}


def _plan_rec(session, tg_id, ref, proofs, *, targets=None, final_index=1,
              fill=None, fills=None, plan_terms=None):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="ETHUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=targets or [{"price": TP1, "close_percent": "99.999"}],
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal("0.00"),
        native_order_kind="PLAN", native_acceptance_revision=REVISION,
        entry_plan_terms=(None if plan_terms is False else
                          plan_terms if plan_terms is not None
                          else _plan_terms(
            [{"kind": "LIMIT", "price": ENTRY, "weight": "100",
              "price_to": None}])))
    session.add(rec)
    session.flush()
    if fills is None:
        if fill is None:
            fill = {"entry_basis": ENTRY, "funded_share": "100"}
        fills = [("ACTIVATED", fill)] if fill else []
    for event_type, fill_data in fills:
        session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type=event_type,
            event_data={"mode": "NATIVE_PLAN", "revision": REVISION,
                        "price": ENTRY,
                        "plan_effect": {"id": "fill-1", "position": 1,
                                        "kind": "FILL", "price": ENTRY,
                                        "leg": 0, "target": None,
                                        "close_share": None},
                        **fill_data}))
        session.flush()
    session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type=f"TP{final_index}_HIT",
        event_data={"price": float(TP1), "mode": "NATIVE_PLAN"}))
    for proof in proofs:
        session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type="PARTIAL",
            event_data=proof))
    session.commit()
    return rec


@pytest.mark.asyncio
@pytest.mark.parametrize("label,proofs", [
    # Reviewer case: 1% proof share, 99.999% written target.
    ("share-1", [_plan_proof(plan_effect={
        **_plan_proof()["plan_effect"], "close_share": "1"})]),
    # Correct share, return that does not follow from the evidence.
    ("weighted-wrong", [_plan_proof(weighted_price_return_pct="9.8754")]),
    # Correct share/return, restated lifecycle share conflicts.
    ("lifecycle-conflict", [_plan_proof(lifecycle_close_percent="1")]),
    # Correct share/return, stated remaining size conflicts with the
    # stored 0.00 stuck row.
    ("remaining-conflict", [_plan_proof(notice_remaining_pct="50.00")]),
    # A conflicting candidate after a matching one is not skipped.
    ("conflicting-candidate", [
        _plan_proof(),
        _plan_proof(plan_effect={
            **_plan_proof()["plan_effect"], "close_share": "1"}),
    ]),
    # Funded share outside the contract.
    ("funded-invalid", [_plan_proof(funded_share="0")]),
    # A foreign-revision partial beside a matching proof is a
    # conflicting allocation, not ignored while the rest totals 100%.
    ("foreign-partial", [
        _plan_proof(revision="rev-plan-old"),
        _plan_proof(),
    ]),
])
async def test_plan_inconsistent_share_or_result_is_unproven(
        db_session, monkeypatch, label, proofs):
    tg_id = 838000 + sum(label.encode()) % 800
    rec = _plan_rec(db_session, tg_id, f"REC-EB2/PLAN-{label}", proofs)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))

    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_matching_share_and_result_closes(db_session, monkeypatch):
    rec = _plan_rec(db_session, 839001, "REC-EB2/PLAN-OK", [_plan_proof()])
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["original_close_percent"] == "99.999"
    assert closes[0].event_data["weighted_price_return_pct"] == "2.5263"
    fresh.events = closes
    assert recorded_recommendation_result(fresh) == (
        True, Decimal("2.5263"))


@pytest.mark.asyncio
async def test_plan_multi_target_weighted_recomputes_from_all_exits(
        db_session, monkeypatch):
    """TP1 50% at 1925 and TP2 50% at 1948, entry basis 1900:
    weighted = ((25/1900)*50 + (48/1900)*50) / 100 = 1.9211."""
    targets = [{"price": "1925", "close_percent": "50"},
               {"price": TP1, "close_percent": "50"}]
    first = _incomplete(_plan_proof(
        price="1925",
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-1",
                     "position": 2, "price": "1925", "target": 1,
                     "close_share": "50"}))
    final = _plan_proof(
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-2",
                     "position": 3, "target": 2, "close_share": "50"},
        weighted_price_return_pct="1.9211")
    rec = _plan_rec(db_session, 839002, "REC-EB2/PLAN-MULTI",
                    [first, final], targets=targets, final_index=2)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["original_close_percent"] == "50"
    assert closes[0].event_data["weighted_price_return_pct"] == "1.9211"


@pytest.mark.asyncio
async def test_plan_dust_lifecycle_share_from_partial_writer_closes(
        db_session, monkeypatch):
    """Written 66.667 + 33.333: the partial writer stored 33.33 open
    before the final target, so it recorded lifecycle 33.33 for the
    written 33.333% share. That exact writer amount is consistent
    proof, not a conflict; weighted recomputes to 1.7193."""
    targets = [{"price": "1925", "close_percent": "66.667"},
               {"price": TP1, "close_percent": "33.333"}]
    first = _incomplete(_plan_proof(
        price="1925",
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-1",
                     "position": 2, "price": "1925", "target": 1,
                     "close_share": "66.667"}))
    final = _plan_proof(
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-2",
                     "position": 3, "target": 2, "close_share": "33.333"},
        lifecycle_close_percent=33.33,
        weighted_price_return_pct="1.7193")
    rec = _plan_rec(db_session, 839003, "REC-EB2/PLAN-DUST",
                    [first, final], targets=targets, final_index=2)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["original_close_percent"] == "33.333"
    assert closes[0].event_data["weighted_price_return_pct"] == "1.7193"
    assert _events(db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN") == []


# --- Reviewer HOLD on e1fad294: share-source conflicts, both paths ---

@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    # Written 99.999% beside a recorded hit amount of 1%: neither
    # source is silently preferred over the other.
    ("written-vs-hit", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_amount="1")),
    # Documented partial 99.999% at the settle price beside a hit
    # amount of 1% ([null] written share): same conflict.
    ("partial-vs-hit", dict(
        targets=[None], partial=(TP1, "99.999"), tp_amount="1")),
    # Written and documented 99.999% together still conflict with 1%.
    ("written-partial-vs-hit", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "99.999"), tp_amount="1")),
    # Hit amount matches, its stored-scale lifecycle amount does not.
    ("hit-lifecycle-conflict", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_amount="99.999",
        tp_extra={"lifecycle_close_percent": "1"})),
    # Scalar commit: declared 99.999%, partial amount 1% where the
    # writer would record min(99.999, stored 100) = 99.999%.
    ("scalar-partial-conflict", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_extra={"scalar_target_commit": {
            "price": TP1, "declared_close_percent": "99.999",
            "partial_close_percent": "1"}})),
    # The documented partial's own share fields conflict.
    ("partial-fields-conflict", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"lifecycle_close_percent": "1"})),
    # Remaining-share field of the partial / hit conflicts too.
    ("partial-remaining-conflict", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"remaining_close_percent": "1"})),
    ("hit-remaining-conflict", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_extra={"remaining_close_percent": "1"})),
    # Stated remaining size after the partial is not the stored 0.00.
    ("partial-notice-conflict", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"notice_remaining_pct": "50.00"})),
    ("partial-remaining-open-conflict", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"remaining_open_size_percent": "50.00"})),
])
async def test_limit_share_conflict_is_unproven_either_path(
        db_session, monkeypatch, label, kwargs):
    base = 840000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB3/{label}-{suffix}", **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs,share,final_index", [
    # Written, documented and recorded amounts all agree.
    ("all-agree", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "99.999"), tp_amount="99.999",
        tp_extra={"lifecycle_close_percent": "99.999",
                  "revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1}), "99.999", 1),
    # Dust boundary: written final 33.333% after a documented
    # 66.667% exit; the writer's stored-scale amount is 33.33%.
    ("dust-lifecycle", dict(
        targets=[{"price": "1925", "close_percent": "66.667"},
                 {"price": TP1, "close_percent": "33.333"}],
        partial=("1925", "66.667"), tp_amount="33.333",
        tp_extra={"lifecycle_close_percent": "33.33"},
        final_index=2), "33.333", 2),
])
async def test_limit_agreeing_share_sources_close_either_path(
        db_session, monkeypatch, label, kwargs, share, final_index):
    base = 841000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB3/{label}-{suffix}", **kwargs),
        final_index=final_index)
    closes = []
    for rec_id in rec_ids:
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        rows = _events(db_session, rec_id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["original_close_percent"] == share
        assert rows[0].event_data["result_basis"] == "WEIGHTED_EXITS"
        assert _events(db_session, rec_id, "LEGACY_SETTLEMENT_UNPROVEN") == []
        closes.append(rows[0].event_data)
    assert closes[0] == closes[1]


def test_settlement_builder_conflict_carries_no_weighted_result():
    """Follower/personal consistency: a conflicting share source
    yields no exits ledger, so their accepted close can only store
    the result as unavailable — never a weighted return."""
    def event(event_id, event_type, data):
        return SimpleNamespace(id=event_id, event_type=event_type,
                               event_data=data)

    written = [{"price": TP1, "close_percent": "99.999"}]
    # Personal: recorded amount 1% against the written 99.999%.
    personal = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "TP1_HIT", {"price": TP1, "amount": "1"})],
        1, Decimal(TP1), partial_event_types=("MANUAL_PARTIAL_CLOSE",),
        prior_target_hits=True, recorded_amount_first=True)
    assert personal["conflict"] is True
    assert personal["proven"] is False
    assert personal["exits"] == []
    assert close_fields_from_exits(
        Decimal(ENTRY), "LONG", personal["exits"])["pnl_percentage"] is None
    # Follower: documented 99.999% partial at the settle price
    # against a recorded hit amount of 1%.
    follower = LifecycleService._stuck_settlement_ledger(
        [None],
        [event(1, "SOURCE_PARTIAL",
               {"price": TP1, "original_close_percent": "99.999"}),
         event(2, "TP1_HIT", {"price": TP1, "amount": "1"})],
        1, Decimal(TP1),
        partial_event_types=("SOURCE_PARTIAL", "MANUAL_PARTIAL_CLOSE"))
    assert follower["conflict"] is True
    assert follower["proven"] is False
    assert follower["exits"] == []
    # Matching personal amount still proves the same ledger.
    matching = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "TP1_HIT", {"price": TP1, "amount": "99.999"})],
        1, Decimal(TP1), partial_event_types=("MANUAL_PARTIAL_CLOSE",),
        prior_target_hits=True, recorded_amount_first=True)
    assert matching["conflict"] is False
    assert matching["proven"] is True
    assert matching["final_share"] == Decimal("99.999")
    # An earlier conflicting hit amount is not overwritten by a
    # later bare/agreeing hit record.
    duplicate = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "TP1_HIT", {"price": TP1, "amount": "1"}),
         event(2, "TP1_HIT", {"price": TP1, "amount": "99.999"})],
        1, Decimal(TP1))
    assert duplicate["conflict"] is True
    assert duplicate["proven"] is False
    assert duplicate["exits"] == []


# --- Reviewer HOLD on e1fad294: PLAN basis/funded/share per exit ---

def _plan_multi_proofs():
    first = _incomplete(_plan_proof(
        price="1925",
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-1",
                     "position": 2, "price": "1925", "target": 1,
                     "close_share": "50"}))
    final = _plan_proof(
        plan_effect={**_plan_proof()["plan_effect"], "id": "target-2",
                     "position": 3, "target": 2, "close_share": "50"},
        weighted_price_return_pct="1.9211")
    return first, final


_PLAN_MULTI_TARGETS = [{"price": "1925", "close_percent": "50"},
                       {"price": TP1, "close_percent": "50"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,mutate", [
    # Reviewer case: basis 1900 -> 1800 and funded 100% -> 1%
    # between exits, weighted restated on the new basis (7.5833).
    ("basis-and-funded-change", lambda first, final: final.update(
        entry_basis="1800", funded_share="1",
        weighted_price_return_pct="7.5833")),
    ("basis-change-only", lambda first, final: final.update(
        entry_basis="1800", weighted_price_return_pct="7.5833")),
    ("funded-change-only", lambda first, final: final.update(
        funded_share="1")),
    # Share fields of the earlier exit conflict with its level.
    ("prior-lifecycle-conflict", lambda first, final: first.update(
        lifecycle_close_percent="1")),
    ("prior-original-conflict", lambda first, final: first.update(
        original_close_percent="1", lifecycle_close_percent="50")),
    ("prior-amount-conflict", lambda first, final: first.update(
        amount="1")),
    ("prior-notice-conflict", lambda first, final: first.update(
        notice_remaining_pct="1")),
    ("prior-weighted-conflict", lambda first, final: first.update(
        weighted_price_return_pct="9.9999")),
    ("prior-basis-missing", lambda first, final: first.pop("entry_basis")),
    ("prior-funded-missing", lambda first, final: first.pop("funded_share")),
    ("prior-remaining-conflict", lambda first, final: first.update(
        remaining_close_percent="1")),
    ("prior-close-share-conflict", lambda first, final: first.update(
        close_share="1")),
    ("final-amount-conflict", lambda first, final: final.update(
        amount="1")),
    ("final-lifecycle-conflict", lambda first, final: final.update(
        lifecycle_close_percent="1")),
    ("prior-remaining-open-conflict", lambda first, final: first.update(
        remaining_open_size_percent="1")),
    # WEIGHTED_EXITS classification at a first 50% exit, where the
    # ledger is still incomplete.
    ("prior-weighted-classification", lambda first, final: first.update(
        result_basis="WEIGHTED_EXITS")),
    ("prior-weighted-value-incomplete", lambda first, final: first.update(
        weighted_price_return_pct="0.6579")),
    ("prior-result-basis-missing", lambda first, final: first.pop(
        "result_basis")),
])
async def test_plan_multi_exit_inconsistency_is_unproven(
        db_session, monkeypatch, label, mutate):
    first, final = _plan_multi_proofs()
    mutate(first, final)
    tg_id = 842000 + sum(label.encode()) % 800
    rec = _plan_rec(db_session, tg_id, f"REC-EB3/PLAN-{label}",
                    [first, final], targets=_PLAN_MULTI_TARGETS,
                    final_index=2)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_multi_exit_consistent_fields_close(
        db_session, monkeypatch):
    """Same basis/funded in both exits and every restated share
    field at the writer's amount: the matching 1.9211% closes."""
    first, final = _plan_multi_proofs()
    first.update(original_close_percent="50",
                 lifecycle_close_percent="50",
                 notice_remaining_pct="50.00")
    final.update(original_close_percent="50",
                 lifecycle_close_percent="50",
                 notice_remaining_pct="0.00")
    rec = _plan_rec(db_session, 843001, "REC-EB3/PLAN-OK",
                    [first, final], targets=_PLAN_MULTI_TARGETS,
                    final_index=2)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["weighted_price_return_pct"] == "1.9211"
    assert closes[0].event_data["entry_basis"] == ENTRY
    assert closes[0].event_data["funded_share"] == "100"
    assert _events(db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("label,proofs,targets,final_index", [
    # Documented fill 1900/100%, every exit restates 1800/1% and
    # the 7.5833% return on that basis: exits agreeing with each
    # other never override the fills.
    ("fill-vs-exits", None, _PLAN_MULTI_TARGETS, 2),
    # Single final proof against the documented fill.
    ("fill-vs-final", [_plan_proof(
        entry_basis="1800", funded_share="1",
        weighted_price_return_pct="8.2221")], None, 1),
])
async def test_plan_basis_funded_bound_to_documented_fill(
        db_session, monkeypatch, label, proofs, targets, final_index):
    if proofs is None:
        first, final = _plan_multi_proofs()
        for proof in (first, final):
            proof.update(entry_basis="1800", funded_share="1")
        first["weighted_price_return_pct"] = "3.4722"
        final["weighted_price_return_pct"] = "7.5833"
        proofs = [first, final]
    tg_id = 844000 + sum(label.encode()) % 800
    rec = _plan_rec(
        db_session, tg_id, f"REC-EB3/PLAN-{label}", proofs,
        targets=targets, final_index=final_index,
        fill={"entry_basis": ENTRY, "funded_share": "100"})
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, final_index, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, final_index, Decimal(TP1))

    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_matching_documented_fill_closes(
        db_session, monkeypatch):
    first, final = _plan_multi_proofs()
    rec = _plan_rec(
        db_session, 845001, "REC-EB3/PLAN-FILL-OK", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2,
        fill={"entry_basis": ENTRY, "funded_share": "100"})
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["weighted_price_return_pct"] == "1.9211"


@pytest.mark.asyncio
async def test_plan_non_fill_effect_recorded_as_fill_is_unproven(
        db_session, monkeypatch):
    """A TARGET effect recorded on the activation row is not a
    documented fill; matching basis/funded beside it proves nothing."""
    first, final = _plan_multi_proofs()
    rec = _plan_rec(
        db_session, 846001, "REC-EB3/PLAN-FILL-KIND", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2,
        fill={"entry_basis": ENTRY, "funded_share": "100",
              "plan_effect": {"kind": "TARGET", "target": 1}})
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))

    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


# --- Grouped HOLD on fdf49114: invalid vs absent, linked partial ---

@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    ("negative-hit-amount", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_amount="-1")),
    ("negative-hit-lifecycle", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_amount="99.999",
        tp_extra={"lifecycle_close_percent": "-1"})),
    ("unparseable-hit-amount", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        tp_amount="not-a-share")),
    ("negative-written-share", dict(
        targets=[{"price": TP1, "close_percent": "-1"}],
        tp_amount="99.999")),
    ("linked-partial-0.001", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "0.001"), tp_amount="99.999")),
    ("linked-partial-lifecycle-0.001", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "99.999"), tp_amount="99.999",
        partial_extra={"lifecycle_close_percent": "0.001"})),
    ("negative-partial-amount", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "99.999"), tp_amount="99.999",
        partial_extra={"amount": "-1"})),
])
async def test_limit_invalid_or_linked_partial_is_unproven_either_path(
        db_session, monkeypatch, label, kwargs):
    base = 847000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB4/{label}-{suffix}", **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs,share,final_index", [
    ("dust-partial-writer-amount", dict(
        targets=[{"price": "1925", "close_percent": "66.667"},
                 {"price": TP1, "close_percent": "33.333"}],
        partial=("1925", "66.667"), tp_amount="33.333",
        tp_extra={"revision": REVISION, "sequence": 7},
        extra_partials=[(TP1, None,
                         {"lifecycle_close_percent": "33.33",
                          "sequence": 7, "target_index": 2})],
        final_index=2), "33.333", 2),
    ("dust-partial-both-scales", dict(
        targets=[{"price": "1925", "close_percent": "66.667"},
                 {"price": TP1, "close_percent": "33.333"}],
        partial=("1925", "66.667"), tp_amount="33.333",
        tp_extra={"revision": REVISION, "sequence": 7},
        extra_partials=[(TP1, "33.333",
                         {"lifecycle_close_percent": "33.33",
                          "sequence": 7, "target_index": 2})],
        final_index=2), "33.333", 2),
])
async def test_limit_sound_dust_partial_closes_either_path(
        db_session, monkeypatch, label, kwargs, share, final_index):
    base = 848000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB4/{label}-{suffix}", **kwargs),
        final_index=final_index)
    for rec_id in rec_ids:
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        rows = _events(db_session, rec_id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["original_close_percent"] == share
        assert rows[0].event_data["result_basis"] == "WEIGHTED_EXITS"
        assert _events(db_session, rec_id, "LEGACY_SETTLEMENT_UNPROVEN") == []


def test_settlement_builder_links_partial_to_its_hit():
    def event(event_id, event_type, data):
        return SimpleNamespace(id=event_id, event_type=event_type,
                               event_data=data)

    written = [{"price": TP1, "close_percent": "99.999"}]
    linked = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "TP1_HIT", {"price": TP1, "amount": "99.999"}),
         event(2, "PARTIAL", {"price": TP1,
                              "original_close_percent": "0.001",
                              "mode": "NATIVE_LIMIT"})],
        1, Decimal(TP1))
    assert linked["conflict"] is True
    assert linked["exits"] == []
    independent = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "PARTIAL", {"price": TP1,
                              "original_close_percent": "0.001",
                              "mode": "NATIVE_LIMIT"}),
         event(2, "TP1_HIT", {"price": TP1, "amount": "99.999"})],
        1, Decimal(TP1))
    assert independent["conflict"] is False
    assert independent["proven"] is True
    negative = LifecycleService._stuck_settlement_ledger(
        written,
        [event(1, "TP1_HIT", {"price": TP1, "amount": "-1"})],
        1, Decimal(TP1))
    assert negative["conflict"] is True
    assert negative["exits"] == []
    dust = LifecycleService._stuck_settlement_ledger(
        [{"price": "1925", "close_percent": "66.667"},
         {"price": TP1, "close_percent": "33.333"}],
        [event(1, "PARTIAL", {"price": "1925",
                              "original_close_percent": "66.667",
                              "mode": "NATIVE_LIMIT"}),
         event(2, "TP2_HIT", {"price": TP1, "amount": "33.333"}),
         event(3, "PARTIAL", {"price": TP1,
                              "lifecycle_close_percent": "33.33",
                              "mode": "NATIVE_LIMIT"})],
        2, Decimal(TP1))
    assert dust["conflict"] is False
    assert dust["proven"] is True
    assert dust["final_share"] == Decimal("33.333")
    assert [row["pct"] for row in dust["exits"]] == [
        Decimal("66.667"), Decimal("33.333")]
    assert dust["append_pct"] == Decimal(0)


# --- Grouped HOLD on fdf49114: PLAN fill and per-step result ---

@pytest.mark.asyncio
@pytest.mark.parametrize("label,mutate,fill", [
    ("missing-fill-foreign-basis", lambda first, final: (
        first.update(entry_basis="1800", funded_share="1"),
        final.update(entry_basis="1800", funded_share="1",
                     weighted_price_return_pct="7.5833")), False),
    ("missing-fill", lambda first, final: None, False),
    ("foreign-revision-fill", lambda first, final: None,
     {"revision": "rev-plan-old", "entry_basis": ENTRY,
      "funded_share": "100"}),
])
async def test_plan_without_valid_fill_is_unproven(
        db_session, monkeypatch, label, mutate, fill):
    first, final = _plan_multi_proofs()
    mutate(first, final)
    tg_id = 849000 + sum(label.encode()) % 800
    rec = _plan_rec(db_session, tg_id, f"REC-EB4/PLAN-{label}",
                    [first, final], targets=_PLAN_MULTI_TARGETS,
                    final_index=2, fill=fill)
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_fill_after_first_exit_is_unproven(
        db_session, monkeypatch):
    first, final = _plan_multi_proofs()
    rec = _plan_rec(db_session, 849901, "REC-EB4/PLAN-LATE-FILL",
                    [first, final], targets=_PLAN_MULTI_TARGETS,
                    final_index=2, fill=False)
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="ACTIVATED",
        event_data={"mode": "NATIVE_PLAN", "revision": REVISION,
                    "price": ENTRY,
                    "plan_effect": {"kind": "FILL", "leg": 0,
                                    "price": ENTRY},
                    "entry_basis": ENTRY, "funded_share": "100"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


# --- Grouped HOLD on fdf49114: follower notice matches the record ---

def _follower(session, tg_id, ref, source_id, *, hit_amount):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.TRADER, first_name="F")
    trade = UserTrade(
        user_id=user.id, public_ref=ref,
        source_recommendation_id=source_id,
        source_type="TRACKED_RECOMMENDATION",
        asset="ETHUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP),
        targets=[{"price": TP1, "close_percent": "99.999"}],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot",
        activated_at=datetime.now(timezone.utc))
    session.add(trade)
    session.flush()
    session.add(UserTradeEvent(
        user_trade_id=trade.id, event_type="TP1_HIT",
        event_data={"price": TP1, "amount": hit_amount, "mode": "AUTO"}))
    session.commit()
    return trade


@pytest.mark.asyncio
@pytest.mark.parametrize("label,hit_amount,available", [
    ("unavailable", "1", False),
    ("available", "99.999", True),
])
async def test_follower_source_closed_notice_matches_record(
        db_session, label, hit_amount, available):
    source = _limit_rec(
        db_session, 850000 + (0 if available else 1),
        f"REC-EB4/FOL-{label}",
        targets=[{"price": TP1, "close_percent": "99.999"}])
    follower = _follower(
        db_session, 850100 + (0 if available else 1),
        f"TRD-EB4/FOL-{label}", source.id, hit_amount=hit_amount)
    life = _life()
    await life._sync_tracked_trades_from_recommendation(
        db_session, source, "SOURCE_CLOSED", {"price": TP1}, mode="AUTO")
    db_session.commit()
    fresh = db_session.get(UserTrade, follower.id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    staged = db_session.info.get(ls_mod.FOLLOWER_NOTICES_KEY) or []
    assert staged
    detail = staged[0][2]
    if available:
        assert fresh.pnl_percentage == Decimal("2.5263")
        assert "النتيجة: <b>2.53%</b>" in detail
    else:
        assert fresh.pnl_percentage is None
        assert "النتيجة غير متاحة" in detail
        assert "2.53" not in detail
