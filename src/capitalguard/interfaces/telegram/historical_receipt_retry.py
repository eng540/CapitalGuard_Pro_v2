"""Deferred AI re-read for an EXISTING receipt whose first AI reading failed because the provider was busy or down.

Dark by default: nothing runs unless HISTORICAL_AI_RECEIPT_RETRY_ENABLED=1. It never stages a new receipt, never
replays, never creates a trade. It only fills the missing reading on the same receipt (at most 3 tries at +2, +10, +30
min), then sends ONE plain follow-up message with the values read (no buttons) or ONE honest final note. There is no
daily or hourly cap on AI calls (owner decision 2026-11-30). The only limits are the per-receipt try count, a small batch
per sweep, and a 5 minute pause after a retry hit a provider failure (protects the free provider's real quota). It uses
the same ai-service routes as everything else: it adds no route, key or paid provider."""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import String, cast, select

from capitalguard.infrastructure.db.uow import session_scope

log = logging.getLogger(__name__)

ENABLED_ENV = "HISTORICAL_AI_RECEIPT_RETRY_ENABLED"
DELAYS_SECONDS = (120, 600, 1800, 3600, 7200, 14400)   # quota windows reset hourly/daily: keep retrying for about 7h (cap MAX_AGE), then one explicit final notice
MIN_AGE_SECONDS = 120
MAX_AGE_SECONDS = 86400
PER_SWEEP = 2
PAUSE_AFTER_FAILURE_SECONDS = 300
# Deferred-read caps (oversight 2026-12-05): a provider outage (429 and similar) must not exhaust a deferred batch
# at content-failure speed. Provider failures retry up to 72h with growing spacing; content failures (empty or
# malformed answers) exhaust after 2 tries. Values are reported by /ops_counters.
AWAITING_PROVIDER_MAX_AGE_SECONDS = 259200  # 72h
AWAITING_STEADY_SPACING_SECONDS = 14400     # 4h once the initial delays are used up
AWAITING_CONTENT_MAX_ATTEMPTS = 2
AWAITING_MAX_ATTEMPTS = 30                  # hard stop, far beyond the 72h spacing schedule
AWAITING_AI_READ = "AWAITING_AI_READ"
RATE_LIMITED_CLASS = "AI_PROVIDER_RATE_LIMITED"
RATE_LIMITED_MAX_PAUSE_SECONDS = 86400  # a provider retry hint is honored at most 24h out
AI_READ_EXHAUSTED = "AI_READ_EXHAUSTED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
_PAUSE = {"until": 0.0}
TEXT_PROVIDER_CLASSES = frozenset({"AiProviderError", "AI_DEADLINE", "BAD_REPLY", "AI_PROVIDER_RATE_LIMITED", "AI_PROVIDER_UNAVAILABLE", "AI_AI_UNREACHABLE", "AI_LLM_UNEXPECTED"})
# The TEXT marker (kind=TEXT) deliberately borrows these two provider codes: same meaning, one retry path.
IMAGE_PROVIDER_CODES = frozenset({"provider_unavailable", "provider_rate_limited"})

FOLLOWUP_OK_AR = "✅ تمت قراءة الرسالة بعد أن كانت خدمة الذكاء الاصطناعي غير متاحة.\n{values}\nهذه قراءة آلية غير معتمدة بعد. لم تُنشأ أي صفقة؛ للاعتماد استخدم مسار المراجعة المعتاد."
FOLLOWUP_REVIEW_AR = "ℹ️ قُرئت الرسالة بعد توقف خدمة الذكاء الاصطناعي، لكن القراءة غير مكتملة أو مستنتجة وتحتاج مراجعة. لم تُنشأ أي صفقة."
FOLLOWUP_FAIL_AR = "⚠️ ما زالت خدمة القراءة غير متاحة بعد عدة محاولات تلقائية. الرسالة محفوظة، ويمكنك إعادة إرسالها لاحقًا."


def retry_enabled() -> bool:
    return (os.getenv(ENABLED_ENV) or "").strip() == "1"


