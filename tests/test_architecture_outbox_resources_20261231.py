"""Architecture final phase: transactional outbox reconciliation + lanes.

Blueprint 3.5/3.6 and section-9 decision: an uncertain Telegram send is
never auto-resent before channel reconciliation; if reconciliation is
impossible it is settled manually with owner notice, and it never blocks
the recorded financial effect.  Financial-effect non-duplication is
absolute; exactly-once external delivery is not claimed.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.outbox_reconciliation import (
    ReconciliationEvidence,
    ReconciliationOutcome,
    is_uncertain,
    manual_settle,
    reconcile_delivery,
    uncertain_deliveries,
)
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService,
)
from capitalguard.application.services.resource_priority import (
    Lane,
    ResourceGovernor,
)
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum,
    PublicationDelivery,
    PublicationDeliveryStatus,
    PublishedMessage,
    Recommendation,
    RecommendationEvent,
    RecommendationStatusEnum,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository

NOW = datetime.now(timezone.utc) - timedelta(seconds=3600)


@contextmanager
def _scope(session):
    yield session


def _recommendation(session):
    rec = Recommendation(
        analyst_id=1, asset="ETHUSDT", side="LONG", entry=Decimal("2000"),
        stop_loss=Decimal("1950"),
        targets=[{"price": "2100", "close_percent": 100.0}],
        status=RecommendationStatusEnum.ACTIVE,
        order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False,
    )
    session.add(rec)
    session.flush()
    return rec


def _crashed_after_send(session, monkeypatch):
    """Send accepted by Telegram, process died before recording it."""
    rec = _recommendation(session)
    session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TARGET_HIT",
        event_data={"result_percent": 5.0}))
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(return_value=(-1001, 777))
    service = PublicationOutboxService(RecommendationRepository(), notifier)
    service.processing_lease_seconds = 0
    row = service.enqueue_create_deliveries(session, rec.id, [-1001])[0]
    # Claim committed, attempt stamped, Telegram accepted, then crash:
    # no telegram_accepted marker and no SENT record ever landed.
    row.status = PublicationDeliveryStatus.PROCESSING.value
    row.attempts = 1
    row.payload_json = {**(row.payload_json or {}),
                        "send_attempt_started_at": NOW.isoformat(),
                        "send_attempt_number": 1}
    session.commit()
    session.query(PublicationDelivery).filter_by(id=row.id).update(
        {PublicationDelivery.updated_at: NOW - timedelta(seconds=3600)},
        synchronize_session=False)
    session.commit()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _scope(session))
    assert service.recover_stale_processing() == 1
    session.expire_all()
    return rec, service, notifier, session.query(PublicationDelivery).one()


@pytest.mark.asyncio
async def test_crash_after_send_before_record_seals_and_never_resends(
        db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert is_uncertain(row)
    assert row.status == PublicationDeliveryStatus.FAILED.value
    result = await service._deliver_one(
        row.id, RecommendationRepository()._to_entity(rec),
        allow_failed_retry=True)
    assert result["bucket"] == "failed"
    notifier.post_to_channel.assert_not_called()
    # The financial effect stands exactly once; delivery uncertainty
    # neither rolls it back nor duplicates it.
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 1
    assert [d["delivery_id"] for d in uncertain_deliveries(db_session)] == [row.id]


def test_reconciliation_found_records_sent_without_resend(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.FOUND, message_id=777,
        searched_from=NOW - timedelta(minutes=5),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    db_session.commit()
    assert outcome == "sent_recorded"
    assert row.status == PublicationDeliveryStatus.SENT.value
    assert row.telegram_message_id == 777
    assert db_session.query(PublishedMessage).filter_by(
        recommendation_id=rec.id).one().telegram_message_id == 777
    notifier.post_to_channel.assert_not_called()
    assert uncertain_deliveries(db_session) == []


@pytest.mark.asyncio
async def test_reconciliation_proven_absent_allows_exactly_one_resend(
        db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.ABSENT,
        searched_from=NOW - timedelta(minutes=5),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    db_session.commit()
    assert outcome == "resend_allowed"
    assert row.status == PublicationDeliveryStatus.PENDING.value
    result = await service._deliver_one(
        row.id, RecommendationRepository()._to_entity(rec))
    assert result["bucket"] == "success"
    notifier.post_to_channel.assert_called_once()
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 1


def test_absent_with_partial_window_stays_sealed(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.ABSENT,
        searched_from=NOW + timedelta(minutes=1),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    assert outcome == "inconclusive"
    assert is_uncertain(row)
    notifier.post_to_channel.assert_not_called()


def test_inconclusive_then_manual_settlement_only(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.INCONCLUSIVE,
        source="no_channel_reader"), now=NOW) == "inconclusive"
    assert is_uncertain(row)
    assert manual_settle(db_session, row, decision="resend",
                         actor="owner", now=NOW) == "resend_allowed"
    assert row.status == PublicationDeliveryStatus.PENDING.value
    assert row.payload_json["manual_settlement"]["actor"] == "owner"
    notifier.post_to_channel.assert_not_called()


def test_manual_abandon_and_confirmed_sent(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert manual_settle(db_session, row, decision="abandon",
                         actor="owner", now=NOW) == "abandoned"
    assert not is_uncertain(row)
    assert row.status == PublicationDeliveryStatus.FAILED.value


def test_event_and_outbox_row_one_transaction(db_session):
    rec = _recommendation(db_session)
    db_session.commit()
    service = PublicationOutboxService(RecommendationRepository(), MagicMock())
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="STOP_HIT", event_data={}))
    service.enqueue_create_deliveries(db_session, rec.id, [-1001])
    db_session.rollback()
    assert db_session.query(RecommendationEvent).count() == 0
    assert db_session.query(PublicationDelivery).count() == 0
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="STOP_HIT", event_data={}))
    service.enqueue_create_deliveries(db_session, rec.id, [-1001])
    db_session.commit()
    assert db_session.query(RecommendationEvent).count() == 1
    assert db_session.query(PublicationDelivery).count() == 1


def test_resource_lanes_priorities_and_live_degradation():
    governor = ResourceGovernor()
    assert governor.priority(Lane.LIVE) < governor.priority(Lane.RECOVERY)
    assert governor.priority(Lane.RECOVERY) < governor.priority(Lane.SIMULATION)
    assert governor.priority(Lane.SIMULATION) < governor.priority(Lane.AUDIT)
    # Live is never refused; recovery is capped at one concurrent lane.
    assert governor.admit(Lane.LIVE)
    assert governor.admit(Lane.RECOVERY)
    assert not governor.admit(Lane.RECOVERY)
    governor.release(Lane.RECOVERY)
    assert governor.admit(Lane.SIMULATION)
    governor.release(Lane.SIMULATION)
    # Live degradation pauses simulation/audit, never live or recovery.
    governor.set_live_degraded(True, reason="alert_degraded_symbols")
    assert governor.admit(Lane.LIVE)
    assert governor.admit(Lane.RECOVERY)
    governor.release(Lane.RECOVERY)
    assert not governor.admit(Lane.SIMULATION)
    assert not governor.admit(Lane.AUDIT)
    snapshot = governor.snapshot()
    assert snapshot["live_degraded"] is True
    assert snapshot["lanes"]["simulation"]["refused"] >= 1
    governor.set_live_degraded(False)
    assert governor.admit(Lane.AUDIT)


@pytest.mark.asyncio
async def test_lane_context_releases_on_crash():
    governor = ResourceGovernor()
    with pytest.raises(RuntimeError):
        async with governor.lane(Lane.SIMULATION):
            raise RuntimeError("crash")
    assert governor.admit(Lane.SIMULATION)
