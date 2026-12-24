"""Grouped HOLD on b27f2ee5, remaining LIMIT blocker:

A PARTIAL declaring TP1 staged as the TP2 hit's allocation, and an
empty sequence on both sides treated as a matching sequence, both
closed with a return. Target-identity conflict and invalid sequence
are unproven — ACTIVE, one unproven state, no FINAL_CLOSE/return in
both native paths; the fully documented partial remains.
"""
import pytest

from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationStatusEnum,
)
from tests.test_outputs_e_blockers2_20261224 import (
    REVISION, TP1, _assert_unproven, _events, _life, _limit_rec,
    _run_both_paths,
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
