"""Plan 3.3: declared cost/abuse/rate limits for the open channel audit.

Proves the daily ceiling the cooldown alone could not give, that every
refusal names its limit with a proven wait, and that AI-reading cost is
measured per post against the report denominator (unknown stays unknown).
"""
from datetime import datetime, timedelta, timezone

import itertools

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from capitalguard.application.services import channel_audit_service as audit
from capitalguard.application.services.channel_audit_scope import (
    PublicChannelSource, current_rate_limits,
)
from capitalguard.infrastructure.db.models import Base, HistoricalImportBatch, User


@pytest.fixture()
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _actor(session):
    user = User(telegram_user_id=910033)
    session.add(user)
    session.flush()
    return user.id


def _past_audit(session, actor_id, *, hours_ago, phase="FINISHED"):
    batch = HistoricalImportBatch(
        batch_ref=f"rate33-{actor_id}-{hours_ago}-{phase}-{next(_counter)}", manifest_hash="h",
        source_kind="PUBLIC_CHANNEL_PREVIEW", requested_by_user_id=actor_id,
        created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        metadata_json={"channel_audit": {"phase": phase}},
    )
    session.add(batch)
    session.flush()
    return batch


_counter = itertools.count()
SOURCE = PublicChannelSource.from_input("https://t.me/example_channel")


def test_declared_limits_are_the_single_reference():
    limits = current_rate_limits()
    assert limits == {"cooldown_minutes": 10, "max_active_per_actor": 1,
                      "max_active_global": 2, "max_per_actor_per_day": 6,
                      "day_window_hours": 24, "max_reader_sends_per_post": 3}


def test_daily_ceiling_refuses_with_named_limit_and_wait(session):
    actor = _actor(session)
    for hours in (23, 20, 16, 12, 8, 4):
        _past_audit(session, actor, hours_ago=hours)
    with pytest.raises(audit.ChannelAuditBusy) as caught:
        audit.reserve_public_audit(session, actor_id=actor, source=SOURCE,
                                  agreed_limits={"max_posts": 200, "max_pages": 10,
                                                 "read_budget_seconds": 45})
    assert caught.value.reason == "CHANNEL_AUDIT_DAILY_LIMIT"
    # Oldest audit leaves the 24h window in about an hour.
    assert 3500 < caught.value.retry_after_seconds <= 3601


def test_cooldown_refusal_names_limit_and_wait(session):
    actor = _actor(session)
    _past_audit(session, actor, hours_ago=0.05)  # 3 minutes ago
    with pytest.raises(audit.ChannelAuditBusy) as caught:
        audit.reserve_public_audit(session, actor_id=actor, source=SOURCE,
                                  agreed_limits={"max_posts": 200, "max_pages": 10,
                                                 "read_budget_seconds": 45})
    assert caught.value.reason == "CHANNEL_AUDIT_COOLDOWN"
    assert 400 < caught.value.retry_after_seconds <= 421


def test_active_limit_is_distinct_from_capacity(session):
    actor = _actor(session)
    other = User(telegram_user_id=910034)
    session.add(other)
    session.flush()
    _past_audit(session, actor, hours_ago=1, phase="PROCESSING")
    with pytest.raises(audit.ChannelAuditBusy) as caught:
        audit.reserve_public_audit(session, actor_id=actor, source=SOURCE,
                                  agreed_limits={"max_posts": 200, "max_pages": 10,
                                                 "read_budget_seconds": 45})
    assert caught.value.reason == "CHANNEL_AUDIT_ACTIVE_LIMIT"


def test_within_limits_reservation_still_opens(session):
    actor = _actor(session)
    _past_audit(session, actor, hours_ago=2)
    batch = audit.reserve_public_audit(session, actor_id=actor, source=SOURCE,
                                       agreed_limits={"max_posts": 200, "max_pages": 10,
                                                      "read_budget_seconds": 45})
    assert batch.id is not None


def test_ai_cost_measured_against_denominator_and_unknown_stays_unknown():
    items = [
        {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS", "ai_read_sends": 1},
        {"state": "NON_AUDITABLE", "reason": "EXTRACTION_UNAVAILABLE", "ai_read_sends": 3},
        {"state": "EXCLUDED", "reason": "NON_SIGNAL", "ai_read_sends": 0},
    ]
    cost = audit._ai_cost(items, {"phase": "FINISHED", "scope_complete": True})
    assert cost["posts_sent_to_reader"] == 2
    assert cost["reader_sends"] == 4
    assert cost["measured_posts"] == 3
    assert cost["denominator"] == 2  # full replay + non-auditable, excluded out
    assert cost["observed"] == 3
    legacy = [{"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS"}]
    assert audit._ai_cost(legacy, {"phase": "FINISHED", "scope_complete": True}) is None
    partial = items + [{"state": "NON_AUDITABLE", "reason": "AUDIT_TIME_BUDGET"}]
    assert audit._ai_cost(partial, {"phase": "FINISHED", "scope_complete": True}) is None
