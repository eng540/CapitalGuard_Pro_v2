"""A3: editing a PENDING entry must pass the creation geometry validation; rejection saves nothing."""
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.creation_service import RecommendationValidationError
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_reconcile_independent_session import _make_rec, registry  # noqa: F401

pytestmark = pytest.mark.asyncio
OWNER = 7931


def _life():
    life = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())

    async def noop(*a, **k):
        return None

    async def commit(s, rec, **k):
        s.flush()
    life.notify_reply = noop
    life._commit_and_dispatch = commit
    return life


def _pending(registry):
    s = registry()
    rec = _make_rec(s, OWNER)  # LONG entry 60165, SL 59565, TP 60950
    rec.status = RecommendationStatusEnum.PENDING
    s.commit()
    return s, rec


def _state(s, rid):
    s.expire_all()
    r = s.get(Recommendation, rid)
    events = s.query(RecommendationEvent).filter_by(recommendation_id=rid).count()
    return r.entry, r.status, events


async def test_long_entry_above_target_is_rejected_and_stays_pending(registry):
    s, rec = _pending(registry)
    before = _state(s, rec.id)
    with pytest.raises(RecommendationValidationError) as ei:
        await _life().update_entry_and_notes_async(rec.id, str(OWNER), Decimal("61000"), None, s)
    assert str(ei.value) == "LONG targets must be > Entry."
    s.rollback()
    assert _state(s, rec.id) == before
    assert before[1] == RecommendationStatusEnum.PENDING


async def test_long_entry_above_stop_still_ok_and_below_sl_rejected(registry):
    s, rec = _pending(registry)
    with pytest.raises(RecommendationValidationError) as ei:
        await _life().update_entry_and_notes_async(rec.id, str(OWNER), Decimal("59000"), None, s)
    assert str(ei.value) == "LONG SL must be < Entry."
    s.rollback()
    assert _state(s, rec.id)[0] == Decimal("60165")


async def test_valid_entry_edit_is_saved(registry):
    s, rec = _pending(registry)
    await _life().update_entry_and_notes_async(rec.id, str(OWNER), Decimal("60200"), None, s)
    entry, status, events = _state(s, rec.id)
    assert entry == Decimal("60200") and status == RecommendationStatusEnum.PENDING and events == 1


async def test_notes_only_edit_unaffected(registry):
    s, rec = _pending(registry)
    await _life().update_entry_and_notes_async(rec.id, str(OWNER), None, "note", s)
    s.expire_all()
    assert s.get(Recommendation, rec.id).notes == "note"
