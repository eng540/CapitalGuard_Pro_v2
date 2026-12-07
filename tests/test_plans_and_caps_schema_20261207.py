"""Plans and caps PR 1: schema + read-only resolution. No enforcement exists, so no handler behaviour is tested here."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import PlanDefinition, PlanLimit, UsageEvent, UserPlanAssignment
from capitalguard.infrastructure.db.repository import UserRepository

MIG = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261207_add_plans_and_caps.py"


def _mig():
    spec = importlib.util.spec_from_file_location("mig_plans", MIG)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _user(s, tid):
    return UserRepository(s).find_or_create(telegram_id=tid, user_type=UserType.TRADER, first_name="P")


@pytest.fixture
def seeded(db_session):
    m = _mig()
    for code, name in m.SEED_PLANS:
        db_session.add(PlanDefinition(code=code, display_name=name))
    db_session.flush()
    for p, k, v in m.SEED_LIMITS:
        db_session.add(PlanLimit(plan_code=p, limit_key=k, limit_value=v))
    db_session.flush()
    return db_session


def test_seed_matches_owner_approved_study_defaults():
    m = _mig()
    seed = {(p, k): v for p, k, v in m.SEED_LIMITS}
    assert [c for c, _ in m.SEED_PLANS] == ["FREE", "PRO", "ANALYST"]
    assert seed[("FREE", "HISTORICAL_FORWARDS_PER_DAY")] == 5 and seed[("PRO", "HISTORICAL_FORWARDS_PER_DAY")] == 30
    assert seed[("FREE", "CHANNELS")] == 1 and seed[("PRO", "CHANNELS")] == 5
    assert seed[("FREE", "ACTIVE_TRACKED_RECS")] == 5 and seed[("PRO", "ACTIVE_TRACKED_RECS")] == 50
    assert all(v is None for (p, _), v in seed.items() if p == "ANALYST")


def test_no_metered_key_for_free_features():
    """Owner correction: leverage input and text creation are free and never metered."""
    keys = {k for _, k, _ in _mig().SEED_LIMITS}
    assert keys == {"ACTIVE_TRACKED_RECS", "CHANNELS", "HISTORICAL_FORWARDS_PER_DAY"}


def test_default_plan_is_free_and_limits_follow(seeded):
    u = _user(seeded, 6101)
    svc = EntitlementService(billing_enabled=False)
    assert svc.plan_for(seeded, u.id) == "FREE"
    assert svc.limit_for(seeded, u.id, "historical_forwards_per_day") == 5


def test_assignment_window_and_unlimited(seeded):
    u = _user(seeded, 6102)
    svc = EntitlementService(billing_enabled=False)
    now = datetime.now(timezone.utc)
    seeded.add(UserPlanAssignment(user_id=u.id, plan_code="PRO", starts_at=now - timedelta(days=1),
                                  ends_at=now + timedelta(days=1), source="ADMIN_GRANT", idempotency_key="pa-6102-a"))
    seeded.flush()
    assert svc.plan_for(seeded, u.id) == "PRO"
    assert svc.limit_for(seeded, u.id, "HISTORICAL_FORWARDS_PER_DAY") == 30
    assert svc.plan_for(seeded, u.id, at=now + timedelta(days=2)) == "FREE"  # expired -> default
    assert svc.plan_for(seeded, u.id, at=now - timedelta(days=2)) == "FREE"  # not started yet
    seeded.add(UserPlanAssignment(user_id=u.id, plan_code="ANALYST", starts_at=now - timedelta(hours=1),
                                  source="ADMIN_GRANT", idempotency_key="pa-6102-b"))
    seeded.flush()
    assert svc.plan_for(seeded, u.id) == "ANALYST"  # latest start wins
    assert svc.limit_for(seeded, u.id, "CHANNELS") is None  # unlimited


def test_unknown_key_and_missing_row_never_read_as_unlimited(seeded):
    u = _user(seeded, 6103)
    svc = EntitlementService(billing_enabled=False)
    with pytest.raises(ValueError):
        svc.limit_for(seeded, u.id, "NO_SUCH_KEY")
    seeded.query(PlanLimit).filter_by(plan_code="FREE", limit_key="CHANNELS").delete()
    seeded.flush()
    with pytest.raises(LookupError):
        svc.limit_for(seeded, u.id, "CHANNELS")


def test_limit_keys_constant_matches_seed_keys():
    assert EntitlementService.LIMIT_KEYS == {k for _, k, _ in _mig().SEED_LIMITS}


def test_usage_events_idempotency_key_is_unique(seeded):
    u = _user(seeded, 6104)
    seeded.add(UsageEvent(user_id=u.id, meter_key="HISTORICAL_FORWARDS_PER_DAY", idempotency_key="k-6104"))
    seeded.flush()
    seeded.add(UsageEvent(user_id=u.id, meter_key="HISTORICAL_FORWARDS_PER_DAY", idempotency_key="k-6104"))
    with pytest.raises(IntegrityError):
        seeded.flush()


def test_migration_is_additive_and_chains_to_current_head():
    m = _mig()
    assert m.down_revision == "20261206_add_stop_activation_price"
    src = MIG.read_text()
    for forbidden in ("drop_column", "alter_column", "DELETE FROM", "UPDATE "):
        assert forbidden not in src.split("def downgrade")[0]


def test_downgrade_drops_exactly_the_four_new_tables_in_fk_safe_order(monkeypatch):
    m = _mig()
    dropped = []
    monkeypatch.setattr(m.op, "drop_table", lambda name: dropped.append(name))
    m.downgrade()
    assert dropped == ["usage_events", "user_plan_assignments", "plan_limits", "plan_definitions"]