def failure_kind(meta) -> str | None:
    """TEXT when the stored AI record is a provider failure or no verdict was ever stored; IMAGE when staging marked an image read failure."""
    if not isinstance(meta, dict):
        return None
    rec = meta.get("ai_routing")
    if isinstance(rec, dict) and rec.get("failure_class") in TEXT_PROVIDER_CLASSES:
        return "TEXT"
    rf = meta.get("ai_read_failure")
    if isinstance(rf, dict) and rf.get("kind") == "TEXT":
        # Text receipt whose AI reading was never stored because the provider was busy: same retry path.
        return "TEXT" if (rf.get("class") in IMAGE_PROVIDER_CODES and "ai_routing" not in meta) else None
    if isinstance(rf, dict) and rf.get("class") in IMAGE_PROVIDER_CODES:
        return "IMAGE"
    if "ai_routing" not in meta and "ai_read_failure" not in meta:
        # No verdict was ever stored (the reading never landed, like receipt 98): the same bounded re-read, on a
        # longer first delay so a receipt whose first pass is still working is never doubled.
        return "TEXT"
    return None


NO_RECORD_MIN_AGE_SECONDS = 900


def is_due_awaiting(meta, created_at, now=None) -> bool:
    """Due rule for a deferred (AWAITING_AI_READ) receipt: provider failures retry up to 72h with growing spacing;
    content failures stop at AWAITING_CONTENT_MAX_ATTEMPTS (the exhaust pass moves them to AI_READ_EXHAUSTED)."""
    from capitalguard.application.services.historical_ai_routing_record import CONTENT_FAILURE_CLASSES

    now = now or datetime.now(timezone.utc)
    if created_at is None:
        return False
    state = (meta or {}).get("ai_retry") or {}
    n = int(state.get("n") or 0)
    if n >= AWAITING_MAX_ATTEMPTS:
        return False
    if state.get("last_class") in CONTENT_FAILURE_CLASSES and n >= AWAITING_CONTENT_MAX_ATTEMPTS:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age = (now - created_at).total_seconds()
    rate_limited = state.get("last_class") == RATE_LIMITED_CLASS
    # Rate limiting is its own class: the receipt WAITS for the provider's window and is not bounded by the
    # 72h provider-outage cap (a daily quota resets daily), and it never touches the content cap above.
    if age < MIN_AGE_SECONDS or (age > AWAITING_PROVIDER_MAX_AGE_SECONDS and not rate_limited):
        return False
    if rate_limited:
        until_raw = state.get("rate_limited_until")
        until_dt = None
        try:
            until_dt = datetime.fromisoformat(str(until_raw)) if until_raw else None
        except (TypeError, ValueError):
            until_dt = None  # unreadable pause stamp: fall back to the normal spacing below
        if until_dt is not None:
            return now >= until_dt
    last = state.get("last_at")
    since = (now - datetime.fromisoformat(last)).total_seconds() if last else age
    schedule = DELAYS_SECONDS[n] if n < len(DELAYS_SECONDS) else AWAITING_STEADY_SPACING_SECONDS
    return since >= schedule


def is_due(meta, created_at, now=None) -> bool:
    now = now or datetime.now(timezone.utc)
    kind = failure_kind(meta)
    if kind is None or created_at is None:
        return False
    state = (meta or {}).get("ai_retry") or {}
    if state.get("notified"):
        return False
    n = int(state.get("n") or 0)
    if n >= len(DELAYS_SECONDS):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age = (now - created_at).total_seconds()
    if age < MIN_AGE_SECONDS or age > MAX_AGE_SECONDS:
        return False
    if "ai_routing" not in (meta or {}) and "ai_read_failure" not in (meta or {}) and age < NO_RECORD_MIN_AGE_SECONDS:
        return False  # no verdict stored yet: the first re-read waits until any in-flight first pass has surely ended
    last = state.get("last_at")
    since = (now - datetime.fromisoformat(last)).total_seconds() if last else age
    return since >= DELAYS_SECONDS[n]


def _paused() -> bool:
    return time.monotonic() < _PAUSE["until"]


