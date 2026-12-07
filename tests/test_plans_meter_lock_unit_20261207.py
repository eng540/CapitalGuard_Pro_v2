"""lock_user_meters is a no-op off the enforcement flag and off PostgreSQL (no SQL is sent)."""
from unittest.mock import MagicMock

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.config import settings


def test_flag_off_does_nothing(monkeypatch):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", False, raising=False)
    s = MagicMock()
    assert EntitlementService.lock_user_meters(s, 1) is False
    s.execute.assert_not_called()


def test_non_postgres_does_nothing(monkeypatch):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    s = MagicMock()
    s.get_bind.return_value.dialect.name = "sqlite"
    assert EntitlementService.lock_user_meters(s, 1) is False
    s.execute.assert_not_called()


def test_error_fails_open_and_never_raises(monkeypatch):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    s = MagicMock()
    s.get_bind.side_effect = RuntimeError("boom")
    assert EntitlementService.lock_user_meters(s, 1) is False
