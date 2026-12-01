"""Durable retry queue for messages whose AI reading failed on every provider route (pure DB logic, no Telegram).

Claim is an atomic UPDATE guarded by the status (only one worker can move QUEUED to RUNNING). A job left RUNNING by a
restart is returned to QUEUED by `recover_stale`. Jobs are never deleted: they end DONE or EXHAUSTED."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import select, update

from capitalguard.infrastructure.db.models.ai_retry_job import AiRetryJob

QUEUED, RUNNING, DONE, EXHAUSTED, ABANDONED = "QUEUED", "RUNNING", "DONE", "EXHAUSTED", "ABANDONED"
BACKOFF_SECONDS = (60, 120, 300, 600, 1200, 1800)  # then 1800 every time
MAX_ATTEMPTS = 100  # about 2 days of half-hourly tries; then EXHAUSTED, retried once a day and kept
EXHAUSTED_RETRY_SECONDS = 86400
EXHAUSTED_DAILY_TRIES = 14  # then ABANDONED: payload cleared, one honest final note, row kept
STALE_RUNNING_SECONDS = 600


def backoff_seconds(attempts: int) -> int:
    """Wait before the next try, given how many tries have already run (1 = the first retry has just failed)."""
    i = max(1, int(attempts)) - 1
    return BACKOFF_SECONDS[i] if i < len(BACKOFF_SECONDS) else BACKOFF_SECONDS[-1]


def _now(now: Optional[datetime]) -> datetime:
    return now or datetime.now(timezone.utc)


def get_by_update_id(session, update_id: int) -> Optional[AiRetryJob]:
    return session.execute(select(AiRetryJob).where(AiRetryJob.update_id == update_id)).scalar_one_or_none()


def enqueue(session, *, update_id: int, chat_id: int, telegram_user_id: int, update_json: dict, kind: str = "FORWARD",
            now: Optional[datetime] = None, retry_after=None) -> AiRetryJob:
    """Idempotent on update_id: a redelivered update returns the existing job."""
    existing = get_by_update_id(session, update_id)
    if existing is not None:
        return existing
    t = _now(now)
    from .retry_delay import retry_seconds
    delay=max(BACKOFF_SECONDS[0], retry_seconds(retry_after) or 0)
    job = AiRetryJob(update_id=update_id, chat_id=chat_id, telegram_user_id=telegram_user_id, kind=kind,
                     update_json=update_json, status=QUEUED, attempts=0,
                     next_attempt_at=t + timedelta(seconds=delay))
    session.add(job)
    session.flush()
    return job


ALBUM_WINDOW_SECONDS = 900


def album_has_other_job(session, *, chat_id: int, media_group_id, exclude_update_id: int, now: Optional[datetime] = None) -> bool:
    """True when another recent job in this chat belongs to the same Telegram album (media_group_id)."""
    if not media_group_id:
        return False
    since = _now(now) - timedelta(seconds=ALBUM_WINDOW_SECONDS)
    rows = session.execute(
        select(AiRetryJob.update_json).where(AiRetryJob.chat_id == chat_id, AiRetryJob.update_id != exclude_update_id, AiRetryJob.created_at >= since)
    ).scalars().all()
    for payload in rows:
        msg = (payload or {}).get("message") if isinstance(payload, dict) else None
        if isinstance(msg, dict) and str(msg.get("media_group_id") or "") == str(media_group_id):
            return True
    return False


def recover_stale(session, now: Optional[datetime] = None) -> int:
    t = _now(now)
    res = session.execute(
        update(AiRetryJob)
        .where(AiRetryJob.status == RUNNING, AiRetryJob.claimed_at < t - timedelta(seconds=STALE_RUNNING_SECONDS))
        .values(status=QUEUED, next_attempt_at=t)
        .execution_options(synchronize_session=False)
    )
    return int(res.rowcount or 0)


def claim_due(session, now: Optional[datetime] = None, limit: int = 5, max_age_seconds: Optional[int] = None) -> List[AiRetryJob]:
    t = _now(now)
    age_filter = [AiRetryJob.created_at >= t-timedelta(seconds=max_age_seconds)] if max_age_seconds is not None else []
    ids = session.execute(
        select(AiRetryJob.id, AiRetryJob.status).where(AiRetryJob.status.in_((QUEUED, EXHAUSTED)), AiRetryJob.next_attempt_at <= t, *age_filter)
        .order_by(AiRetryJob.next_attempt_at).limit(limit)
    ).all()
    claimed: List[AiRetryJob] = []
    for job_id, prior in ids:
        res = session.execute(
            update(AiRetryJob)
            .where(AiRetryJob.id == job_id, AiRetryJob.status == prior)
            .values(status=RUNNING, claimed_at=t, attempts=AiRetryJob.attempts + 1)
        )
        if res.rowcount == 1:
            session.expire_all()
            claimed.append(session.get(AiRetryJob, job_id))
    return claimed


def mark_done(session, job_id: int, now: Optional[datetime] = None) -> None:
    session.execute(update(AiRetryJob).where(AiRetryJob.id == job_id).values(status=DONE, done_at=_now(now), last_error_code=None, update_json=None))


def reschedule(session, job_id: int, error_code: str, now: Optional[datetime] = None, retry_after=None) -> str:
    """Back to QUEUED with backoff, or EXHAUSTED (kept) once MAX_ATTEMPTS is reached. Returns the new status."""
    t = _now(now)
    job = session.get(AiRetryJob, job_id)
    if job is None:
        return DONE
    from .retry_delay import retry_seconds
    delay=retry_seconds(retry_after) or 0
    code = (error_code or "")[:64]
    if job.attempts >= MAX_ATTEMPTS + EXHAUSTED_DAILY_TRIES:
        session.execute(update(AiRetryJob).where(AiRetryJob.id == job_id).values(status=ABANDONED, last_error_code=code, update_json=None, done_at=t))
        return ABANDONED
    if job.attempts >= MAX_ATTEMPTS:
        session.execute(update(AiRetryJob).where(AiRetryJob.id == job_id).values(status=EXHAUSTED, last_error_code=code, next_attempt_at=t + timedelta(seconds=max(EXHAUSTED_RETRY_SECONDS,delay))))
        return EXHAUSTED
    session.execute(update(AiRetryJob).where(AiRetryJob.id == job_id).values(
        status=QUEUED, last_error_code=code, next_attempt_at=t + timedelta(seconds=max(backoff_seconds(job.attempts),delay))))
    return QUEUED


def list_exhausted(session) -> List[AiRetryJob]:
    """Rows that ran out of fast retries (still retried daily): for an operator to look at."""
    return list(session.execute(select(AiRetryJob).where(AiRetryJob.status == EXHAUSTED).order_by(AiRetryJob.created_at)).scalars())