def _mark_notified(receipt_id: int, kind: str) -> bool:
    """Set-then-send, once: True only for the call that newly records the notice (and only while still STAGED).
    No success notice after a final one, none after the user moved on."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    with session_scope() as s:
        r = s.execute(select(R).where(R.id == receipt_id).with_for_update()).scalar_one_or_none()
        if r is None or r.validation_status != "STAGED" or r.evidence_id is not None:
            return False
        meta = dict(r.metadata_json or {})
        state = dict(meta.get("ai_retry") or {})
        if state.get("notified"):
            return False
        state["notified"] = kind
        meta["ai_retry"] = state
        r.metadata_json = meta
        return True


def _abandon_old() -> int:
    """Receipts past MAX_AGE with a provider failure and no notice: record the LEFT mark (no message to a stale chat)."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    now = datetime.now(timezone.utc)
    n = 0
    with session_scope() as s:
        rows = s.execute(
            select(R).where(R.validation_status == "STAGED", R.evidence_id.is_(None), R.created_at < now - timedelta(seconds=MAX_AGE_SECONDS),
                            R.created_at > now - timedelta(seconds=MAX_AGE_SECONDS * 3)).with_for_update(skip_locked=True).limit(50)
        ).scalars().all()
        for r in rows:
            meta = dict(r.metadata_json or {})
            state = dict(meta.get("ai_retry") or {})
            if meta.get("intake_mode") == "DIRECT_AUTO" and failure_kind(meta) and not state.get("notified"):
                state["notified"] = "LEFT"
                meta["ai_retry"] = state
                r.metadata_json = meta
                n += 1
    return n


def _claim(receipt_id: int):
    """Lock the receipt, re-check it is still due, count the try, commit. Returns a plain dict or None.
    Single writer: the status guard inside the same transaction is what keeps two workers from one receipt."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    with session_scope() as s:
        r = s.execute(select(R).where(R.id == receipt_id).with_for_update(skip_locked=True)).scalar_one_or_none()
        if r is None or r.validation_status not in ("STAGED", AWAITING_AI_READ) or r.evidence_id is not None:
            return None
        meta = dict(r.metadata_json or {})
        due = is_due_awaiting(meta, r.created_at) if r.validation_status == AWAITING_AI_READ else is_due(meta, r.created_at)
        if not due:
            return None
        state = dict(meta.get("ai_retry") or {})
        n = int(state.get("n") or 0) + 1
        state["n"] = n
        state["last_at"] = datetime.now(timezone.utc).isoformat()
        meta["ai_retry"] = state
        r.metadata_json = meta
        kind = failure_kind(meta)
        if kind is None and r.validation_status == AWAITING_AI_READ and (r.raw_text or "").strip():
            # A deferred receipt whose stored record is a CONTENT failure (empty/malformed answer) has no failure_kind,
            # yet the deferred path is always a bounded text re-read.
            kind = "TEXT"
        return {
            "id": r.id, "n": n, "kind": kind, "raw_text": r.raw_text, "user_id": r.forwarding_user_id,
            "chat_id": r.receiver_chat_id, "message_id": r.receiver_message_id, "vstatus": r.validation_status,
            "file_id": ((meta.get("media") or {}).get("file_id")),
        }


def _mark_last_class(receipt_id: int, failure_class, retry_after_seconds=None) -> None:
    """Record the class of the just-failed deferred try (drives the provider-vs-content caps). A rate-limited
    try with a provider wait hint also stores the pause-until timestamp. Never raises."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    try:
        with session_scope() as s:
            r = s.get(R, receipt_id)
            if r is None:
                return
            meta = dict(r.metadata_json or {})
            state = dict(meta.get("ai_retry") or {})
            if failure_class:  # keep the previous class when this try produced no record at all
                state["last_class"] = str(failure_class)[:64]
                if state["last_class"] == RATE_LIMITED_CLASS and retry_after_seconds:
                    try:
                        until = datetime.now(timezone.utc) + timedelta(
                            seconds=min(float(retry_after_seconds), RATE_LIMITED_MAX_PAUSE_SECONDS))
                        state["rate_limited_until"] = until.isoformat()
                    except (TypeError, ValueError):
                        log.warning("Receipt AI retry: unreadable retry hint ignored")
                elif state["last_class"] != RATE_LIMITED_CLASS:
                    state.pop("rate_limited_until", None)
            meta["ai_retry"] = state
            r.metadata_json = meta
    except Exception as exc:
        log.warning("Receipt AI retry class mark failed: error_type=%s", type(exc).__name__)


