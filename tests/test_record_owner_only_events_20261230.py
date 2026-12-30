"""Owner-only system events never reach the Web record feed.

Owner decision 2026-12-30 08:04: feed/evidence gaps, degradation and
recovery are the system owner's alone — never shown to users, analysts
or followers in cards, notices or Web. Reviewer HOLD 2026-12-30 11:56
on 62613d9: ``PLAN_EVIDENCE_HELD`` still rendered «تعليق أدلة الخطة» in
the follower record. The fix filters server-side in the record read
(and the analyst's other Web event feeds), so the event never reaches
a follower/trader/analyst payload at all; the durable row stays for
owner/audit and the admin (owner) layers still show it.
"""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.analyst_workspace_read import (
    read_analyst_workspace,
)
from capitalguard.application.services.recommendation_record import (
    read_recommendation_record,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, RecommendationEvent, UserTrade,
)
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_publication_outbox import _recommendation

AT = datetime(2026, 12, 30, 6, tzinfo=timezone.utc)
ANALYST_TG, TRADER_TG, ADMIN_TG, FOLLOWER_TG = 830001, 830002, 830003, 830004
CHANNEL = -100321
HELD_LABEL = "تعليق أدلة الخطة"


@pytest.fixture
def people(db_session):
    repo = UserRepository(db_session)
    return {
        "analyst": repo.find_or_create(
            telegram_id=ANALYST_TG, is_active=True, user_type=UserType.ANALYST),
        "trader": repo.find_or_create(
            telegram_id=TRADER_TG, is_active=True, user_type=UserType.TRADER),
        "admin": repo.find_or_create(
            telegram_id=ADMIN_TG, is_active=True, user_type=UserType.TRADER),
        "follower": repo.find_or_create(
            telegram_id=FOLLOWER_TG, is_active=True, user_type=UserType.TRADER),
    }


@pytest.fixture
def record(db_session, people):
    rec = _recommendation(db_session)
    rec.analyst_id = people["analyst"].id
    rec.public_ref = "REC-OWNER-ONLY-FIXTURE"
    for index, event_type in enumerate(
            ("CREATED_PENDING", "ACTIVATED", "PLAN_EVIDENCE_HELD", "TP1_HIT")):
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type=event_type,
            event_timestamp=AT + timedelta(minutes=index),
            event_data={"mode": "NATIVE_PLAN", "revision": 1,
                        "reason": "FEED_GAP"}
            if event_type == "PLAN_EVIDENCE_HELD" else {}))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL,
        telegram_message_id=11, operation="CREATE", status="SENT",
        idempotency_key="owner-only:create", created_at=AT, sent_at=AT,
        payload_json={"text": "card"}))
    db_session.add(PublishedMessage(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL,
        telegram_message_id=11))
    db_session.add(UserTrade(
        user_id=people["trader"].id, source_recommendation_id=rec.id,
        public_ref="USR-OWNER-ONLY/T-1", tracking_kind="PERSONAL",
        asset=rec.asset, side=rec.side, entry=rec.entry,
        stop_loss=rec.stop_loss, targets=rec.targets,
        open_size_percent=Decimal("50"), pnl_percentage=Decimal("0.50")))
    db_session.flush()
    return rec


def _labels(out):
    return [event["label_ar"] for event in out["record"]["events"]]


def test_follower_member_never_sees_held_event(db_session, people, record):
    out = read_recommendation_record(
        db_session, "REC-OWNER-ONLY-FIXTURE", actor=people["follower"],
        authorized_channels=frozenset({CHANNEL}))
    assert HELD_LABEL not in _labels(out)
    assert HELD_LABEL not in json.dumps(out, ensure_ascii=False)
    # Ordinary events stay, in order.
    assert _labels(out) == ["أُنشئت بانتظار التفعيل", "تفعيل الدخول",
                            "تحقّق الهدف 1"]


def test_trader_never_sees_held_event(db_session, people, record):
    # Own-trade layer carries no recommendation events at all...
    out = read_recommendation_record(
        db_session, "REC-OWNER-ONLY-FIXTURE", layer="trader",
        actor=people["trader"])
    assert HELD_LABEL not in json.dumps(out, ensure_ascii=False)
    # ...and as a verified channel member the follower layer hides it too.
    out = read_recommendation_record(
        db_session, "REC-OWNER-ONLY-FIXTURE", actor=people["trader"],
        authorized_channels=frozenset({CHANNEL}))
    assert HELD_LABEL not in _labels(out)
    assert "تحقّق الهدف 1" in _labels(out)


def test_owning_analyst_never_sees_held_event(db_session, people, record):
    # The analyst is not the system owner: their follower layer and
    # their workspace latest-events both hide the held event.
    out = read_recommendation_record(
        db_session, "REC-OWNER-ONLY-FIXTURE", actor=people["analyst"])
    assert HELD_LABEL not in _labels(out)
    assert "تحقّق الهدف 1" in _labels(out)
    workspace = read_analyst_workspace(db_session, people["analyst"])
    latest = [event["label_ar"]
              for pub in workspace["publications"]
              for event in pub["latest_events"]]
    assert HELD_LABEL not in latest
    assert "تحقّق الهدف 1" in latest


def test_owner_admin_still_sees_held_event_and_row_stays(
        db_session, people, record):
    for layer in ("follower", "admin"):
        out = read_recommendation_record(
            db_session, "REC-OWNER-ONLY-FIXTURE", layer=layer,
            actor=people["admin"], is_admin=True)
        assert HELD_LABEL in _labels(out), layer
    # Hiding is a read filter only: the durable event row is untouched.
    rows = db_session.query(RecommendationEvent).filter_by(
        recommendation_id=record.id, event_type="PLAN_EVIDENCE_HELD").all()
    assert len(rows) == 1
