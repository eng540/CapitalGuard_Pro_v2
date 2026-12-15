"""Exact-horizon projection from the actual committed transaction, never provider I/O."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy

import pytest

from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.telegram.commands import _basis_flags_line
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_native_spot_sequence import _point
from tests.test_pg_stage_b_native_evaluator import _accept


@pytest.mark.parametrize('alteration', ('none', 'missing', 'later_exit', 'wrong_case', 'wrong_revision',
                                        'wrong_fence', 'outside_horizon', 'ambiguous_effect'))
def test_paper_horizon_uses_owned_durable_activation_only(factory, alteration):
    rid = _accept(factory, paper=True)
    with factory.begin() as session:
        session.get(Recommendation, rid).is_shadow = False

    @contextmanager
    def read():
        with factory() as session:
            yield session

    repo = RecommendationRepository()
    owner = NativeSpotSequenceDispatch(LifecycleService(repo, None), read, factory.begin, paper_analyst=3696045)
    audit = AuditService(repo, UserRepository)
    def flag(session):
        return audit.get_recommendation_events_with_basis_for_user(rid, '3696045', session=session)[1]
    with factory() as session:
        assert flag(session)['paper_horizon'] == 'NOT_PROVED'
    first = (_point(40, '97'), _point(41, '98'))
    later = (*first, _point(42, '99'), _point(43, '101'))
    for points in (first, later, later):
        asyncio.run(owner.apply(owner.snapshot(), points))
    with factory() as session:
        rec = session.get(Recommendation, rid)
        progress = deepcopy(rec.native_entry_progress)
        revision = rec.native_acceptance_revision
        assert flag(session)['paper_horizon'] == 'PROVED'
        assert not session.new and not session.dirty and not session.deleted
        assert revision not in _basis_flags_line(flag(session)) and '43' not in _basis_flags_line(flag(session))
        if alteration == 'missing':
            progress.pop('acceptance_order')
        if alteration == 'later_exit':
            progress['acceptance_order']['effect'] = {'event': 'EXIT_BATCH', 'sequence': 58}
        if alteration == 'wrong_case':
            progress['cut']['recommendation_id'] += 1
        if alteration == 'wrong_revision':
            progress['acceptance_order']['revision'] = 'unrelated'
        if alteration == 'wrong_fence':
            progress['acceptance_order']['fence_sequence'] -= 1
        if alteration == 'outside_horizon':
            progress['acceptance_order']['verified_through'] = 42
        if alteration == 'ambiguous_effect':
            progress['acceptance_order']['effect']['sequence'] = 42
        rec.native_entry_progress = progress
        # Shape-only faults stay inside this disposable session and are rolled back.
        assert flag(session)['paper_horizon'] == ('PROVED' if alteration == 'none' else 'UNAVAILABLE')