def _values_line(meta) -> str:
    proj = (meta or {}).get("semantic_projection") or {}
    c = proj.get("canonical") or {}
    parts = [f"{k}: {c.get(k)}" for k in ("asset", "direction", "entry", "stop_loss") if c.get(k) is not None]
    t = c.get("targets") or []
    if t:
        parts.append("targets: " + ", ".join(str(x.get("price") if isinstance(x, dict) else x) for x in t[:6]))
    return " | ".join(parts) or "—"


IMAGE_FINAL_CODES = frozenset({"telegram_file_unavailable"})
CORE_FIELDS = ("asset", "direction", "entry", "stop_loss")


def reading_is_trustworthy(meta) -> bool:
    """True only when the core values are all present AND the reading carries no inferred or unresolved part.
    Anything else is shown as 'needs review' with no values (owner rule: inferred values go to review)."""
    meta = meta or {}
    c = ((meta.get("semantic_projection") or {}).get("canonical")) or {}
    if not all(c.get(k) is not None for k in CORE_FIELDS) or not (c.get("targets") or []):
        return False
    rec = meta.get("ai_routing")
    if isinstance(rec, dict) and (rec.get("resolution") != "RESOLVED" or rec.get("unresolved_reasons")):
        return False
    proj = meta.get("semantic_projection") or {}
    return str(proj.get("status") or "").upper() in ("SUCCESS", "")


def _finish_text(job, record) -> bool:
    """Replace the failed record only when it was a provider failure; rebuild the projection. True = a reading landed."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _rematerialize_after_read

    if record is None or record.get("failure_class") in TEXT_PROVIDER_CLASSES:
        return False
    if job.get("vstatus") == AWAITING_AI_READ:
        # A deferred read only lands when it is a usable read for this exact text. An empty/malformed answer is NOT
        # a landing: the content cap owns it (2 tries, then AI_READ_EXHAUSTED), never straight to REVIEW_REQUIRED.
        from capitalguard.application.services.historical_ai_routing_record import has_usable_read

        if not has_usable_read({"ai_routing": record}, job["raw_text"]):
            return False
    with session_scope() as s:
        r = s.execute(select(R).where(R.id == job["id"]).with_for_update()).scalar_one_or_none()
        # The condition is checked inside the write: a receipt the user decided on, that changed state since the claim,
        # or whose retry path is not a text re-read is never replaced. A deferred receipt is always a text re-read.
        if r is None or r.evidence_id is not None or r.validation_status != job.get("vstatus"):
            return False
        if job.get("vstatus") != AWAITING_AI_READ and failure_kind(dict(r.metadata_json or {})) != "TEXT":
            return False
        meta = dict(r.metadata_json or {})
        meta["ai_routing"] = record
        r.metadata_json = meta
    _rematerialize_after_read(job["id"])
    return True


def _settle_awaiting(receipt_id: int) -> str:
    """T4/T5: after a deferred read landed, auto-ingest ONLY under the recorded approval coverage, an unchanged
    batch manifest and a usable read for the same text. Anything else — including old receipts whose approval
    carries no coverage snapshot — goes to the explicit REVIEW_REQUIRED state, never auto-ingested."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R, HistoricalImportBatch
    from capitalguard.application.services.historical_ai_routing_record import has_usable_read

    with session_scope() as s:
        r = s.execute(select(R).where(R.id == receipt_id).with_for_update()).scalar_one_or_none()
        if r is None or r.validation_status != AWAITING_AI_READ:
            return "SKIPPED"
        batch = s.get(HistoricalImportBatch, r.batch_id) if r.batch_id else None
        review = ((batch.metadata_json or {}).get("owner_review") or {}) if batch else {}
        reasons = []
        if batch is None or batch.status not in ("VALIDATED", "EVIDENCE_INGESTED"):
            reasons.append("BATCH_STATE")
        if review.get("approved") is not True:
            reasons.append("NOT_APPROVED")
        ids = review.get("receipt_ids")
        if not isinstance(ids, list) or r.id not in ids:
            reasons.append("RECEIPT_NOT_COVERED")
        manifest_at_approval = review.get("manifest_hash")
        if not manifest_at_approval or batch is None or manifest_at_approval != batch.manifest_hash:
            reasons.append("BATCH_CHANGED")
        if not has_usable_read(r.metadata_json, r.raw_text):
            reasons.append("NO_USABLE_READ")
        if reasons:
            meta = dict(r.metadata_json or {})
            meta["ai_deferred_review"] = {"reasons": reasons, "at": datetime.now(timezone.utc).isoformat()}
            r.metadata_json = meta
            r.validation_status = REVIEW_REQUIRED
            return "REVIEW_REQUIRED"
        from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionService

        try:
            # The real state: the batch already flipped to EVIDENCE_INGESTED when the other receipts ingested.
            HistoricalEvidenceIngestionService().ingest_reviewed_receipt(
                s, batch=batch, receipt=r, reviewer_user_id=int(review.get("reviewer_user_id") or 0),
                allow_ingested_batch=True)
        except Exception as exc:
            # An ingest failure is NOT a read failure: the receipt goes to explicit review with a clear reason and
            # never burns the deferred-read budget.
            meta = dict(r.metadata_json or {})
            meta["ai_deferred_review"] = {"reasons": ["INGEST_FAILED"], "error_type": type(exc).__name__,
                                          "at": datetime.now(timezone.utc).isoformat()}
            r.metadata_json = meta
            r.validation_status = REVIEW_REQUIRED
            return "REVIEW_REQUIRED"
        meta = dict(r.metadata_json or {})
        meta["auto_ingested_after_defer"] = True
        r.metadata_json = meta
        return "INGESTED"


