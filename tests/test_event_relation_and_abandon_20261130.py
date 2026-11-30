from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from capitalguard.application.services import ai_retry_queue as q
from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService as F, DiscoveredSource
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob

T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("text", [
    "وقف الخسارة: إغلاق يومي تحت 0.00975",
    "stop on a daily close above 3100",
    "stop: weekly close above 78K",
    "اغلاق شهري فوق 3200",
    "SL: إغلاق يومي بتحت 3100",
])
def test_a_close_condition_inside_a_stop_is_not_a_close_event(text):
    assert F._event_relation(text) == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")


@pytest.mark.parametrize("text", ["Trade closed at 60000", "تم إغلاق الصفقة", "final close 59000"])
def test_real_close_events_are_still_close_events(text):
    assert F._event_relation(text)[0] == "CLOSE"


def test_unknown_source_never_reuses_a_batch(db_session):
    svc = F()
    unknown = DiscoveredSource(None, "A", None, None, None, "UNVERIFIED")
    b1 = svc.start_or_reuse_auto_batch(db_session, source=unknown, requested_by_user_id=1)
    b2 = svc.start_or_reuse_auto_batch(db_session, source=unknown, requested_by_user_id=1, existing_batch_id=b1.id)
    assert b1.id != b2.id


def test_after_the_daily_tries_the_job_is_abandoned_with_payload_cleared_and_never_claimed(db_session):
    job = q.enqueue(db_session, update_id=5, chat_id=1, telegram_user_id=1, update_json={"x": 1}, now=T0)
    db_session.query(AiRetryJob).filter_by(id=job.id).update({"status": q.RUNNING, "attempts": q.MAX_ATTEMPTS + q.EXHAUSTED_DAILY_TRIES})
    assert q.reschedule(db_session, job.id, "X", now=T0) == q.ABANDONED
    db_session.expire_all()
    j = db_session.get(AiRetryJob, job.id)
    assert j.status == q.ABANDONED and j.update_json is None
    assert q.claim_due(db_session, now=T0 + timedelta(days=30)) == []


def test_http_error_is_not_transient_for_the_queue():
    from capitalguard.interfaces.telegram import historical_ai_retry as hr
    assert "AI_AI_HTTP_ERROR" not in hr.TRANSIENT_CLASSES and "AI_PROVIDER_UNAVAILABLE" in hr.TRANSIENT_CLASSES
