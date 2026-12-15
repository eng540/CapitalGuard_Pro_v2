"""A pending notice cannot claim it cancelled a row closed by a separate transaction."""
import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import select

from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram.management_handlers import resolve_pending_reminder_callback
from tests.test_em2_pending_cancel_20261206 import _lifecycle
from tests.test_pending_reminder_20261206 import _rec
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


def test_pending_cancel_refreshes_a_cached_row_closed_by_a_competing_commit(factory):
    with factory() as reader:
        analyst, cached = _rec(reader, 993052)
        with factory.begin() as other:
            closed = other.get(Recommendation, cached.id)
            closed.status = RecommendationStatusEnum.CLOSED
            closed.exit_price = Decimal('60950')
            other.add(RecommendationEvent(recommendation_id=cached.id, event_type='FINAL_CLOSE'))
        assert cached.status == RecommendationStatusEnum.PENDING
        with pytest.raises(ValueError, match='already closed; no cancellation was recorded by this action'):
            asyncio.run(resolve_pending_reminder_callback(
                'cancel', cached.id, analyst, reader, _lifecycle(RecommendationRepository())))
        reader.rollback()
        assert cached.exit_price == Decimal('60950')
        events = reader.scalars(select(RecommendationEvent.event_type).where(RecommendationEvent.recommendation_id == cached.id)).all()
        assert events == ['FINAL_CLOSE']