def _exhaust_awaiting(now=None) -> tuple:
    """T6: deferred receipts past their cap move to the explicit AI_READ_EXHAUSTED state (never deleted, counted).
    Returns (ids newly exhausted, ids still awaiting the admin notice). The notice is marked sent only AFTER the
    send succeeds (_mark_exhaust_notice), so a failed send is retried on the next sweep and never silently lost."""
    from capitalguard.application.services.historical_ai_routing_record import CONTENT_FAILURE_CLASSES
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    now = now or datetime.now(timezone.utc)
    done = []
    with session_scope() as s:
        rows = s.execute(
            select(R).where(R.validation_status == AWAITING_AI_READ).with_for_update(skip_locked=True).limit(100)
        ).scalars().all()
        for r in rows:
            meta = dict(r.metadata_json or {})
            state = meta.get("ai_retry") or {}
            n = int(state.get("n") or 0)
            created = r.created_at
            if created is not None and created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age = (now - created).total_seconds() if created else 0
            content_capped = state.get("last_class") in CONTENT_FAILURE_CLASSES and n >= AWAITING_CONTENT_MAX_ATTEMPTS
            rate_limited = state.get("last_class") == RATE_LIMITED_CLASS
            # A rate-limited wait is not a provider outage: the 72h age cap never exhausts it (daily quotas
            # reset daily); only the hard attempt cap does.
            age_capped = age > AWAITING_PROVIDER_MAX_AGE_SECONDS and not rate_limited
            if not age_capped and n < AWAITING_MAX_ATTEMPTS and not content_capped:
                continue
            meta["ai_read_exhausted"] = {"at": now.isoformat(), "attempts": n, "last_class": state.get("last_class"),
                                         "notified": False}
            r.metadata_json = meta
            r.validation_status = AI_READ_EXHAUSTED
            done.append(r.id)
        pending = [
            rid for (rid,) in s.execute(
                select(R.id).where(
                    R.validation_status == AI_READ_EXHAUSTED,
                    cast(R.metadata_json, String).like('%"notified": false%'),
                )
            ).all()
        ]
    return done, pending


def _mark_exhaust_notice(ids) -> None:
    """Mark the admin notice as actually sent for these exhausted receipts. Never raises."""
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    try:
        with session_scope() as s:
            rows = s.execute(select(R).where(R.id.in_(list(ids)), R.validation_status == AI_READ_EXHAUSTED)).scalars().all()
            for r in rows:
                meta = dict(r.metadata_json or {})
                exhausted = dict(meta.get("ai_read_exhausted") or {})
                exhausted["notified"] = True
                meta["ai_read_exhausted"] = exhausted
                r.metadata_json = meta
    except Exception as exc:
        log.warning("Receipt exhaust notice mark failed: error_type=%s", type(exc).__name__)


