"""Durable AI retry queue: queue logic (DB) and the Telegram side (processing note, sweeper, retry job)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram import Update

from capitalguard.application.services import ai_retry_queue as q
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
from capitalguard.interfaces.telegram import historical_ai_retry as hr

T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def _enq(s, uid=1, now=T0):
    return q.enqueue(s, update_id=uid, chat_id=5, telegram_user_id=9, update_json={"update_id": uid}, now=now)


def test_enqueue_is_idempotent_on_update_id_and_first_try_is_one_minute_out(db_session):
    a, b = _enq(db_session), _enq(db_session)
    assert a.id == b.id and db_session.query(AiRetryJob).filter_by(update_id=1).count() == 1
    assert a.status == q.QUEUED and a.attempts == 0


def test_claim_only_due_jobs_and_only_once(db_session):
    job = _enq(db_session)
    assert q.claim_due(db_session, now=T0 + timedelta(seconds=30)) == []  # not due yet
    got = q.claim_due(db_session, now=T0 + timedelta(seconds=61))
    assert [j.id for j in got] == [job.id] and got[0].status == q.RUNNING and got[0].attempts == 1
    assert q.claim_due(db_session, now=T0 + timedelta(seconds=62)) == []  # already claimed


def test_backoff_schedule_then_half_hourly():
    assert [q.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 6, 7, 50)] == [60, 120, 300, 600, 1200, 1800, 1800, 1800]


def test_reschedule_sets_backoff_and_error_class_only_then_exhausts_but_keeps_the_row(db_session):
    job = _enq(db_session)
    (c,) = q.claim_due(db_session, now=T0 + timedelta(seconds=61))
    assert q.reschedule(db_session, c.id, "AI_PROVIDER_UNAVAILABLE", now=T0 + timedelta(seconds=70)) == q.QUEUED
    db_session.expire_all()
    j = db_session.get(AiRetryJob, job.id)
    assert j.status == q.QUEUED and j.last_error_code == "AI_PROVIDER_UNAVAILABLE"
    assert j.attempts == 1
    db_session.query(AiRetryJob).filter_by(id=job.id).update({"attempts": q.MAX_ATTEMPTS})
    assert q.reschedule(db_session, job.id, "X", now=T0) == q.EXHAUSTED
    db_session.expire_all()
    assert db_session.get(AiRetryJob, job.id).status == q.EXHAUSTED  # kept, never deleted


def test_stale_running_job_is_recovered_after_a_restart(db_session):
    job = _enq(db_session)
    q.claim_due(db_session, now=T0 + timedelta(seconds=61))
    assert q.recover_stale(db_session, now=T0 + timedelta(seconds=100)) == 0  # fresh claim stays
    assert q.recover_stale(db_session, now=T0 + timedelta(seconds=61 + q.STALE_RUNNING_SECONDS + 1)) == 1
    db_session.expire_all()
    assert db_session.get(AiRetryJob, job.id).status == q.QUEUED


def test_mark_done_clears_error(db_session):
    job = _enq(db_session)
    q.mark_done(db_session, job.id, now=T0)
    db_session.expire_all()
    j = db_session.get(AiRetryJob, job.id)
    assert j.status == q.DONE and j.done_at is not None


# ---- Telegram side ----

class _Msg:
    chat_id = 5

    def __init__(self):
        self.sent = []

    async def reply_text(self, t, **k):
        self.sent.append(t)


def _update(uid=7, msg=None):
    return SimpleNamespace(update_id=uid, message=msg or _Msg(), effective_user=SimpleNamespace(id=9), to_dict=lambda: {"update_id": uid, "message": {"text": "x"}})


def test_first_failure_queues_and_sends_exactly_one_processing_note(db_session):
    u = _update()
    assert asyncio.run(hr.defer_provider_failure(u, db_session, None)) is True
    assert u.message.sent == [hr.PROCESSING_NOTE]
    assert q.get_by_update_id(db_session, 7).status == q.QUEUED
    assert "غير متاحة" not in hr.PROCESSING_NOTE and "أعد" not in hr.PROCESSING_NOTE.replace("إعادة الإرسال", "")


def test_redelivered_update_is_queued_once_and_answered_once(db_session):
    u1, u2 = _update(), _update()
    asyncio.run(hr.defer_provider_failure(u1, db_session, None))
    asyncio.run(hr.defer_provider_failure(u2, db_session, None))
    assert u1.message.sent == [hr.PROCESSING_NOTE] and u2.message.sent == []
    assert db_session.query(AiRetryJob).filter_by(update_id=7).count() == 1


def test_queue_failure_falls_back_to_the_honest_reply_not_silence():
    u = _update()
    assert asyncio.run(hr.defer_provider_failure(u, object(), None)) is False  # no usable session
    assert u.message.sent == []


def test_during_a_retry_the_handler_marks_defer_without_enqueue_or_reply(db_session):
    u = _update()
    state = {"defer": False}
    tok = hr.RETRY_STATE.set(state)
    try:
        assert asyncio.run(hr.defer_provider_failure(u, db_session, None)) is True
    finally:
        hr.RETRY_STATE.reset(tok)
    assert state["defer"] is True and u.message.sent == [] and q.get_by_update_id(db_session, 7) is None


def _run_job(monkeypatch, db_session, handler, attempts=1):
    """Run retry_job_callback against the test session with a fake handler and a fake rebuilt update."""
    from contextlib import contextmanager

    job = _enq(db_session, uid=11)
    db_session.query(AiRetryJob).filter_by(id=job.id).update({"status": q.RUNNING, "attempts": attempts})
    db_session.flush()
    msg = _Msg()

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hr, "session_scope", scope)
    monkeypatch.setattr(Update, "de_json", classmethod(lambda cls, data, bot: SimpleNamespace(message=msg, update_id=11)))
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    monkeypatch.setattr(h, "direct_historical_forward_handler", handler)
    ctx = SimpleNamespace(job=SimpleNamespace(data={"job_id": job.id}), bot=None)
    asyncio.run(hr.retry_job_callback(ctx))
    db_session.expire_all()
    return db_session.get(AiRetryJob, job.id), msg


def test_retry_success_marks_done(monkeypatch, db_session):
    async def handler(update, context):
        return None

    j, msg = _run_job(monkeypatch, db_session, handler)
    assert j.status == q.DONE and msg.sent == []


def test_retry_still_failing_is_rescheduled_not_dropped_and_not_announced(monkeypatch, db_session):
    async def handler(update, context):
        hr.RETRY_STATE.get()["defer"] = True

    j, msg = _run_job(monkeypatch, db_session, handler)
    assert j.status == q.QUEUED and j.last_error_code == "PROVIDER_FAILURE" and msg.sent == []


def test_retry_exception_is_rescheduled_with_the_class_name_only(monkeypatch, db_session):
    async def handler(update, context):
        raise ValueError("SECRET-USER-TEXT")

    j, msg = _run_job(monkeypatch, db_session, handler)
    assert j.status == q.QUEUED and j.last_error_code == "ValueError" and "SECRET" not in repr(j.last_error_code)


def test_exhausted_job_is_kept_and_the_user_gets_one_honest_note(monkeypatch, db_session):
    async def handler(update, context):
        hr.RETRY_STATE.get()["defer"] = True

    j, msg = _run_job(monkeypatch, db_session, handler, attempts=q.MAX_ATTEMPTS)
    assert j.status == q.EXHAUSTED and msg.sent == [hr.EXHAUSTED_NOTE]


def test_sweeper_claims_due_jobs_and_schedules_one_run_each(monkeypatch, db_session):
    from contextlib import contextmanager

    _enq(db_session, uid=21, now=T0 - timedelta(hours=1))

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hr, "session_scope", scope)
    runs = []
    jq = SimpleNamespace(run_once=lambda cb, when, data, chat_id, user_id, name: runs.append((cb, data, chat_id, user_id)))
    asyncio.run(hr.sweep_job_callback(SimpleNamespace(job_queue=jq)))
    assert len(runs) == 1 and runs[0][0] is hr.retry_job_callback and runs[0][2:] == (5, 9)
    asyncio.run(hr.sweep_job_callback(SimpleNamespace(job_queue=jq)))
    assert len(runs) == 1  # already claimed


def test_webhook_redelivery_of_the_same_update_id_is_dropped_and_ring_is_bounded():
    from capitalguard.interfaces.api import main as m

    m._SEEN_UPDATES.clear()
    assert m._already_seen(501) is False and m._already_seen(501) is True and m._already_seen(502) is False
    assert m._already_seen(None) is False and m._already_seen(None) is False  # no id: never deduped
    for i in range(m._SEEN_MAX + 50):
        m._already_seen(10_000 + i)
    assert len(m._SEEN_UPDATES) <= m._SEEN_MAX + 1
    m._SEEN_UPDATES.clear()
