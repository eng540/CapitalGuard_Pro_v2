from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services.recommendation_audit_evidence import (
    AMENDED, ELIGIBLE, effective_terms, reconstruct_initial_terms,
    stage_latch_release, stage_terms_amendment,
)
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_stage_b_native_evaluator import _accept


def _setup(factory, marked):
    rid = _accept(factory, paper=True)
    with factory.begin() as s:
        rec = s.get(Recommendation, rid)
        rec.native_order_kind = None
        rec.status = RecommendationStatusEnum.PENDING
        rec.is_shadow = True
        rec.public_ref = f'REC-TEST-AUDIT-{rid}'
        created = next(e for e in rec.events if e.event_type == "CREATED_PENDING")
        created.event_data = {"entry": str(rec.entry), **({"recommendation_audit_schema": 1} if marked else {})}
    return rid


def _locked(s, rid):
    return s.query(Recommendation).filter_by(id=rid).with_for_update().one()


def test_latch_release_is_atomic_and_retries_do_not_rebase_it(factory):
    rid = _setup(factory, True)
    before = datetime.now(timezone.utc)
    with factory() as s:
        stage_latch_release(s, _locked(s, rid))
        s.flush()
        s.rollback()
    with factory.begin() as s:
        rec = _locked(s, rid)
        assert rec.is_shadow
        assert all(e.event_type != ELIGIBLE for e in rec.events)
        stage_latch_release(s, rec)
    with factory.begin() as s:
        rec = _locked(s, rid)
        stage_latch_release(s, rec)
        accepted, refusal = reconstruct_initial_terms(rec, rec.events)
        assert refusal is None
        assert before <= accepted[0] <= datetime.now(timezone.utc)
        assert accepted[1] == effective_terms(rec)
        assert len([e for e in rec.events if e.event_type == ELIGIBLE]) == 1


def test_legacy_handoff_never_backfills_initial_terms(factory):
    rid = _setup(factory, False)
    with factory.begin() as s:
        stage_latch_release(s, _locked(s, rid))
    with factory() as s:
        rec = s.get(Recommendation, rid)
        assert not rec.is_shadow
        assert reconstruct_initial_terms(rec, rec.events) == (None, 'ORIGINAL_BOUNDARY_AND_LEVELS_UNPROVEN')
        assert [e.event_type for e in rec.events] == ['CREATED_PENDING']


def test_versioned_amendment_retains_original_terms_and_does_not_erase_gap(factory):
    rid = _setup(factory, True)
    with factory.begin() as s:
        stage_latch_release(s, _locked(s, rid))
    with factory.begin() as s:
        rec = _locked(s, rid)
        before = effective_terms(rec)
        rec.stop_loss -= Decimal('1.0')
        stage_terms_amendment(s, rec, before, 'SL_UPDATED')
    with factory() as s:
        rec = s.get(Recommendation, rid)
        versions = sorted((e for e in rec.events if e.event_type in (ELIGIBLE, AMENDED)), key=lambda e: e.id)
        origin, changed = versions
        assert changed.event_data['previous_event_id'] == origin.id
        assert changed.event_data['revision'] == 2
        assert changed.event_data['previous_terms_match'] is True
        assert changed.event_data['terms'] == effective_terms(rec)
        assert origin.event_data['terms'] != changed.event_data['terms']
        assert reconstruct_initial_terms(rec, rec.events) == (None, 'UNRECONCILED_AMENDMENT_OR_LIFECYCLE_HISTORY')