async def attempt(receipt_id: int, bot) -> str:
    """One claimed retry. Returns a short status word for logs and tests. Never raises."""
    import asyncio

    job = None
    record = None
    try:
        job = await asyncio.to_thread(_claim, receipt_id)
        if job is None:
            return "SKIPPED"
        landed = False
        terminal = False
        if job["kind"] == "IMAGE" and job["file_id"]:
            from capitalguard.application.services.image_parsing_service import ImageParsingService
            from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R
            from capitalguard.interfaces.telegram.historical_forwarding_handler import _materialize_historical_content

            result = await ImageParsingService().parse_image_from_file_id(job["user_id"], str(job["file_id"]), caption=job.get("raw_text"))
            if isinstance(result, dict) and result.get("status") == "error" and result.get("error_code") in IMAGE_FINAL_CODES:
                terminal = True  # the file is gone: final, no endless retry (any other error is temporary and counts as a try)
            elif not (isinstance(result, dict) and result.get("status") == "error"):
                def _apply():
                    # Own thread and own loop: the DB work never blocks the bot's event loop (no network inside: the
                    # reading is passed in).
                    async def go():
                        with session_scope() as s:
                            r = s.get(R, job["id"])
                            if r is None or r.validation_status != "STAGED" or r.evidence_id is not None:
                                return False
                            meta = dict(r.metadata_json or {})
                            meta.pop("ai_read_failure", None)
                            r.metadata_json = meta
                            await _materialize_historical_content(s, SimpleNamespace(id=job["user_id"]), r, result)
                            return True
                    return asyncio.run(go())

                landed = await asyncio.to_thread(_apply)
        elif job["kind"] == "TEXT" and job["raw_text"]:
            from capitalguard.application.services.historical_ai_routing import make_http_ai_call
            from capitalguard.application.services.historical_ai_shadow import run_shadow
            from capitalguard.application.services.historical_parser_service import HistoricalParserService
            from capitalguard.application.services.parsing_service import ParsingService
            from capitalguard.infrastructure.db.repository import ParsingRepository

            ai_url = os.getenv("AI_SERVICE_URL")
            if ai_url:
                from capitalguard.application.services.historical_ai_routing import NO_LOCAL as local  # rules reader stopped (owner 50594998)
                record = await run_shadow(local, job["raw_text"], make_http_ai_call(ai_url, job["user_id"], ai_only=True))
                landed = await asyncio.to_thread(_finish_text, job, record)
        if landed:
            if job.get("vstatus") == AWAITING_AI_READ:
                # T4/T5: no user message; the settlement is visible in /ops_counters and the batch view.
                return await asyncio.to_thread(_settle_awaiting, job["id"])
            from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

            def _meta():
                with session_scope() as s:
                    r = s.get(R, job["id"])
                    return dict(r.metadata_json or {}) if r is not None else {}

            meta = await asyncio.to_thread(_meta)
            trusted = reading_is_trustworthy(meta)
            if await asyncio.to_thread(_mark_notified, job["id"], "OK" if trusted else "REVIEW"):
                text = FOLLOWUP_OK_AR.format(values=_values_line(meta)) if trusted else FOLLOWUP_REVIEW_AR
                await bot.send_message(chat_id=job["chat_id"], text=text, reply_to_message_id=job["message_id"], allow_sending_without_reply=True)
            return "LANDED" if trusted else "LANDED_REVIEW"
        if job.get("vstatus") == AWAITING_AI_READ:
            rec_class = record.get("failure_class") if isinstance(record, dict) else None
            rec_hint = record.get("retry_after_seconds") if isinstance(record, dict) else None
            await asyncio.to_thread(_mark_last_class, job["id"], rec_class, rec_hint)
            if rec_class == RATE_LIMITED_CLASS and rec_hint:
                try:
                    _PAUSE["until"] = time.monotonic() + min(float(rec_hint), RATE_LIMITED_MAX_PAUSE_SECONDS)
                except (TypeError, ValueError):
                    _PAUSE["until"] = time.monotonic() + PAUSE_AFTER_FAILURE_SECONDS
            return "RETRY_LATER"  # the exhaust pass owns the AI_READ_EXHAUSTED transition
        if terminal or job["n"] >= len(DELAYS_SECONDS):
            if await asyncio.to_thread(_mark_notified, job["id"], "FAIL"):
                await bot.send_message(chat_id=job["chat_id"], text=FOLLOWUP_FAIL_AR, reply_to_message_id=job["message_id"], allow_sending_without_reply=True)
            return "GAVE_UP"
        _PAUSE["until"] = time.monotonic() + PAUSE_AFTER_FAILURE_SECONDS
        return "RETRY_LATER"
    except Exception as exc:
        log.warning("Receipt AI retry failed: error_type=%s", type(exc).__name__)
        if job is not None and job.get("n", 0) >= len(DELAYS_SECONDS):
            # Last try died on an exception: the user still gets the one honest final note.
            try:
                if await asyncio.to_thread(_mark_notified, job["id"], "FAIL"):
                    await bot.send_message(chat_id=job["chat_id"], text=FOLLOWUP_FAIL_AR, reply_to_message_id=job["message_id"], allow_sending_without_reply=True)
            except Exception as exc2:
                log.warning("Receipt AI retry final note failed: error_type=%s", type(exc2).__name__)
        return "ERROR"


