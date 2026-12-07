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


def test_timeout_counts_and_is_exposed_to_ready(monkeypatch):
    from capitalguard.application.services import entitlement_service as es
    from capitalguard.interfaces.api.main import _plan_meter_lock_timeouts

    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    monkeypatch.setattr(es, "METER_LOCK_TIMEOUTS", 0)  # restored after the test, so no counter leaks to other tests
    s = MagicMock()
    s.get_bind.return_value.dialect.name = "postgresql"
    s.execute.return_value.scalar.return_value = False  # lock never granted
    before = _plan_meter_lock_timeouts()
    assert EntitlementService.lock_user_meters(s, 1, wait_seconds=0) is False
    assert _plan_meter_lock_timeouts() == before + 1 == es.METER_LOCK_TIMEOUTS == 1


def test_granted_lock_and_disabled_paths_do_not_count(monkeypatch):
    from capitalguard.interfaces.api.main import _plan_meter_lock_timeouts

    before = _plan_meter_lock_timeouts()
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", False, raising=False)
    assert EntitlementService.lock_user_meters(MagicMock(), 1) is False
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    s = MagicMock()
    s.get_bind.return_value.dialect.name = "postgresql"
    s.execute.return_value.scalar.return_value = True
    assert EntitlementService.lock_user_meters(s, 1) is True
    assert _plan_meter_lock_timeouts() == before
