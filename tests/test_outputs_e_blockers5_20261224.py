"""Grouped HOLD on 79c3d355, two blockers:

1) LIMIT: a PARTIAL with no type/revision, or with no sequence on
   either side of the hit, still closed with a return. Absence of
   linkage is unproven — no close, no return, one explicit unproven
   state in both native paths; the fully documented partial (native
   type, current revision, sequence on both sides) remains.
2) PLAN: with the plan terms absent, recovery closed two fills at
   1900/1880 on a restated 1900 basis, and a 2000 fill with no plan
   to check it against. Recovery needs the trusted canonical terms
   with same-revision fills proving against them, else no close and
   no return; documented terms/fills remain.

Case prices as in the earlier rounds: entry 1900, stop 1850,
TP1 1948, other price 1930, multi-exit 1925/1948 at 50/50.
"""
from decimal import Decimal

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationStatusEnum,
)
from tests.test_outputs_e_blockers2_20261224 import (
    ENTRY, OTHER, REVISION, TP1, _assert_unproven, _events, _life,
    _limit_rec, _plan_multi_proofs, _plan_rec, _plan_terms,
    _run_both_paths, _scope_for, _PLAN_MULTI_TARGETS,
)
from tests.test_outputs_e_blockers4_20261224 import _fill


# --- Blocker 1: LIMIT partial without proved linkage ---

@pytest.mark.asyncio
@pytest.mark.parametrize("label,kwargs", [
    # No type, no revision: sole evidence for the unstated share.
    ("no-type-no-revision", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"mode": None, "revision": None})),
    # Revision stated, type absent.
    ("no-type", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"mode": None})),
    # Native type, revision absent.
    ("no-revision", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"revision": None})),
    # Type and revision documented, sequence absent on both sides.
    ("no-sequence-both", dict(
        targets=[None], partial=(TP1, "99.999"))),
    # Sequence on the partial only; the hit states none.
    ("sequence-partial-only", dict(
        targets=[None], partial=(TP1, "99.999"),
        partial_extra={"sequence": 7})),
    # Sequence on the hit only; the partial states none.
    ("sequence-hit-only", dict(
        targets=[None], partial=(TP1, "99.999"),
        tp_extra={"revision": REVISION, "sequence": 7})),
    # Written share beside an unlinked partial at the settle price:
    # the partial is counted as the final allocation, so its absent
    # linkage conflicts instead of riding on the written share.
    ("written-unlinked-partial", dict(
        targets=[{"price": TP1, "close_percent": "99.999"}],
        partial=(TP1, "99.999"))),
    # Undocumented prior partial completing the position beside a
    # recorded 0.001% final amount: no type, no revision, no return.
    ("prior-no-type-no-revision", dict(
        targets=[None], partial=(OTHER, "99.999"), tp_amount="0.001",
        partial_extra={"mode": None, "revision": None})),
])
async def test_limit_unlinked_partial_is_unproven_either_path(
        db_session, monkeypatch, label, kwargs):
    base = 856000 + sum(label.encode()) % 400
    ids = iter([base, base + 500])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB6/{label}-{suffix}", **kwargs))
    _assert_unproven(db_session, rec_ids)


@pytest.mark.asyncio
async def test_limit_documented_partial_remains_either_path(
        db_session, monkeypatch):
    """Positive control: native type, current revision, sequence on
    both sides and the target named — closes at 2.5263% both paths."""
    ids = iter([856901, 857401])
    life = _life()
    rec_ids = await _run_both_paths(
        db_session, monkeypatch, life,
        lambda suffix: _limit_rec(
            db_session, next(ids), f"REC-EB6/DOCUMENTED-{suffix}",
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


# --- Blocker 2: PLAN recovery without trusted terms ---

async def _run_plan(db_session, monkeypatch, rec, final_index=2):
    life = _life()
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))
    await life.process_tp_hit_event(rec.id, final_index, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, final_index, Decimal(TP1))
    db_session.expire_all()