def _candidate_ids() -> list:
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt as R

    now = datetime.now(timezone.utc)
    with session_scope() as s:
        rows = s.execute(
            select(R.id, R.metadata_json, R.created_at, R.raw_text, R.validation_status).where(
                R.validation_status.in_(("STAGED", AWAITING_AI_READ)), R.evidence_id.is_(None),
                R.created_at < now - timedelta(seconds=MIN_AGE_SECONDS), R.created_at > now - timedelta(seconds=AWAITING_PROVIDER_MAX_AGE_SECONDS),
            ).order_by(R.id).limit(200)
        ).all()
    def eligible(i, meta, created, raw_text, vstatus):
        if not isinstance(meta, dict):
            return False
        if vstatus == "STAGED":
            # The DIRECT_AUTO path is unchanged (T8).
            if meta.get("intake_mode") != "DIRECT_AUTO":
                return False
            if "ai_routing" not in meta and "ai_read_failure" not in meta and not (raw_text or "").strip():
                return False  # a no-record media-only receipt has nothing for the text re-read
            return is_due(meta, created, now)
        # AWAITING_AI_READ: any intake mode; a media-only receipt has nothing for the text re-read
        if not (raw_text or "").strip():
            return False
        return is_due_awaiting(meta, created, now)
    return [i for i, meta, created, raw_text, vstatus in rows if eligible(i, meta, created, raw_text, vstatus)]


async def sweep_callback(context) -> None:
    import asyncio

    if not retry_enabled():
        return
    try:
        await asyncio.to_thread(_abandon_old)
        _, pending_notice = await asyncio.to_thread(_exhaust_awaiting)
        if pending_notice:
            # One honest note, the count of ids only, never content. Marked sent only after a successful send:
            # a failed send keeps the notice pending so the next sweep retries it.
            from capitalguard.config import settings as _settings
            admin_id = getattr(_settings, "TELEGRAM_ADMIN_CHAT_ID", None)
            if admin_id:
                try:
                    await context.bot.send_message(chat_id=int(admin_id), text=f"⚠️ {len(pending_notice)} إيصالًا مؤجلًا استنفد محاولات القراءة (AI_READ_EXHAUSTED).")
                except Exception as exc:
                    log.warning("Receipt exhaust notice send failed: error_type=%s", type(exc).__name__)
                else:
                    await asyncio.to_thread(_mark_exhaust_notice, pending_notice)
        if _paused():
            return
        ids = await asyncio.to_thread(_candidate_ids)
        for rid in ids[:PER_SWEEP]:
            if _paused():
                break
            await attempt(rid, context.bot)
    except Exception as exc:
        log.warning("Receipt AI retry sweep failed: error_type=%s", type(exc).__name__)


def register_receipt_retry_sweeper(application) -> None:
    from capitalguard.interfaces.telegram.historical_ai_retry import MISFIRE_KWARGS

    jq = getattr(application, "job_queue", None)
    if jq is None:
        return
    jq.run_repeating(sweep_callback, interval=60, first=45, name="receipt-ai-retry-sweeper", job_kwargs={**MISFIRE_KWARGS, "max_instances": 1})
