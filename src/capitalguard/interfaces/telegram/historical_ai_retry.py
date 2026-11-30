"""Telegram side of the durable AI retry queue.

First attempt: when every AI route failed, the message is stored (raw update) and the user gets ONE short processing
note instead of a failure message. A sweeper claims due jobs and re-runs the same forward handler on the rebuilt update;
the normal reply (card, or "not a trade idea") arrives when a route finally answers."""
from __future__ import annotations

import contextvars
import logging
from typing import Any, Optional

from telegram import Update

from capitalguard.application.services import ai_retry_queue as q
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
from capitalguard.infrastructure.db.uow import SUPPRESS_FAILURE_REPLY, session_scope

log = logging.getLogger(__name__)

PROCESSING_NOTE = "⏳ جارٍ معالجة الرسالة. سأرد هنا تلقائيًا عند الانتهاء، لا حاجة لإعادة الإرسال."
EXHAUSTED_NOTE = "⏳ لم تتم معالجة هذه الرسالة بعد، فخدمة التحليل ما زالت غير متاحة. هي محفوظة وسأعيد المحاولة مرة كل يوم وأرد هنا عند الانتهاء."

ABANDONED_NOTE = "⚠️ تعذّر معالجة هذه الرسالة بعد محاولات متكررة على مدى أيام. لم يُحفظ شيء منها. أعد توجيهها إن كانت ما زالت تهمك."

# Only provider-side, passing trouble is retried. Anything else (not configured, file gone, bad data) keeps the honest reply.
TRANSIENT_CLASSES = frozenset({
    "AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED", "AI_DEADLINE", "AiProviderError",
    "AI_AI_UNREACHABLE", "AI_LLM_UNEXPECTED", "AI_AI_UNEXPECTED",
})

# The AI ANSWERED but read nothing. Not an outage: one retry, then a plain "no trade signal" verdict (nothing saved).
EMPTY_READ = "AI_EMPTY_READ"

# APScheduler drops a job that starts more than misfire_grace_time (default 1 s) late, silently. A blocked event loop
# for 2 s then loses a finalize or retry job for good (observed: "Run time of job ... was missed by 0:00:01.7"; the card
# never arrived). A late job must still run, once.
MISFIRE_KWARGS = {"misfire_grace_time": 600, "coalesce": True}
EMPTY_READ_MAX_ATTEMPTS = 2


async def defer_empty_read(update: Update, db_session) -> bool:
    """True = handled (queued for the single retry, or retry pending). False = the caller gives the plain non-signal verdict."""
    state = RETRY_STATE.get()
    if state is not None:
        if int(state.get("attempts") or 0) >= EMPTY_READ_MAX_ATTEMPTS:
            return False
        state["defer"] = True
        return True
    return await defer_provider_failure(update, db_session, "AI_PROVIDER_UNAVAILABLE")

# Set only while the sweeper re-runs a stored message: the handler then reports "still failing" through this dict
# instead of enqueuing again or replying.
RETRY_STATE: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("ai_retry_state", default=None)


def mark_retry_done(db_session) -> None:
    """During a background retry: mark the job DONE in the caller's transaction (commits with the staging or reply)."""
    state = RETRY_STATE.get()
    if state is not None and state.get("job_id") is not None:
        q.mark_done(db_session, state["job_id"])
        state["marked"] = True


async def defer_provider_failure(update: Update, db_session, failure_class) -> bool:
    """Called by the forward handler when every AI route failed. True = handled here (queued, or marked for the sweeper);
    False = caller must use its normal failure reply (queueing itself failed, so be honest)."""
    if failure_class not in TRANSIENT_CLASSES:
        return False
    state = RETRY_STATE.get()
    if state is not None:
        state["defer"] = True
        return True
    message = update.message
    try:
        if q.get_by_update_id(db_session, update.update_id) is not None:
            return True  # a redelivered update: already queued and already acknowledged, do not answer twice
        q.enqueue(
            db_session,
            update_id=update.update_id,
            chat_id=message.chat_id,
            telegram_user_id=update.effective_user.id,
            update_json=update.to_dict(),
        )
    except Exception as exc:  # type only: the update can hold user text
        log.error("AI retry enqueue failed: error_type=%s", type(exc).__name__)
        return False
    await message.reply_text(PROCESSING_NOTE, do_quote=True, allow_sending_without_reply=True)
    return True


async def retry_job_callback(context) -> None:
    """Runs one claimed job: rebuild the update, run the same handler, then finish or reschedule the job."""
    from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler

    job_id = context.job.data["job_id"]
    with session_scope() as s:
        job = s.get(AiRetryJob, job_id)
        if job is None or job.status != q.RUNNING or not job.update_json:
            return  # gone, already finished, or not claimed: nothing to run
        payload = dict(job.update_json)
        attempts = job.attempts
    state = {"defer": False, "job_id": job_id, "marked": False, "attempts": attempts}
    token = RETRY_STATE.set(state)
    suppress = SUPPRESS_FAILURE_REPLY.set(True)
    error_code: Optional[str] = None
    update = None
    try:
        update = Update.de_json(payload, context.bot)
        await direct_historical_forward_handler(update, context)
    except Exception as exc:
        error_code = type(exc).__name__
        log.error("AI retry job %s failed: error_type=%s", job_id, error_code)
    finally:
        SUPPRESS_FAILURE_REPLY.reset(suppress)
        RETRY_STATE.reset(token)
    with session_scope() as s:
        if error_code is None and not state["defer"]:
            q.mark_done(s, job_id)  # idempotent: normally already marked inside the handler's own transaction
            return
        if state["marked"]:
            return  # the handler committed its result before failing afterwards: never re-run it
        new_status = q.reschedule(s, job_id, error_code or "PROVIDER_FAILURE")
    note = EXHAUSTED_NOTE if (new_status == q.EXHAUSTED and attempts == q.MAX_ATTEMPTS) else ABANDONED_NOTE if new_status == q.ABANDONED else None
    if note and update is not None and update.message is not None:
        try:
            await update.message.reply_text(note, do_quote=True, allow_sending_without_reply=True)
        except Exception as exc:
            log.error("AI retry exhausted note failed: error_type=%s", type(exc).__name__)


async def sweep_job_callback(context) -> None:
    """Every 30 s: recover jobs a restart left RUNNING, claim due ones, run each as its own short job."""
    try:
        with session_scope() as s:
            q.recover_stale(s)
            jobs = [(j.id, j.chat_id, j.telegram_user_id) for j in q.claim_due(s)]
    except Exception as exc:
        log.error("AI retry sweep failed: error_type=%s", type(exc).__name__)
        return
    for job_id, chat_id, user_id in jobs:
        context.job_queue.run_once(retry_job_callback, when=0, data={"job_id": job_id}, chat_id=chat_id, user_id=user_id,
                                   name=f"ai-retry-{job_id}", job_kwargs=MISFIRE_KWARGS)


def register_ai_retry_sweeper(application) -> None:
    jq = getattr(application, "job_queue", None)
    if jq is None:
        log.warning("No job queue: AI retry sweeper not scheduled.")
        return
    jq.run_repeating(sweep_job_callback, interval=30, first=20, name="ai-retry-sweeper", job_kwargs=MISFIRE_KWARGS)
