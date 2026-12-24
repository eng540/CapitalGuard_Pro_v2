"""Grouped HOLD on b27f2ee5, remaining LIMIT blocker:

A PARTIAL declaring TP1 staged as the TP2 hit's allocation, and an
empty sequence on both sides treated as a matching sequence, both
closed with a return. Target-identity conflict and invalid sequence
are unproven — ACTIVE, one unproven state, no FINAL_CLOSE/return in
both native paths; the fully documented partial remains.
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import (
    LifecycleService,
)
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
)
from tests.test_outputs_e_blockers2_20261224 import (
    REVISION, TP1, _assert_unproven, _events, _life, _limit_rec,
    _plan_proof, _plan_rec, _run_both_paths, _scope_for,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    # Partial declares TP1, stuck hit is TP2, sequence documented.
    ("target-identity-conflict", dict(
        targets=[{"price": "1925", "close_percent": "0.001"}, None],
        partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1},
        final_index=2)),
    # Empty sequence on both sides is absence, not a match.
    ("empty-sequence-both", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": ""},
        partial_extra={"sequence": "", "target_index": 1})),
    # Blank sequence on both sides likewise.
    ("blank-sequence-both", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": "  "},
        partial_extra={"sequence": "  ", "target_index": 1})),
    # Negative sequence on both sides is invalid, not a match.
    ("negative-sequence-both", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": -7},
        partial_extra={"sequence": -7, "target_index": 1})),
    # Textual sequence on both sides is not the recorded integer.
    ("string-sequence-both", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": "7"},
        partial_extra={"sequence": "7", "target_index": 1})),
    # Identity fields disagreeing within the partial row.
    ("partial-identity-fields-conflict", dict(
        targets=[{"price": "1925", "close_percent": "0.001"}, None],
        partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 2, "target": 1},
        final_index=2)),
    # The TP2 hit row itself declaring TP1.
    ("hit-identity-conflict", dict(
        targets=[{"price": "1925", "close_percent": "0.001"}, None],
        partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7,
                  "target_index": 1},
        partial_extra={"sequence": 7, "target_index": 2},
        final_index=2)),
])
async def test_limit_identity_or_sequence_conflict_unproven(
        db_session, monkeypatch, label, kwargs):
    final_index = kwargs.pop("final_index", 1)
    base = 859000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB7/{label}-{suffix}",
            final_index=final_index, **kwargs),
        final_index=final_index)
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
async def test_limit_documented_partial_still_closes(
        db_session, monkeypatch):
    ids = iter([859901, 860401])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB7/DOCUMENTED-{suffix}",
            targets=[None], partial=(TP1, "99.999"),
            tp_extra={"revision": REVISION, "sequence": 7},
            partial_extra={"sequence": 7, "target_index": 1}))
    for rec_id in rec_ids:
        fresh = db_session.get(Recommendation, rec_id)
        assert fresh.status == RecommendationStatusEnum.CLOSED
        rows = _events(db_session, rec_id, "FINAL_CLOSE")
        assert len(rows) == 1
        assert rows[0].event_data["weighted_price_return_pct"] == "2.5263"


def test_prior_target_partial_and_zero_sequence_remain():
    """Positive controls at the ledger: a TP1 partial before the
    TP2 hit at its own price is an independent exit, and sequence
    0 is a valid stated sequence on both sides."""
    def event(event_id, event_type, data):
        return SimpleNamespace(id=event_id, event_type=event_type,
                               event_data=data)

    prior = LifecycleService._stuck_settlement_ledger(
        [{"price": "1925", "close_percent": "50"},
         {"price": TP1, "close_percent": "50"}],
        [event(1, "PARTIAL",
               {"price": 1925, "mode": "NATIVE_LIMIT",
                "revision": REVISION, "sequence": 5,
                "original_close_percent": "50", "target_index": 1}),
         event(2, "TP2_HIT",
               {"price": 1948, "mode": "NATIVE_LIMIT",
                "revision": REVISION, "sequence": 7, "amount": "50"})],
        2, Decimal(TP1), revision=REVISION, native_mode="NATIVE_LIMIT")
    assert prior["conflict"] is False
    assert prior["proven"] is True
    zero = LifecycleService._stuck_settlement_ledger(
        [None],
        [event(1, "TP1_HIT",
               {"price": 1948, "mode": "NATIVE_LIMIT",
                "revision": REVISION, "sequence": 0}),
         event(2, "PARTIAL",
               {"price": 1948, "mode": "NATIVE_LIMIT",
                "revision": REVISION, "sequence": 0,
                "original_close_percent": "99.999",
                "target_index": 1})],
        1, Decimal(TP1), revision=REVISION, native_mode="NATIVE_LIMIT")
    assert zero["conflict"] is False
    assert zero["proven"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    ("hit-target-true", dict(
        tp_extra={"revision": REVISION, "sequence": 7,
                  "target_index": True},
        partial_extra={"sequence": 7, "target_index": 1})),
    ("hit-target-text", dict(
        tp_extra={"revision": REVISION, "sequence": 7, "target": "1"},
        partial_extra={"sequence": 7, "target_index": 1})),
    ("partial-target-true", dict(
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": True})),
    ("partial-target-float", dict(
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1.0})),
    # Every identity field, not only target_index: plan_effect.target
    # and a valid field beside a non-integer one alike.
    ("hit-plan-effect-true", dict(
        tp_extra={"revision": REVISION, "sequence": 7,
                  "plan_effect": {"kind": "TARGET", "target": True}},
        partial_extra={"sequence": 7, "target_index": 1})),
    ("hit-mixed-valid-float", dict(
        tp_extra={"revision": REVISION, "sequence": 7,
                  "target_index": 1, "target": 1.0},
        partial_extra={"sequence": 7, "target_index": 1})),
    ("partial-target-field-true", dict(
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target": True})),
    ("partial-plan-effect-float", dict(
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1,
                       "plan_effect": {"kind": "TARGET",
                                       "target": 1.0}})),
    ("partial-mixed-valid-true", dict(
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": 1,
                       "target": True})),
])
async def test_limit_noninteger_target_identity_unproven(
        db_session, monkeypatch, label, kwargs):
    base = 861000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB7/{label}-{suffix}",
            targets=[None], partial=(TP1, "99.999"), **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    ("null-index-target1-tp2", dict(
        targets=[{"price": "1925", "close_percent": "0.001"}, None],
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": None,
                       "target": 1},
        final_index=2)),
    ("null-index-target0-tp1", dict(
        targets=[None],
        tp_extra={"revision": REVISION, "sequence": 7},
        partial_extra={"sequence": 7, "target_index": None,
                       "target": 0})),
])
async def test_limit_null_identity_does_not_hide_target(
        db_session, monkeypatch, label, kwargs):
    final_index = kwargs.pop("final_index", 1)
    base = 862000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB7/{label}-{suffix}",
            partial=(TP1, "99.999"), final_index=final_index,
            **kwargs),
        final_index=final_index)
    _assert_unproven(db_session, rec_ids)


def test_prior_hit_noninteger_identity_unproven():
    """A prior TP1 hit stating true/1.0 as its identity conflicts
    the whole ledger even when the final TP2 hit and both partials
    are fully documented."""
    def event(event_id, event_type, data):
        return SimpleNamespace(id=event_id, event_type=event_type,
                               event_data=data)

    for identity in (True, 1.0, "1"):
        ledger = LifecycleService._stuck_settlement_ledger(
            [{"price": "1925", "close_percent": "50"},
             {"price": TP1, "close_percent": "50"}],
            [event(1, "TP1_HIT",
                   {"price": 1925, "mode": "NATIVE_LIMIT",
                    "revision": REVISION, "sequence": 5,
                    "target_index": identity}),
             event(2, "PARTIAL",
                   {"price": 1925, "mode": "NATIVE_LIMIT",
                    "revision": REVISION, "sequence": 5,
                    "original_close_percent": "50",
                    "target_index": 1}),
             event(3, "TP2_HIT",
                   {"price": 1948, "mode": "NATIVE_LIMIT",
                    "revision": REVISION, "sequence": 7,
                    "amount": "50"})],
            2, Decimal(TP1), revision=REVISION,
            native_mode="NATIVE_LIMIT")
        assert ledger["conflict"] is True
        assert ledger["proven"] is False
        assert ledger["exits"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("label,proof,hit_identity", [
    ("proof-index-true", _plan_proof(target_index=True), None),
    ("proof-target-float", _plan_proof(target=1.0), None),
    ("proof-effect-true", _plan_proof(plan_effect={
        **_plan_proof()["plan_effect"], "target": True}), None),
    ("hit-index-true", _plan_proof(), True),
    ("hit-target-float", _plan_proof(), 1.0),
])
async def test_plan_noninteger_target_identity_unproven(
        db_session, monkeypatch, label, proof, hit_identity):
    tg_id = 863000 + sum(label.encode()) % 400
    rec = _plan_rec(db_session, tg_id, f"REC-EB7/PLAN-{label}", [proof])
    if hit_identity is not None:
        hit = next(
            e for e in db_session.query(RecommendationEvent).filter_by(
                recommendation_id=rec.id)
            if e.event_type == "TP1_HIT")
        key = "target_index" if hit_identity is True else "target"
        hit.event_data = {**hit.event_data, key: hit_identity}
        db_session.commit()
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
@pytest.mark.parametrize("label,event_type,data", [
    ("tp1-plan-effect-true", "TP1_HIT",
     {"price": 1925, "mode": "NATIVE_PLAN",
      "plan_effect": {"kind": "TARGET", "target": True}}),
    ("tp1-plan-effect-target2", "TP1_HIT",
     {"price": 1925, "mode": "NATIVE_PLAN",
      "plan_effect": {"kind": "TARGET", "target": 2}}),
    ("tp2-duplicate-float", "TP2_HIT",
     {"price": float(TP1), "mode": "NATIVE_PLAN", "target": 2.0}),
])
async def test_plan_every_hit_identity_audited(
        db_session, monkeypatch, label, event_type, data):
    from capitalguard.application.services import lifecycle_service as ls
    from capitalguard.infrastructure.db.models import RecommendationEvent
    from tests.test_outputs_e_blockers2_20261224 import (
        _plan_multi_proofs, _plan_rec, _scope_for,
        _PLAN_MULTI_TARGETS,
    )
    first, final = _plan_multi_proofs()
    rec = _plan_rec(
        db_session, 863000 + sum(label.encode()) % 400,
        f"REC-EB7/PLAN-{label}", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2)
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type=event_type,
        event_data=data))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_malformed_hit_name_is_unproven_not_crash(
        db_session, monkeypatch):
    from capitalguard.application.services import lifecycle_service as ls
    from capitalguard.infrastructure.db.models import RecommendationEvent
    from tests.test_outputs_e_blockers2_20261224 import (
        _plan_multi_proofs, _plan_rec, _scope_for,
        _PLAN_MULTI_TARGETS,
    )
    first, final = _plan_multi_proofs()
    rec = _plan_rec(
        db_session, 864001, "REC-EB7/PLAN-MALFORMED-HIT",
        [first, final], targets=_PLAN_MULTI_TARGETS, final_index=2)
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TP²_HIT",
        event_data={"price": float(TP1), "mode": "NATIVE_PLAN"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
@pytest.mark.parametrize("label,event_type", [
    ("superscript", "TP²_HIT"),
    ("arabic-indic", "TP١_HIT"),
    ("zero", "TP0_HIT"),
    ("leading-zero", "TP01_HIT"),
    ("empty", "TP_HIT"),
    ("letter", "TP1A_HIT"),
    ("overlong", "TP1234567890_HIT"),
    ("out-of-range", "TP99_HIT"),
    ("beyond-targets", "TP3_HIT"),
])
async def test_plan_every_malformed_hit_name_unproven(
        db_session, monkeypatch, label, event_type):
    """Every malformed hit-like name beside a valid documented PLAN
    hit is unproven — ACTIVE, one unproven state, no FINAL_CLOSE or
    return, and no exception from isdigit()/int()."""
    from capitalguard.application.services import lifecycle_service as ls
    from capitalguard.infrastructure.db.models import RecommendationEvent
    from tests.test_outputs_e_blockers2_20261224 import (
        _plan_multi_proofs, _plan_rec, _scope_for,
        _PLAN_MULTI_TARGETS,
    )
    first, final = _plan_multi_proofs()
    rec = _plan_rec(
        db_session, 864100 + sum(label.encode()) % 400,
        f"REC-EB7/PLAN-MALFORMED-{label}", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2)
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type=event_type,
        event_data={"price": float(TP1), "mode": "NATIVE_PLAN"}))
    db_session.commit()
    life = _life()
    monkeypatch.setattr(ls, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 2, Decimal(TP1))
    db_session.expire_all()
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
@pytest.mark.parametrize("label,event_type", [
    ("superscript", "TP²_HIT"),
    ("zero", "TP0_HIT"),
    ("leading-zero", "TP01_HIT"),
    ("out-of-range", "TP99_HIT"),
])
async def test_limit_malformed_hit_name_unproven_both_paths(
        db_session, monkeypatch, label, event_type):
    """The scalar ledger likewise: a malformed hit-like name beside
    the fully documented partial that otherwise closes is unproven
    in callback and recovery alike."""
    base = 864600 + sum(label.encode()) % 300
    ids = iter([base, base + 500])
    life = _life()

    def make_rec(suffix):
        rec = _limit_rec(
            db_session, next(ids), f"REC-EB7/MALFORMED-{label}-{suffix}",
            targets=[None], partial=(TP1, "99.999"),
            tp_extra={"revision": REVISION, "sequence": 7},
            partial_extra={"sequence": 7, "target_index": 1})
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type=event_type,
            event_data={"price": float(TP1), "mode": "NATIVE_LIMIT"}))
        db_session.commit()
        return rec

    rec_ids = await _run_both_paths(db_session, monkeypatch, life, make_rec)
    # Recovery a second time: still exactly one unproven marker.
    from types import SimpleNamespace as _NS
    recovery_rec = db_session.get(Recommendation, rec_ids[1])
    applied = await life._stage_native_ordinary_exits(
        db_session, recovery_rec, REVISION, {},
        "2026-12-24T10:04:00+00:00", "digest", (),
        _NS(sequence=0), lambda obs: {}, lambda **kw: [])
    assert applied is True
    db_session.commit()
    db_session.expire_all()
    _assert_unproven(db_session, rec_ids)


def test_tp_hit_index_never_raises():
    from capitalguard.application.services.lifecycle_service import (
        _is_malformed_tp_hit, _tp_hit_index,
    )
    assert _tp_hit_index("TP1_HIT") == 1
    assert _tp_hit_index("TP12_HIT") == 12
    for bad in ("TP²_HIT", "TP١_HIT", "TP0_HIT", "TP01_HIT", "TP_HIT",
                "TP1A_HIT", "TP" + "1" * 5000 + "_HIT", None, 7, ""):
        assert _tp_hit_index(bad) is None
    assert _is_malformed_tp_hit("TP²_HIT") is True
    assert _is_malformed_tp_hit("TP1_HIT") is False
    assert _is_malformed_tp_hit("PARTIAL") is False
