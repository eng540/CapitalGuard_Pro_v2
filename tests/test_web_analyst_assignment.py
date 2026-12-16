import pytest

from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import WebCommandAudit
from capitalguard.infrastructure.db.repository import UserRepository


def test_core_owner_assignment_uses_canonical_role_and_audit(db_session, monkeypatch):
    repo = UserRepository(db_session)
    owner = repo.find_or_create(84001, is_active=True)
    trader = repo.find_or_create(84002, is_active=True, first_name="Fixture")
    inactive = repo.find_or_create(84003, is_active=False)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", owner.telegram_user_id)
    service = WebCommandService()

    with pytest.raises(WebCommandError, match="Owner authorization required"):
        service.assign_analyst(db_session, actor_telegram_id=trader.telegram_user_id,
                               target_telegram_id=trader.telegram_user_id, idempotency_key="unauthorized-fixture")
    with pytest.raises(WebCommandError, match="existing active Core user"):
        service.assign_analyst(db_session, actor_telegram_id=owner.telegram_user_id,
                               target_telegram_id=inactive.telegram_user_id, idempotency_key="inactive-fixture")
    assert db_session.query(WebCommandAudit).count() == 0
    assert trader.user_type == UserType.TRADER
    assert inactive.user_type == UserType.TRADER

    args = dict(actor_telegram_id=owner.telegram_user_id, target_telegram_id=trader.telegram_user_id,
                idempotency_key="analyst-assignment-fixture")
    first = service.assign_analyst(db_session, **args)
    assert first == {"ok": True, "role": "analyst", "previous_role": "trader", "changed": True}
    assert service.assign_analyst(db_session, **args) == first
    assert service.require_analyst(db_session, trader.telegram_user_id).id == trader.id
    assert trader.first_name == "Fixture" and trader.analyst_code
    audit = db_session.query(WebCommandAudit).one()
    assert audit.command_type == "ANALYST_ROLE_ASSIGNMENT"
    assert audit.actor_user_id == owner.id and audit.target_id == trader.id
    assert audit.response_json["previous_role"] == "trader"
