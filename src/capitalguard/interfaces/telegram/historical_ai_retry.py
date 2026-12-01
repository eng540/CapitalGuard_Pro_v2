"""Telegram side of the durable AI retry queue.

First attempt: when every AI route failed, the message is stored (raw update) and the user gets ONE short processing
note instead of a failure message. A sweeper claims due jobs and re-runs the same forward handler on the rebuilt update;
the normal reply (card, or "not a trade idea") arrives when a route finally answers."""
from __future__ import annotations
import os

import contextvars
import logging
from typing import Any, Optional

from telegram import ReplyParameters, Update

from capitalguard.application.services import ai_retry_queue as q
from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob
from capitalguard.infrastructure.db.uow import SUPPRESS_FAILURE_REPLY, session_scope

log = logging.getLogger(__name__)

PROCESSING_NOTE = "⏳ جارٍ معالجة الرسالة. سأرد هنا تلقائيًا عند الانتهاء، لا حاجة لإعادة الإرسال."
EXHAUSTED_NOTE = "⏳ لم تتم معالجة هذه الرسالة بعد، فخدمة التحليل ما زالت غير متاحة. هي محفوظة وسأعيد المحاولة مرة كل يوم وأرد هنا عند الانتهاء."

ABANDONED_NOTE = "⚠️ تعذّر معالجة هذه الرسالة بعد محاولات متكررة على مدى أيام. لم يُحفظ شيء منها. أعد توجيهها إن كانت ما زالت تهمك."

# Shortened verdict: operational decision under owner delegation, 2026-11-30, see CG todo. After several queue
# retries where >=2 independent AI routes read the image and found no complete signal and every other route was
# only busy (429/503), say so plainly, quoting the original. The job KEEPS retrying; a later success still
# arrives as a follow-up reply.
NO_SIGNAL_VERDICT = "لم أجد توصية في الصورة بحسب القراء المتاحين، قد تكون القراءة غير مكتملة."
NO_SIGNAL_VERDICT_MIN_ATTEMPTS = 3  # the verdict may go out from the 3rd queue retry on
NO_SIGNAL_VERDICT_MIN_ROUTES = 2
VERDICT_SENT = "VERDICT_SENT"  # last_error_code marker: the shortened verdict already went out (class-like, no user text)

