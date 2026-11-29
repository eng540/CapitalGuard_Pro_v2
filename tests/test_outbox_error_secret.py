"""Outbox failure persistence: no raw exception text, URL or token at rest, in
logs, or in the returned report. SECRET negative controls."""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.publication_outbox_service import PublicationOutboxService, _safe_error_code
from capitalguard.infrastructure.db.models import PublicationDelivery
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_publication_outbox import _recommendation, _session_scope_for

SECRET = "bot123456:AAH-s3cr3t-token-DO-NOT-LEAK"


class _HttpErr(Exception):
    def __init__(self, msg, status_code):
        super().__init__(msg)
        self.status_code = status_code


def test_safe_error_code_shapes():
    assert _safe_error_code(RuntimeError(SECRET)) == "RuntimeError"
    assert _safe_error_code(_HttpErr(SECRET, 429)) == "_HttpErr:status_code=429"
    assert _safe_error_code(_HttpErr(SECRET, True)) == "_HttpErr"
    assert SECRET not in _safe_error_code(_HttpErr(SECRET, "429"))


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    RuntimeError(f"Cannot connect to https://api.telegram.org/{SECRET}/sendMessage"),
    _HttpErr(f"https://api.telegram.org/{SECRET}/sendMessage failed", 502),
])
async def test_failed_delivery_persists_type_only(db_session, monkeypatch, caplog, exc):
    recommendation = _recommendation(db_session)
    repo = RecommendationRepository()
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(side_effect=exc)
    service = PublicationOutboxService(repo, notifier, max_attempts=1)
    delivery = service.enqueue_create_deliveries(db_session, recommendation.id, [-1002])[0]
    db_session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _session_scope_for(db_session),
    )
    with caplog.at_level(logging.DEBUG):
        result = await service._deliver_one(delivery.id, repo._to_entity(recommendation))
    saved = db_session.query(PublicationDelivery).filter_by(id=delivery.id).one()
    assert saved.last_error == _safe_error_code(exc)
    assert SECRET not in saved.last_error
    assert SECRET not in str(result)
    for r in caplog.records:
        assert SECRET not in r.getMessage()
