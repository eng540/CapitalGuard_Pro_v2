from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from tests.venue_symbol_fixture import fixture_venue_catalog

from capitalguard.application.services.creation_service import CreationService
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.domain.entities import UserType as UserTypeEntity
from capitalguard.infrastructure.db.models import (
    Channel,
    PublicationDelivery,
    Recommendation,
    WebCommandAudit,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from capitalguard.interfaces.api.routers import webapp


pytestmark = pytest.mark.asyncio


def _creation_service():
    notifier = MagicMock()
    outbox = PublicationOutboxService(RecommendationRepository(), notifier)
    return CreationService(
        RecommendationRepository(),
        notifier,
        fixture_venue_catalog(),
        MagicMock(get_cached_price=AsyncMock(return_value=77000)),
        outbox_service=outbox,
    )


def _request(creation_service):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(services={"creation_service": creation_service}),
        ),
    )


def _legacy_payload(key, channel_id):
    return webapp.LegacyWebAppSignal(
        initData=None,
        actor_telegram_id=874200,
        asset="BTCUSDT",
        side="LONG",
        market="Futures",
        order_type="LIMIT",
        entry=77000,
        stop_loss=76000,
        targets_raw="78000",
        notes="same canonical payload",
        leverage="5",
        channel_ids=[channel_id],
        idempotency_key=key,
    )


def _confirm_payload(key, channel_id):
    return webapp.AnalystRecommendationConfirm(
        initData=None,
        actor_telegram_id=874200,
        asset="BTCUSDT",
        side="LONG",
        market="Futures",
        order_type="LIMIT",
        entry=77000,
        stop_loss=76000,
        targets_raw="78000",
        notes="same canonical payload",
        leverage="5",
        channel_ids=[channel_id],
        idempotency_key=key,
    )


async def test_legacy_and_canonical_routes_share_one_command_and_one_persistent_effect(
    db_session,
    monkeypatch,
):
    analyst = UserRepository(db_session).find_or_create(
        telegram_id=874200,
        first_name="Legacy Compatibility Analyst",
        user_type=UserTypeEntity.ANALYST,
        is_active=True,
    )
    channel = Channel(analyst_id=analyst.id, telegram_channel_id=-100874200, title='Synthetic route channel', is_active=True)
    db_session.add(channel)
    db_session.flush()
    creation_service = _creation_service()
    request = _request(creation_service)
    command_key = "shared-web-command-0001"

    @contextmanager
    def session_scope_for_test():
        yield db_session

    monkeypatch.setattr(webapp, "session_scope", session_scope_for_test)
    monkeypatch.setattr(
        webapp,
        "resolve_webapp_actor",
        lambda payload, request: analyst.telegram_user_id,
    )

    monkeypatch.setattr(webapp.settings, "API_KEY", "fixture-key")
    legacy = _legacy_payload(command_key, channel.telegram_channel_id)
    preview = await webapp.preview_recommendation_webapp(legacy, request)
    assert preview["ok"] is True
    token = preview["preview_token"]
    legacy = legacy.model_copy(update={"preview_token": token})
    canonical = _confirm_payload("retry-with-another-client-key", channel.telegram_channel_id).model_copy(update={"preview_token": token})
    legacy_response = SimpleNamespace(headers={})
    legacy_result = await webapp.create_trade_webapp(
        legacy,
        request,
        legacy_response,
    )
    canonical_result = await webapp.confirm_recommendation_webapp(
        canonical,
        request,
    )

    assert legacy_result["ok"] is True
    assert canonical_result == legacy_result
    assert legacy_response.headers["Deprecation"] == "true"
    assert db_session.query(Recommendation).count() == 1
    assert db_session.query(PublicationDelivery).count() == 1
    assert db_session.query(WebCommandAudit).count() == 1


    changed = legacy.model_copy(update={"notes": "not what was reviewed"})
    wrong = await webapp.create_trade_webapp(changed, request, legacy_response)
    assert not wrong["ok"]
    assert db_session.query(Recommendation).count() == 1