# Only provider-side, passing trouble is retried. Anything else (not configured, file gone, bad data) keeps the honest reply.
# SINGLE_TRUTH_PENDING is a genuine provider outage under the single-truth reader: queued and bounded by MAX_ATTEMPTS,
# then EXHAUSTED (daily) and ABANDONED with an honest note. A DISABLED reader is not transient: it gets a visible state.
TRANSIENT_CLASSES = frozenset({
    "AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED", "AI_DEADLINE", "AiProviderError",
    "AI_AI_UNREACHABLE", "AI_LLM_UNEXPECTED", "AI_AI_UNEXPECTED", "SINGLE_TRUTH_PENDING",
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

def verdict_already_sent(db_session) -> bool:
    """During a background retry whose shortened verdict already went out: the job ends here, quietly (marked done in
    the caller's transaction). The caller must not send a second plain verdict."""
    state = RETRY_STATE.get()
    if state is not None and state.get("verdict_sent"):
        mark_retry_done(db_session)
        return True
    return False


# Set only while the sweeper re-runs a stored message: the handler then reports "still failing" through this dict
# instead of enqueuing again or replying.
RETRY_STATE: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("ai_retry_state", default=None)


def mark_retry_done(db_session) -> None:
    """During a background retry: mark the job DONE in the caller's transaction (commits with the staging or reply)."""
    state = RETRY_STATE.get()
    if state is not None and state.get("job_id") is not None:
        q.mark_done(db_session, state["job_id"])
        state["marked"] = True


async def defer_provider_failure(update: Update, db_session, failure_class, no_signal_routes: int = 0, retry_after=None) -> bool:
    """Called by the forward handler when every AI route failed. True = handled here (queued, or marked for the sweeper);
    False = caller must use its normal failure reply (queueing itself failed, so be honest). `no_signal_routes` is the
    ai-service's count of independent routes that answered "no complete signal in this image" (0 = unknown)."""
    if failure_class not in TRANSIENT_CLASSES:
        return False
    state = RETRY_STATE.get()
    if state is not None:
        state["defer"] = True
        from capitalguard.application.services.retry_delay import retry_seconds
        state["retry_after"] = max(state.get("retry_after") or 0, retry_seconds(retry_after) or 0)
        try:
            state["no_signal_routes"] = int(no_signal_routes or 0)
        except (TypeError, ValueError):
            state["no_signal_routes"] = 0
        return True
    message = update.message
    try:
        if q.get_by_update_id(db_session, update.update_id) is not None:
            return True  # a redelivered update: already queued and already acknowledged, do not answer twice
        album = getattr(message, "media_group_id", None)
        try:
            sibling = q.album_has_other_job(db_session, chat_id=message.chat_id, media_group_id=album, exclude_update_id=update.update_id)
        except Exception:
            sibling = False  # a failed lookup must never stop the job from being queued
        q.enqueue(
            db_session,
            update_id=update.update_id,
            chat_id=message.chat_id,
            telegram_user_id=update.effective_user.id,
            update_json=update.to_dict(),
            retry_after=retry_after,
        )
        if sibling:
            return True  # one processing note per album: every part is still queued and ends with its own result
    except Exception as exc:  # type only: the update can hold user text
        log.error("AI retry enqueue failed: error_type=%s", type(exc).__name__)
        return False
    await message.reply_text(PROCESSING_NOTE, reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
    return True


def retry_release_age_seconds():
    """Default hold. No useful-age policy is invented; existing payloads remain intact.
    An operator must approve both release and a positive useful-age limit before retries run.
    """
    if os.getenv("AI_RETRY_RELEASE_ENABLED", "0") != "1":
        return None
    try:
        value = int(os.getenv("AI_RETRY_MAX_AGE_SECONDS", "0"))
    except ValueError:
        return None
    return value if value > 0 else None


async def retry_job_callback(context) -> None:
    """Runs one claimed job: rebuild the update, run the same handler, then finish or reschedule the job."""
    from capitalguard.interfaces.telegram.historical_forwarding_handler import direct_historical_forward_handler

    max_age = retry_release_age_seconds()
    if max_age is None:
        return
    job_id = context.job.data["job_id"]
    with session_scope() as s:
        job = s.get(AiRetryJob, job_id)
        if job is None or job.status != q.RUNNING or not job.update_json:
            return  # gone, already finished, or not claimed: nothing to run
        from datetime import datetime, timezone
        created = job.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc)-created).total_seconds() > max_age:
            return  # hold stale work intact, not a deletion or an automatic final verdict
        payload = dict(job.update_json)
        attempts = job.attempts
        verdict_sent = (job.last_error_code or "") == VERDICT_SENT
    state = {"defer": False, "job_id": job_id, "marked": False, "attempts": attempts, "no_signal_routes": 0, "verdict_sent": verdict_sent}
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
    if (
        state["defer"]
        and not verdict_sent
        and attempts >= NO_SIGNAL_VERDICT_MIN_ATTEMPTS
        and int(state.get("no_signal_routes") or 0) >= NO_SIGNAL_VERDICT_MIN_ROUTES
        and update is not None
        and update.message is not None
    ):
        # Enough independent "no signal here" readings while the rest were only busy: give the agreed plain verdict
        # once, quoting the original. The job stays queued and a later success still replies as a follow-up.
        try:
            await update.message.reply_text(NO_SIGNAL_VERDICT, reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
            verdict_sent = True
        except Exception as exc:  # type only: a failed send must not lose the job or leak text
            log.error("AI retry no-signal verdict send failed: error_type=%s", type(exc).__name__)
    with session_scope() as s:
        if error_code is None and not state["defer"]:
            q.mark_done(s, job_id)  # idempotent: normally already marked inside the handler's own transaction
            return
        if state["marked"]:
            return  # the handler committed its result before failing afterwards: never re-run it
        new_status = q.reschedule(s, job_id, VERDICT_SENT if verdict_sent else (error_code or "PROVIDER_FAILURE"), retry_after=state.get("retry_after"))
    note = EXHAUSTED_NOTE if (new_status == q.EXHAUSTED and attempts == q.MAX_ATTEMPTS) else ABANDONED_NOTE if new_status == q.ABANDONED else None
    if note and update is not None and update.message is not None:
        try:
            await update.message.reply_text(note, reply_parameters=ReplyParameters(message_id=update.message.message_id, allow_sending_without_reply=True))
        except Exception as exc:
            log.error("AI retry exhausted note failed: error_type=%s", type(exc).__name__)


async def sweep_job_callback(context) -> None:
    """Every 30 s: recover jobs a restart left RUNNING, claim due ones, run each as its own short job."""
    max_age = retry_release_age_seconds()
    if max_age is None:
        return  # no attempt increments or payload changes while deliberately paused
    try:
        with session_scope() as s:
            q.recover_stale(s)
            jobs = [(j.id, j.chat_id, j.telegram_user_id) for j in q.claim_due(s, max_age_seconds=max_age)]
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
