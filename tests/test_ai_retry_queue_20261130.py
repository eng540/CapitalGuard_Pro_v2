"""Durable AI retry queue: queue logic (DB) and the Telegram side (processing note, sweeper, retry job)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telegram import Update

from capitalguard.application.services import ai_retry_queue as q
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
from capitalguard.interfaces.telegram import historical_ai_retry as hr

BUSY_CLS = "AI_PROVIDER_UNAVAILABLE"
T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _explicit_retry_release(monkeypatch):
    # Tests exercise retry machinery under an explicit synthetic useful-age policy, not production defaults.
    monkeypatch.setenv("AI_RETRY_RELEASE_ENABLED", "1")
    monkeypatch.setenv("AI_RETRY_MAX_AGE_SECONDS", "999999999")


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
    message_id = 11

    def __init__(self):
        self.sent = []

    async def reply_text(self, t, **k):
        self.sent.append(t)


def _update(uid=7, msg=None):
    return SimpleNamespace(update_id=uid, message=msg or _Msg(), effective_user=SimpleNamespace(id=9), to_dict=lambda: {"update_id": uid, "message": {"text": "x"}})


def test_first_failure_queues_and_sends_exactly_one_processing_note(db_session):
    u = _update()
    assert asyncio.run(hr.defer_provider_failure(u, db_session, BUSY_CLS)) is True
    assert u.message.sent == [hr.PROCESSING_NOTE]
    assert q.get_by_update_id(db_session, 7).status == q.QUEUED
    assert "غير متاحة" not in hr.PROCESSING_NOTE and "أعد" not in hr.PROCESSING_NOTE.replace("إعادة الإرسال", "")


def test_redelivered_update_is_queued_once_and_answered_once(db_session):
    u1, u2 = _update(), _update()
    asyncio.run(hr.defer_provider_failure(u1, db_session, BUSY_CLS))
    asyncio.run(hr.defer_provider_failure(u2, db_session, BUSY_CLS))
    assert u1.message.sent == [hr.PROCESSING_NOTE] and u2.message.sent == []
    assert db_session.query(AiRetryJob).filter_by(update_id=7).count() == 1


def test_queue_failure_falls_back_to_the_honest_reply_not_silence():
    u = _update()
    assert asyncio.run(hr.defer_provider_failure(u, object(), BUSY_CLS)) is False  # no usable session
    assert u.message.sent == []


def test_during_a_retry_the_handler_marks_defer_without_enqueue_or_reply(db_session):
    u = _update()
    state = {"defer": False}
    tok = hr.RETRY_STATE.set(state)
    try:
        assert asyncio.run(hr.defer_provider_failure(u, db_session, BUSY_CLS)) is True
    finally:
        hr.RETRY_STATE.reset(tok)
    assert state["defer"] is True and u.message.sent == [] and q.get_by_update_id(db_session, 7) is None


def _run_job(monkeypatch, db_session, handler, attempts=1, last_error_code=None):
    """Run retry_job_callback against the test session with a fake handler and a fake rebuilt update."""
    from contextlib import contextmanager

    job = _enq(db_session, uid=11)
    db_session.query(AiRetryJob).filter_by(id=job.id).update({"status": q.RUNNING, "attempts": attempts})
    job.last_error_code = last_error_code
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
    jq = SimpleNamespace(run_once=lambda cb, when, data, chat_id, user_id, name, job_kwargs=None: runs.append((cb, data, chat_id, user_id)))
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


def test_permanent_failure_classes_are_not_queued_they_keep_the_honest_reply(db_session):
    for cls in ("AI_IMAGE_SERVICE_NOT_CONFIGURED", "AI_TELEGRAM_FILE_UNAVAILABLE", "AI_VALIDATION_ERROR", "AI_NOT_CONFIGURED", "BAD_REPLY", None):
        u = _update(uid=900)
        assert asyncio.run(hr.defer_provider_failure(u, db_session, cls)) is False
        assert u.message.sent == [] and q.get_by_update_id(db_session, 900) is None


def test_done_job_drops_the_stored_update_text(db_session):
    job = _enq(db_session)
    q.mark_done(db_session, job.id)
    db_session.expire_all()
    assert db_session.get(AiRetryJob, job.id).update_json is None


def test_missing_or_finished_job_returns_quietly_and_never_runs_the_handler(monkeypatch, db_session):
    from contextlib import contextmanager

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hr, "session_scope", scope)
    ran = []

    async def handler(update, context):
        ran.append(1)

    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    monkeypatch.setattr(h, "direct_historical_forward_handler", handler)
    asyncio.run(hr.retry_job_callback(SimpleNamespace(job=SimpleNamespace(data={"job_id": 99999}), bot=None)))  # no such row
    job = _enq(db_session, uid=31)
    q.mark_done(db_session, job.id)
    asyncio.run(hr.retry_job_callback(SimpleNamespace(job=SimpleNamespace(data={"job_id": job.id}), bot=None)))  # DONE
    queued = _enq(db_session, uid=32)  # QUEUED, not claimed
    asyncio.run(hr.retry_job_callback(SimpleNamespace(job=SimpleNamespace(data={"job_id": queued.id}), bot=None)))
    assert ran == []


def test_running_the_retry_twice_does_not_run_the_handler_twice(monkeypatch, db_session):
    calls = []

    async def handler(update, context):
        calls.append(1)
        hr.mark_retry_done(db_session)  # what the real handler does in the staging transaction

    j, _ = _run_job(monkeypatch, db_session, handler)
    assert j.status == q.DONE and calls == [1]
    from contextlib import contextmanager

    @contextmanager
    def scope():
        yield db_session

    monkeypatch.setattr(hr, "session_scope", scope)
    asyncio.run(hr.retry_job_callback(SimpleNamespace(job=SimpleNamespace(data={"job_id": j.id}), bot=None)))
    assert calls == [1]


def test_handler_failing_after_its_result_was_committed_is_not_rerun(monkeypatch, db_session):
    async def handler(update, context):
        hr.mark_retry_done(db_session)
        raise RuntimeError("after staging")

    j, msg = _run_job(monkeypatch, db_session, handler)
    assert j.status == q.DONE and msg.sent == []


def test_exhausted_rows_are_retried_daily_and_listed(db_session):
    job = _enq(db_session)
    (c,) = q.claim_due(db_session, now=T0 + timedelta(seconds=61))
    db_session.query(AiRetryJob).filter_by(id=job.id).update({"attempts": q.MAX_ATTEMPTS})
    assert q.reschedule(db_session, job.id, "X", now=T0) == q.EXHAUSTED
    assert [j.id for j in q.list_exhausted(db_session)] == [job.id]
    assert q.claim_due(db_session, now=T0 + timedelta(hours=23)) == []
    (again,) = q.claim_due(db_session, now=T0 + timedelta(hours=25))
    assert again.id == job.id and again.status == q.RUNNING


def test_the_exhausted_note_is_honest_and_sent_once():
    assert "لم تتم معالجة" in hr.EXHAUSTED_NOTE and "كل يوم" in hr.EXHAUSTED_NOTE


def test_a_handler_error_during_retry_is_not_announced_by_the_unit_of_work(monkeypatch):
    """The real uow_transaction wrapper: SAFE_FAILURE_TEXT must stay silent while a queued message is retried."""
    from capitalguard.infrastructure.db import uow

    replies = []

    class Sess:
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    monkeypatch.setattr(uow, "SessionScoped", SimpleNamespace(__call__=None, remove=lambda: None), raising=False)
    monkeypatch.setattr(uow, "SessionScoped", type("S", (), {"__new__": lambda cls: Sess(), "remove": staticmethod(lambda: None)}))
    monkeypatch.setattr(uow, "UserRepository", lambda s: SimpleNamespace(find_by_telegram_id=lambda i: SimpleNamespace(id=1)))

    class M:
        async def reply_text(self, t): replies.append(t)

    upd = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=M())

    @uow.uow_transaction
    async def boom(update, context, db_session=None, db_user=None):
        raise ValueError("x")

    for suppressed, expect in ((True, []), (False, [uow.SAFE_FAILURE_TEXT])):
        replies.clear()
        tok = uow.SUPPRESS_FAILURE_REPLY.set(suppressed)
        try:
            with pytest.raises(ValueError):
                asyncio.run(boom(upd, None))
        finally:
            uow.SUPPRESS_FAILURE_REPLY.reset(tok)
        assert replies == expect


def test_after_the_shortened_verdict_an_all_malformed_end_sends_nothing_and_marks_done(monkeypatch, db_session):
    seen = {}

    async def handler(update, context):
        seen["quiet"] = hr.verdict_already_sent(db_session)
        if not seen["quiet"]:
            await update.message.reply_text("plain verdict")

    job, msg = _run_job(monkeypatch, db_session, handler, attempts=4, last_error_code=hr.VERDICT_SENT)
    assert seen["quiet"] is True and msg.sent == [] and job.status == q.DONE


def test_without_a_prior_verdict_the_plain_verdict_still_goes_out(monkeypatch, db_session):
    seen = {}

    async def handler(update, context):
        seen["quiet"] = hr.verdict_already_sent(db_session)
        if not seen["quiet"]:
            await update.message.reply_text("plain verdict")

    job, msg = _run_job(monkeypatch, db_session, handler, attempts=2, last_error_code="AI_PROVIDER_UNAVAILABLE")
    assert seen["quiet"] is False and msg.sent == ["plain verdict"]


def test_verdict_already_sent_is_false_outside_a_retry(db_session):
    assert hr.verdict_already_sent(db_session) is False


def _album_update(uid, group):
    msg = _Msg()
    msg.media_group_id = group
    return SimpleNamespace(update_id=uid, message=msg, effective_user=SimpleNamespace(id=9),
                           to_dict=lambda: {"update_id": uid, "message": {"text": "x", "media_group_id": group}})


def test_an_album_gets_one_processing_note_and_every_part_is_still_queued(db_session):
    parts = [_album_update(u, "ALB1") for u in (31, 32, 33)]
    for p in parts:
        assert asyncio.run(hr.defer_provider_failure(p, db_session, BUSY_CLS)) is True
    assert [p.message.sent for p in parts] == [[hr.PROCESSING_NOTE], [], []]
    assert all(q.get_by_update_id(db_session, u).status == q.QUEUED for u in (31, 32, 33))


def test_two_different_albums_or_single_photos_each_keep_their_own_note(db_session):
    a, b, c, d = _album_update(41, "A"), _album_update(42, "B"), _update(uid=43), _update(uid=44)
    for p in (a, b, c, d):
        asyncio.run(hr.defer_provider_failure(p, db_session, BUSY_CLS))
    assert all(p.message.sent == [hr.PROCESSING_NOTE] for p in (a, b, c, d))


def test_a_failed_album_lookup_never_stops_the_job_from_being_queued(db_session, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db hiccup")
    monkeypatch.setattr(q, "album_has_other_job", boom)
    p = _album_update(51, "ALB9")
    assert asyncio.run(hr.defer_provider_failure(p, db_session, BUSY_CLS)) is True
    assert q.get_by_update_id(db_session, 51).status == q.QUEUED and p.message.sent == [hr.PROCESSING_NOTE]


def test_paused_sweeper_preserves_payload_status_attempts(monkeypatch,db_session):
    monkeypatch.delenv('AI_RETRY_RELEASE_ENABLED',raising=False)
    j=_enq(db_session,uid=902)
    before=(j.status,j.attempts,dict(j.update_json))
    monkeypatch.setattr(hr,'session_scope',lambda:(_ for _ in ()).throw(AssertionError('paused must not touch DB')))
    asyncio.run(hr.sweep_job_callback(SimpleNamespace(job_queue=None)))
    asyncio.run(hr.retry_job_callback(SimpleNamespace(job=SimpleNamespace(data={'job_id':j.id}))))
    assert (j.status,j.attempts,j.update_json)==before


def test_age_filter_holds_old_rows_without_mutation(db_session):
    j=_enq(db_session,uid=903)
    j.created_at=T0
    db_session.flush()
    assert q.claim_due(db_session,now=T0+timedelta(days=2),max_age_seconds=3600)==[]
    assert j.status==q.QUEUED and j.attempts==0 and j.update_json is not None


def test_release_requires_explicit_positive_age(monkeypatch):
    monkeypatch.setenv('AI_RETRY_RELEASE_ENABLED','1')
    for value in ('0','bad','-1',''):
        monkeypatch.setenv('AI_RETRY_MAX_AGE_SECONDS',value)
        assert hr.retry_release_age_seconds() is None
