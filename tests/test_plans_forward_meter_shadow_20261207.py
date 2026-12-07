"""Plans and caps PR 2: the historical-forward meter in SHADOW mode. It measures and decides; it never refuses."""
import importlib.util
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    ChannelCatalog, HistoricalForwardReceipt, PlanDefinition, PlanLimit, UserPlanAssignment,
)
from capitalguard.infrastructure.db.repository import UserRepository

MIG = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261207_add_plans_and_caps.py"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
SVC = EntitlementService(billing_enabled=False)


@pytest.fixture
def seeded(db_session):
    spec = importlib.util.spec_from_file_location("mig_plans", MIG)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for code, name in m.SEED_PLANS:
        db_session.add(PlanDefinition(code=code, display_name=name))
    db_session.flush()
    for p, k, v in m.SEED_LIMITS:
        db_session.add(PlanLimit(plan_code=p, limit_key=k, limit_value=v))
    db_session.flush()
    return db_session


def _user(s, tid):
    return UserRepository(s).find_or_create(telegram_id=tid, user_type=UserType.TRADER, first_name="P")


def _batch(s, user, code="CH-PM-1", chat=-1009100):
    cat = ChannelCatalog(telegram_channel_id=chat, channel_code=code, public_ref=code, title=code)
    s.add(cat)
    s.flush()
    return HistoricalForwardingService().start_batch(
        s, channel_catalog_id=cat.id, requested_by_user_id=user.id, expected_source_chat_id=chat, mode="BATCH", max_records=500)


def _stage(s, batch, user, n, chat=-1009100):
    return HistoricalForwardingService().stage_message(s, batch_id=batch.id, message=ForwardedMessageInput(
        receiver_chat_id=user.telegram_user_id, receiver_message_id=1000 + n, forwarding_user_id=user.id,
        source_chat_id=chat, source_message_id=500 + n, source_origin_type="CHANNEL",
        source_message_timestamp=datetime(2025, 1, 1, 10, tzinfo=timezone.utc), source_reply_to_message_id=None,
        raw_text=f"#BTCUSDT LONG Entry 100 SL 95 TP1 105 n{n}", metadata={}))


def _receipt_at(s, user, batch, when, n, status="STAGED"):
    r = HistoricalForwardReceipt(
        batch_id=batch.id, forwarding_user_id=user.id, receiver_chat_id=user.telegram_user_id,
        receiver_message_id=9000 + n, source_chat_id=-1009100, source_message_id=9000 + n, source_message_revision=0,
        source_origin_type="CHANNEL", raw_text="x", content_hash=f"h{n}", validation_status=status, metadata_json={})
    s.add(r)
    s.flush()
    r.created_at = when
    s.flush()
    return r


def test_usage_counts_only_this_users_staged_receipts_in_the_current_utc_day(seeded):
    u, other = _user(seeded, 7101), _user(seeded, 7102)
    b = _batch(seeded, u)
    _receipt_at(seeded, u, b, datetime(2026, 12, 6, 23, 59, 59, tzinfo=timezone.utc), 1)   # yesterday: not counted
    _receipt_at(seeded, u, b, datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc), 2)      # first second of today: counted
    _receipt_at(seeded, u, b, datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc), 3)
    _receipt_at(seeded, u, b, datetime(2026, 12, 8, 0, 0, 0, tzinfo=timezone.utc), 4)      # next day: not counted
    _receipt_at(seeded, u, b, datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), 5, status="REJECTED_CHANNEL")
    _receipt_at(seeded, other, b, datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), 6)     # someone else
    assert SVC.historical_forwards_used(seeded, u.id, at=NOW) == 2


def test_day_window_is_utc_midnight_to_midnight():
    start, end = EntitlementService.utc_day_window(datetime(2026, 12, 7, 23, 59, tzinfo=timezone.utc))
    assert (start, end) == (datetime(2026, 12, 7, tzinfo=timezone.utc), datetime(2026, 12, 8, tzinfo=timezone.utc))
    naive = EntitlementService.utc_day_window(datetime(2026, 12, 7, 5, 0))
    assert naive[0] == start


