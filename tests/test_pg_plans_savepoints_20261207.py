"""Real PostgreSQL: the plans-and-caps savepoints. A database error inside a shadow check, or a duplicate idempotency
key in /setplan, must roll back only its savepoint; the surrounding transaction must stay usable and commit."""
from decimal import Decimal
from types import SimpleNamespace

import logging

import pytest
from sqlalchemy import select, text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401


def _seed_plans(s):
    from capitalguard.infrastructure.db.models import PlanDefinition, PlanLimit

    for code in ("FREE", "PRO", "ANALYST"):
        if s.get(PlanDefinition, code) is None:
            s.add(PlanDefinition(code=code, display_name=code))
    s.flush()
    have = {(r.plan_code, r.limit_key) for r in s.execute(select(PlanLimit)).scalars()}
    for p, k, v in [("FREE", "ACTIVE_TRACKED_RECS", 5), ("FREE", "HISTORICAL_FORWARDS_PER_DAY", 5), ("PRO", "ACTIVE_TRACKED_RECS", 50)]:
        if (p, k) not in have:
            s.add(PlanLimit(plan_code=p, limit_key=k, limit_value=v))
    s.flush()


def _user(s, tid):
    from capitalguard.infrastructure.db.models import User

    u = User(telegram_user_id=tid, user_type="TRADER", is_active=True)
    s.add(u)
    s.flush()
    return u


def test_assign_plan_duplicate_key_rolls_back_only_the_savepoint(factory):
    from capitalguard.application.services.entitlement_service import EntitlementService
    from capitalguard.infrastructure.db.models import UserPlanAssignment

    s = factory()
    _seed_plans(s)
    u = _user(s, 7601)
    svc = EntitlementService(billing_enabled=False)
    first, created1 = svc.assign_plan(s, u.id, "PRO", actor_user_id=None, idempotency_key="pg-k1")
    again, created2 = svc.assign_plan(s, u.id, "PRO", actor_user_id=None, idempotency_key="pg-k1")
    assert (created1, created2) == (True, False) and again.id == first.id
    other, created3 = svc.assign_plan(s, u.id, "FREE", actor_user_id=None, idempotency_key="pg-k2")  # tx still usable
    assert created3 is True
    s.commit()
    rows = s.execute(select(UserPlanAssignment).where(UserPlanAssignment.user_id == u.id)).scalars().all()
    assert sorted(r.idempotency_key for r in rows) == ["pg-k1", "pg-k2"]
    s.close()


def test_tracked_rec_shadow_db_error_leaves_the_transaction_usable(factory, monkeypatch, caplog):
    from capitalguard.application.services.entitlement_service import EntitlementService
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum

    s = factory()
    _seed_plans(s)
    u = _user(s, 7602)
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "105", "close_percent": 100}], status=UserTradeStatusEnum.ACTIVATED,
                  source_type="FORWARD", public_ref="T-PG-1")
    s.add(t)
    s.flush()

    def boom(self, session, user_id, **k):
        session.execute(text("select 1/0"))

    monkeypatch.setattr(EntitlementService, "tracked_rec_decision", boom)
    # Explicit level: capture must not depend on global logging state
    # left by earlier tests in the step (seed-dependent empty caplog).
    with caplog.at_level(logging.WARNING,
                         logger="capitalguard.application.services.entitlement_service"):
        assert EntitlementService().shadow_tracked_rec_cap(s, t) is None
    assert "tracked rec cap shadow check skipped" in caplog.text
    assert s.execute(text("select 1")).scalar() == 1  # not InFailedSqlTransaction
    _user(s, 7603)  # a later write in the same transaction
    s.commit()
    s.close()


def test_forward_cap_shadow_db_error_leaves_the_transaction_usable(factory, monkeypatch, caplog):
    from capitalguard.application.services.entitlement_service import EntitlementService
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService

    s = factory()
    _seed_plans(s)
    u = _user(s, 7604)

    def boom(self, session, user_id, **k):
        session.execute(text("select 1/0"))

    monkeypatch.setattr(EntitlementService, "historical_forward_decision", boom)
    receipt = SimpleNamespace(forwarding_user_id=u.id, id=1)
    with caplog.at_level(logging.WARNING,
                         logger="capitalguard.application.services.historical_forwarding_service"):
        assert HistoricalForwardingService()._shadow_plan_cap(s, receipt) is None
    assert "plan cap shadow check skipped" in caplog.text
    assert s.execute(text("select 1")).scalar() == 1
    _user(s, 7605)
    s.commit()
    s.close()