@pytest.mark.asyncio
async def test_plan_missing_terms_two_fills_wrong_basis_unproven(
        db_session, monkeypatch):
    """Reviewer case: fills 1900/50 + 1880/50 restating basis 1900
    (the derived basis is 1890) with no plan terms to prove the leg
    weights against — no close, no 1.9211% return."""
    first, final = _plan_multi_proofs()
    first["plan_effect"]["position"] = 3
    final["plan_effect"]["position"] = 4
    rec = _plan_rec(
        db_session, 858001, "REC-EB6/PLAN-NO-TERMS-TWO-FILLS",
        [first, final], targets=_PLAN_MULTI_TARGETS, final_index=2,
        fills=[("ACTIVATED", _fill(leg=0, price=ENTRY, basis=ENTRY,
                                   funded="50")),
               ("ENTRY_LEG_FILLED",
                _fill(leg=1, price="1880", basis=ENTRY, funded="100",
                      position=2, effect_id="fill-2"))],
        plan_terms=False)
    await _run_plan(db_session, monkeypatch, rec)
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_missing_terms_fill_at_2000_unproven(
        db_session, monkeypatch):
    """Reviewer case: a single 2000 fill, basis/funded/exits all
    restating 2000/100 (weighted -3.1750 on that basis), with no
    plan terms permitting that price — unproven."""
    first, final = _plan_multi_proofs()
    for proof in (first, final):
        proof.update(entry_basis="2000", funded_share="100")
    final["weighted_price_return_pct"] = "-3.1750"
    rec = _plan_rec(
        db_session, 858002, "REC-EB6/PLAN-NO-TERMS-2000",
        [first, final], targets=_PLAN_MULTI_TARGETS, final_index=2,
        fill=_fill(price="2000", basis="2000"), plan_terms=False)
    await _run_plan(db_session, monkeypatch, rec)
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
@pytest.mark.parametrize("label,terms", [
    # Sound-looking fill/exits, terms absent.
    ("absent", False),
    # Terms present but empty / malformed / non-canonical.
    ("empty", {}),
    ("no-legs", {"legs": [], "close_interval_ms": None,
                 "close_inclusive": True}),
    ("extra-key", {**_plan_terms(
        [{"kind": "LIMIT", "price": ENTRY, "weight": "100",
          "price_to": None}]), "untrusted": True}),
    ("missing-interval", {"legs": [
        {"kind": "LIMIT", "price": ENTRY, "weight": "100",
         "price_to": None}], "close_inclusive": True}),
])
async def test_plan_untrusted_terms_are_unproven(
        db_session, monkeypatch, label, terms):
    first, final = _plan_multi_proofs()
    tg_id = 858100 + sum(label.encode()) % 800
    rec = _plan_rec(
        db_session, tg_id, f"REC-EB6/PLAN-TERMS-{label}",
        [first, final], targets=_PLAN_MULTI_TARGETS, final_index=2,
        fill=_fill(), plan_terms=terms)
    await _run_plan(db_session, monkeypatch, rec)
    _assert_unproven(db_session, [rec.id])


@pytest.mark.asyncio
async def test_plan_trusted_terms_documented_fills_remain(
        db_session, monkeypatch):
    """Positive control: canonical terms, same-revision fills proving
    against them (1900/50 + 1880/50 deriving 1890/100) — closes at
    the recomputed 2.4603%."""
    first, final = _plan_multi_proofs()
    for proof in (first, final):
        proof["entry_basis"] = "1890"
    first["plan_effect"]["position"] = 3
    final["plan_effect"]["position"] = 4
    final["weighted_price_return_pct"] = "2.4603"
    rec = _plan_rec(
        db_session, 858901, "REC-EB6/PLAN-TERMS-OK", [first, final],
        targets=_PLAN_MULTI_TARGETS, final_index=2,
        fills=[("ACTIVATED", _fill(leg=0, price=ENTRY, basis=ENTRY,
                                   funded="50")),
               ("ENTRY_LEG_FILLED",
                _fill(leg=1, price="1880", basis="1890", funded="100",
                      position=2, effect_id="fill-2"))],
        plan_terms=_plan_terms(
            [{"kind": "LIMIT", "price": ENTRY, "weight": "50",
              "price_to": None},
             {"kind": "LIMIT", "price": "1880", "weight": "50",
              "price_to": None}]))
    await _run_plan(db_session, monkeypatch, rec)
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    assert closes[0].event_data["entry_basis"] == "1890"
    assert closes[0].event_data["weighted_price_return_pct"] == "2.4603"
    assert _events(db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN") == []
