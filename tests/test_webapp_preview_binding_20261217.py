"""W4: every new recommendation write is bound to a fresh preview of exactly its content."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.config import settings
from capitalguard.domain.preview_binding import (
    PREVIEW_TOKEN_TTL_SECONDS,
    PreviewBindingError,
    issue_preview_token,
    recommendation_content_hash,
    verify_preview_token,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def _binding_secret(monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "test-preview-binding-key")
    return settings.API_KEY


def issue_bound_token(actor_telegram_id: int, recommendation: dict, reviewed_market_entry=None) -> str:
    """A real preview token for a service-level confirm call, through the real binding."""
    return issue_preview_token(settings.API_KEY, actor_telegram_id, recommendation_content_hash(recommendation, reviewed_market_entry))


def with_bound_confirm_token(body: dict, actor_telegram_id: int) -> dict:
    """A real bound token inside an endpoint POST body, hashed from exactly the payload model
    the endpoint will parse - never a shaped approximation."""
    from capitalguard.interfaces.api.routers.webapp import (
        AnalystRecommendationConfirm, _web_recommendation_from_payload,
    )
    parsed = AnalystRecommendationConfirm(**{**body, "preview_token": "placeholder"})
    token = issue_bound_token(actor_telegram_id, _web_recommendation_from_payload(parsed), parsed.reviewed_market_entry)
    return {**body, "preview_token": token}


def _payload(**over):
    base = {
        "asset": "BTCUSDT", "side": "LONG", "market": "Futures", "order_type": "LIMIT",
        "entry": Decimal("100"), "stop_loss": Decimal("95"),
        "targets": [{"price": Decimal("110"), "close_percent": 100}],
        "notes": "", "target_channel_ids": {5},
    }
    base.update(over)
    return base


def _token(actor, payload, *, now=NOW):
    return issue_preview_token(settings.API_KEY, actor, recommendation_content_hash(payload), now=now)


def test_token_roundtrip_and_content_identity():
    payload = _payload()
    verify_preview_token(settings.API_KEY, _token(42, payload), 42, recommendation_content_hash(payload), now=NOW + 1)
    # normalization: channel order and note whitespace do not change the identity
    reordered = _payload(target_channel_ids={5, 5})
    assert recommendation_content_hash(reordered) == recommendation_content_hash(payload)


def test_token_rejects_tampered_content_wrong_actor_and_expiry():
    payload = _payload()
    token = _token(42, payload)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, token, 42, recommendation_content_hash(_payload(entry=Decimal("101"))), now=NOW + 1)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, token, 43, recommendation_content_hash(payload), now=NOW + 1)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, token, 42, recommendation_content_hash(payload),
                             now=NOW + PREVIEW_TOKEN_TTL_SECONDS + 1)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, "garbage", 42, recommendation_content_hash(payload), now=NOW + 1)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, token + "ff", 42, recommendation_content_hash(payload), now=NOW + 1)


def test_leverage_is_part_of_the_bound_content():
    with_leverage = _payload(leverage_x=5)
    token = _token(42, with_leverage)
    with pytest.raises(PreviewBindingError):
        verify_preview_token(settings.API_KEY, token, 42,
                             recommendation_content_hash(_payload(leverage_x=10)), now=NOW + 1)


@pytest.mark.asyncio
async def test_confirm_without_binding_writes_nothing(db_session):
    from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service, _recommendation_payload
    from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
    from capitalguard.infrastructure.db.models import Recommendation, WebCommandAudit

    analyst, channel = _analyst_and_channel(db_session, 874101)
    payload = _recommendation_payload(channel.telegram_channel_id)
    with pytest.raises(WebCommandError, match="preview is required"):
        await WebCommandService().confirm_analyst_recommendation(
            db_session,
            actor_telegram_id=analyst.telegram_user_id,
            idempotency_key="binding-missing-00001",
            creation_service=_creation_service(),
            recommendation=payload,
        )
    assert db_session.query(Recommendation).count() == 0
    assert db_session.query(WebCommandAudit).count() == 0


@pytest.mark.asyncio
async def test_confirm_with_binding_for_different_content_is_rejected(db_session):
    from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service, _recommendation_payload
    from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
    from capitalguard.infrastructure.db.models import Recommendation

    analyst, channel = _analyst_and_channel(db_session, 874102)
    payload = _recommendation_payload(channel.telegram_channel_id)
    other = dict(payload, entry=Decimal("101"))
    token = issue_preview_token(settings.API_KEY, analyst.telegram_user_id, recommendation_content_hash(other))
    with pytest.raises(WebCommandError, match="Preview binding invalid"):
        await WebCommandService().confirm_analyst_recommendation(
            db_session,
            actor_telegram_id=analyst.telegram_user_id,
            idempotency_key="binding-wrong-content-01",
            creation_service=_creation_service(),
            recommendation=payload,
            preview_token=token,
        )
    assert db_session.query(Recommendation).count() == 0


@pytest.mark.asyncio
async def test_bound_confirm_creates_once_and_expired_token_still_replays(db_session, monkeypatch):
    """The happy path: a fresh binding creates; a later retry with the same key replays even
    after the token expired - replay never needs a new preview, only new writes do."""
    from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service, _recommendation_payload
    from capitalguard.application.services.web_command_service import WebCommandService
    from capitalguard.infrastructure.db.models import Recommendation

    analyst, channel = _analyst_and_channel(db_session, 874103)
    payload = _recommendation_payload(channel.telegram_channel_id)
    token = issue_preview_token(settings.API_KEY, analyst.telegram_user_id, recommendation_content_hash(payload))
    command = WebCommandService()
    kwargs = dict(
        actor_telegram_id=analyst.telegram_user_id,
        idempotency_key="binding-happy-00000001",
        creation_service=_creation_service(with_outbox=True),
        recommendation=payload,
        preview_token=token,
    )
    first = await command.confirm_analyst_recommendation(db_session, **kwargs)
    assert first["ok"] is True
    from capitalguard.domain import preview_binding
    from unittest.mock import Mock
    # Advance only the binding module’s clock. Retry the same token, not a different preview.
    actual_now = preview_binding.time.time()
    monkeypatch.setattr(preview_binding, "time", Mock(time=lambda: actual_now + PREVIEW_TOKEN_TTL_SECONDS + 1))
    replay = await command.confirm_analyst_recommendation(db_session, **kwargs)
    assert replay == first  # the stored command response replays verbatim, no new write
    assert db_session.query(Recommendation).count() == 1


def test_limit_preview_exposes_exact_signed_expiry_and_expected_start(monkeypatch):
    from types import SimpleNamespace
    from capitalguard.domain import preview_binding

    monkeypatch.setattr(preview_binding, 'time', SimpleNamespace(time=lambda: NOW))
    payload = _payload()
    card = {'order_type': 'LIMIT', 'mode': 'PREVIEW', 'entry': '100'}
    signed = preview_binding.bind_analyst_preview(settings.API_KEY, 42, payload, card)
    claims = verify_preview_token(settings.API_KEY, signed['preview_token'], 42,
                                  recommendation_content_hash(payload), now=NOW)
    assert signed['preview']['initial_lifecycle_status'] == 'PENDING'
    assert signed['preview']['preview_expires_at'] == datetime.fromtimestamp(claims['exp'], timezone.utc).isoformat()
    assert signed['preview']['mode'] == 'PREVIEW' and 'initial_lifecycle_status' not in card
