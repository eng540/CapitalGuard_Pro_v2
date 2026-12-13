"""Release gate: a recorded v5 C notice is not a runnable publication."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest

from capitalguard.application.services import publication_outbox_service
from capitalguard.application.services.qualified_native_result import stage_qualified_exit
from capitalguard.domain.native_result_intake import Status
from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage, RecommendationEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_v5_c_qualified_native_writer_20261212 import CLAIM, accepted_scope
from tests.test_v5_c_recommendation_writer_20261212 import E, rec  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize('has_prior_thread', [False, True])
async def test_generic_outbox_ignores_unrouted_native_notice_even_with_published_thread(db_session, rec, monkeypatch,
                                                                                         has_prior_thread):
    if has_prior_thread:
        db_session.add(PublishedMessage(recommendation_id=rec, telegram_channel_id=-1001, telegram_message_id=501))
        db_session.commit()
    terminal = replace(E, price=Decimal(90), original_share=Decimal(100))
    scope = accepted_scope(db_session, rec)
    claim = replace(CLAIM, intent=terminal, evaluated_terms=scope.accepted_terms)
    result = stage_qualified_exit(db_session, scope=scope, intent=terminal, claim=claim,
                                 closed_at=datetime(2026, 12, 12, tzinfo=timezone.utc), record_notice_intent=True)
    assert result.status is Status.READY
    db_session.commit()
    fake_notifier = Mock()
    monkeypatch.setattr(publication_outbox_service, 'session_scope', lambda: nullcontext(db_session))
    outbox = publication_outbox_service.PublicationOutboxService(RecommendationRepository(), fake_notifier)
    assert await outbox.process_due_once() == 0
    assert await outbox.process_due_once() == 0
    assert fake_notifier.mock_calls == []
    event = db_session.query(RecommendationEvent).one().event_data
    assert event['notice_intent']['state'] == 'AWAITING_ROUTING'
    assert db_session.query(PublicationDelivery).count() == 0