def test_decision_boundary_free_limit_5(seeded):
    u = _user(seeded, 7103)
    b = _batch(seeded, u)
    for i in range(5):
        _receipt_at(seeded, u, b, NOW - timedelta(hours=1), i)
    d5 = SVC.historical_forward_decision(seeded, u.id, at=NOW)
    assert (d5.allowed, d5.used, d5.limit, d5.reason) == (True, 5, 5, "WITHIN_LIMIT")
    _receipt_at(seeded, u, b, NOW - timedelta(minutes=5), 99)
    d6 = SVC.historical_forward_decision(seeded, u.id, at=NOW)
    assert (d6.allowed, d6.used, d6.limit, d6.reason) == (False, 6, 5, "OVER_LIMIT")
    assert d6.resets_at == datetime(2026, 12, 8, tzinfo=timezone.utc)


def test_admin_is_never_capped_and_analyst_plan_is_unlimited(seeded):
    u = _user(seeded, 7104)
    b = _batch(seeded, u)
    for i in range(8):
        _receipt_at(seeded, u, b, NOW - timedelta(hours=1), i)
    assert SVC.historical_forward_decision(seeded, u.id, is_admin=True, at=NOW).reason == "ADMIN_UNCAPPED"
    seeded.add(UserPlanAssignment(user_id=u.id, plan_code="ANALYST", starts_at=NOW - timedelta(days=1), source="ADMIN_GRANT",
                                  idempotency_key="t-analyst-7104"))
    seeded.flush()
    d = SVC.historical_forward_decision(seeded, u.id, at=NOW)
    assert (d.allowed, d.limit, d.reason) == (True, None, "UNLIMITED")


def test_missing_limit_row_is_reported_not_read_as_unlimited(db_session):
    u = _user(db_session, 7105)
    d = SVC.historical_forward_decision(db_session, u.id, at=NOW)
    assert (d.allowed, d.limit, d.reason) == (True, None, "NO_LIMIT_CONFIGURED")


def test_shadow_never_refuses_staging_even_far_over_the_cap(seeded, caplog, monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)
    u = _user(seeded, 7106)
    b = _batch(seeded, u)
    caplog.set_level(logging.WARNING)
    receipts = [_stage(seeded, b, u, i) for i in range(8)]  # FREE cap is 5
    assert [r.validation_status for r in receipts] == ["STAGED"] * 8
    assert seeded.execute(select(func.count()).select_from(HistoricalForwardReceipt)).scalar_one() == 8
    would = [r for r in caplog.records if "plan cap SHADOW would refuse" in r.getMessage()]
    assert len(would) == 3 and "limit=5" in would[0].getMessage()  # 6th, 7th and 8th


def test_shadow_does_not_log_for_the_admin_or_within_the_limit(seeded, caplog, monkeypatch):
    u = _user(seeded, 7107)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(u.telegram_user_id), raising=False)
    b = _batch(seeded, u)
    caplog.set_level(logging.WARNING)
    for i in range(8):
        _stage(seeded, b, u, i)
    assert not [r for r in caplog.records if "would refuse" in r.getMessage()]


def test_idempotent_retry_does_not_count_twice(seeded):
    u = _user(seeded, 7108)
    b = _batch(seeded, u)
    first = _stage(seeded, b, u, 1)
    again = _stage(seeded, b, u, 1)  # same receiver chat+message
    assert again.id == first.id
    assert SVC.historical_forwards_used(seeded, u.id) == 1


def test_shadow_failure_never_breaks_staging(seeded, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(EntitlementService, "historical_forward_decision", boom)
    u = _user(seeded, 7109)
    b = _batch(seeded, u)
    assert _stage(seeded, b, u, 1).validation_status == "STAGED"
