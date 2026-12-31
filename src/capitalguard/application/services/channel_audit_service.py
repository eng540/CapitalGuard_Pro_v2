"""Actor-scoped audit orchestration over historical intake, AI reading and G6."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import logging
import math
import os
import re
import threading
import uuid

from sqlalchemy import String, literal_column, or_, select, text, update
from sqlalchemy.orm.attributes import flag_modified

from capitalguard.infrastructure.db.models import (
    ChannelAuditRetryJob, HistoricalForwardReceipt, HistoricalImportBatch, HistoricalMessageRevision,
    HistoricalRecommendationDraft, HistoricalReplayRun, HistoricalSignalMaterialization, User,
)
from capitalguard.infrastructure.db.uow import independent_write_session

from .channel_audit_public_reader import PublicChannelSnapshot, read_public_channel
from .channel_audit_scope import (
    AUDIT_COOLDOWN_MINUTES, AUDIT_DAY_WINDOW_HOURS, MAX_ACTIVE_AUDITS_GLOBAL,
    MAX_ACTIVE_AUDITS_PER_ACTOR, MAX_AUDITS_PER_ACTOR_PER_DAY, MAX_READER_SENDS_PER_POST,
    AuditItemState, MIN_FULL_REPLAYS, MIN_REPLAY_COVERAGE_PERCENT,
    PUBLIC_PREVIEW_POLICY, PUBLIC_PREVIEW_SOURCE, RELATIVE_SIMULATION_WINDOW_MINUTES,
    SIMULATION_WINDOW_HOURS,
    SCOPE_LIMITS_CONFIRMED, SCOPE_LIMITS_LEGACY_LINK_ONLY, SCOPE_LIMITS_SOURCES,
    PublicChannelSource, channel_audit_globally_paused, execution_scope_limits, legacy_scope_limits,
    recorded_scope_limits, resolve_confirmed_scope_limits, summarize_audit_sample,
)
from .closed_result import classify_closed_result
from .historical_ai_routing import AI_PARSED, NON_SIGNAL, NO_LOCAL, PROVIDER_FAILURE, make_http_ai_call
from .historical_ai_shadow import AUDIT_ATTEMPTS as _AUDIT_ATTEMPTS, AUDIT_DEADLINE as _AUDIT_DEADLINE, gate_ai_decision, live_record, make_ai_first_call, read_verified_historical_text, reader_lane
from .historical_channel_classification import ANALYSIS_WITHOUT_NUMBERS, REVIEW_REQUIRED, UPDATE, classify_message
from .historical_target_observations import prove_stopped_relative_basis
from .historical_target_study_contract import target_terms, validate_target_study_candidate
from .historical_evidence_ingestion_service import HistoricalEvidenceIngestionService
from .historical_forwarding_service import HistoricalForwardingService
from .historical_market_replay_service import HistoricalMarketReplayService
from .historical_signal_materialization_service import HistoricalSignalMaterializationService
from .historical_signal_service import HistoricalSignalService
from .historical_single_truth import make_reader_call, route_text_single_truth, single_truth_live
from .historical_web_intake_service import HistoricalWebIntakeService
from .resource_priority import Lane, governor as _resource_governor

_LOG = logging.getLogger(__name__)
_WINDOW = timedelta(hours=SIMULATION_WINDOW_HOURS)
_RELATIVE_WINDOW = timedelta(minutes=RELATIVE_SIMULATION_WINDOW_MINUTES)
_COOLDOWN = timedelta(minutes=AUDIT_COOLDOWN_MINUTES)
_JOB_TIME_BUDGET = timedelta(minutes=20)
# Bounded reader parallelism for one audit job (see historical_ai_shadow
# AUDIT_CONCURRENCY): 161 eligible posts at a slow ~10s each need ~9
# minutes at 3 lanes, inside the declared budget; higher needs measured
# provider quotas because each request fans out inside ai-service.
_AUDIT_READER_WORKERS = 3
# Provider quota pause is shared by every audit job in this process: a
# second audit must not read through the first audit's Retry-After.
_AUDIT_PAUSE_UNTIL = None
_AUDIT_PROBE_NEEDED = False
_AUDIT_PROBE_GENERATION = 0
_AUDIT_PROBE_LOCK = None
_AUDIT_PROBE_LOOP = None
_AUDIT_PROBE_HOLDER: contextvars.ContextVar = contextvars.ContextVar("audit_probe_holder", default=False)


class _AuditBudgetExceeded(Exception):
    pass


class _AuditAttemptsExhausted(Exception):
    pass


class _AuditQuotaPause(Exception):
    """Quota wait is job scheduling, never reader-attempt time."""


class _AuditOwnerPause(Exception):
    """Owner paused channel audit; no attempt is burned."""


class _AuditClaimLost(Exception):
    """A newer worker owns this resume; the old one must not send/write."""


class _AuditSourceStartDeferred(Exception):
    """Degradation flipped before the source-reading worker started."""


class _AuditProcessingBudget:
    """The declared job budget buys processing, not lane queueing.

    Every lane wait of this job (live degradation or another job
    holding the reader cap) stands outside the budget, whether or
    not another reader or a settlement of this job is active in
    parallel: waiting neither settles a row as AUDIT_TIME_BUDGET nor
    consumes a resume round.  Overlapping waits are counted once
    (their union), never summed.  Provider Retry-After waiting and
    settlement/replay still consume the budget, exactly as before.
    """

    def __init__(self, total, *, now_fn=None):
        self._now = now_fn or _now
        self._lock = threading.Lock()
        self._base_deadline = self._now() + total
        self._paused_total = timedelta(0)
        self._pause_since = None
        self._waiters = 0
        self._active = 0

    def _close_pause_locked(self, now):
        if self._pause_since is not None:
            self._paused_total += max(timedelta(0), now - self._pause_since)
            self._pause_since = None

    def deadline(self):
        with self._lock:
            now = self._now()
            paused = self._paused_total
            if self._pause_since is not None:
                paused += max(timedelta(0), now - self._pause_since)
            return self._base_deadline + paused

    def expired(self):
        return self._now() >= self.deadline()

    def wait_begin(self):
        with self._lock:
            self._waiters += 1
            if self._pause_since is None:
                self._pause_since = self._now()

    def wait_end(self):
        with self._lock:
            self._waiters = max(0, self._waiters - 1)
            if self._waiters == 0:
                self._close_pause_locked(self._now())

    def active_begin(self):
        # Parallel activity never cancels a lane wait's exclusion:
        # the union of waits moves the deadline regardless.
        with self._lock:
            self._active += 1

    def active_end(self):
        with self._lock:
            self._active = max(0, self._active - 1)


# Set by execute_public_audit: () -> bool owner-paused (DB-read, cached),
# and (receipt_id, sends) -> persist the attempt before the send leaves.
_AUDIT_OWNER_PAUSED: contextvars.ContextVar = contextvars.ContextVar(
    "audit_owner_paused", default=None)
_AUDIT_ATTEMPT_PERSIST: contextvars.ContextVar = contextvars.ContextVar(
    "audit_attempt_persist", default=None)


async def _guard_attempt():
    """Checked before every Core reader request, Core retries included.

    This counts requests Core sends to the reader service only. One such
    request may fan out into several provider attempts inside ai-service
    (route walk / retries), which Core does not observe, so this counter
    must never be published as provider calls.
    """
    if _resource_governor.live_degraded:
        # Blueprint 3.5: audit is deferrable and pauses while the live
        # path is degraded; it resumes from its durable state after.
        raise _AuditQuotaPause
    deadline = _AUDIT_DEADLINE.get()
    if deadline is not None and _now() >= deadline:
        raise _AuditBudgetExceeded
    if _AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL:
        # Do not sleep inside the reader's shorter attempt deadline: hand
        # the row back to the job, whose pause loop owns the wait and
        # resumes it explicitly after the quota boundary.
        raise _AuditQuotaPause
    if _AUDIT_PROBE_NEEDED and _AUDIT_PROBE_HOLDER.get() != _AUDIT_PROBE_GENERATION:
        raise _AuditQuotaPause
    paused_check = _AUDIT_OWNER_PAUSED.get()
    if paused_check is not None and await asyncio.to_thread(paused_check):
        raise _AuditOwnerPause
    attempts = _AUDIT_ATTEMPTS.get()
    if attempts is not None:
        cap = min(MAX_READER_SENDS_PER_POST, attempts.get("send_cap") or MAX_READER_SENDS_PER_POST)
        if attempts.get("sends", 0) >= cap:
            raise _AuditAttemptsExhausted
        attempts["sends"] = attempts.get("sends", 0) + 1
        persist = _AUDIT_ATTEMPT_PERSIST.get()
        if persist is not None and attempts.get("receipt_id") is not None:
            # The attempt and its unknown measurement survive a crash
            # after the send but before settlement: the cap can never be
            # re-spent and the spend never vanishes from the account.
            # Off the event loop: waiting on the claim fence (a settlement
            # may hold it through a market fetch) must never stall
            # readiness/status or other reader lanes.
            try:
                await asyncio.to_thread(persist, attempts["receipt_id"], attempts["sends"])
            except (_AuditOwnerPause, _AuditClaimLost):
                attempts["sends"] -= 1
                attempts["core_requests"] = attempts["sends"]
                raise
        # Separate name for the same measured unit: Core requests. Actual
        # provider calls are only ever taken from a measurement returned
        # with the reading (see _measured_provider_calls); absent that
        # measurement they stay unknown, never equal to this counter.
        attempts["core_requests"] = attempts["sends"]


class _SettlementQueue:
    """Single serialized writer for audit settlement (plan 3.4 v2).

    Reader workers hand a finished reading to this queue and move on to the
    next post: waiting on a price fetch / replay inside settlement never
    holds a reader lane. One writer task applies settlements in order, so
    counts are neither lost nor doubled under concurrency. The queue is
    bounded (backpressure only when the writer falls far behind). After
    close() drains, a late submission is recorded as late and never applied
    to the sealed receipt.
    """

    def __init__(self, handler, *, maxsize=6):
        self._handler = handler
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._closed = False
        self.late: list = []
        self.errors: list = []
        self._task = None

    def start(self):
        self._task = asyncio.create_task(self._run())
        return self

    async def _run(self):
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                await self._handler(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad settlement never kills the writer
                self.errors.append(type(exc).__name__)
                _LOG.warning("Channel audit settlement failed: exception=%s", type(exc).__name__)
            finally:
                self._queue.task_done()

    async def submit(self, item) -> bool:
        if self._closed:
            self.late.append(item)
            return False
        await self._queue.put(item)
        return True

    async def close(self):
        """Drain every queued settlement, then seal: nothing writes after."""
        self._closed = True
        if self._task is not None:
            await self._queue.put(None)
            await self._task

    def cancel(self):
        if self._task is not None:
            self._task.cancel()


_ACTIVE = frozenset({"QUEUED", "READING", "PROCESSING"})
_TERMINAL = ("FINISHED", "SOURCE_INCOMPLETE", "INTERRUPTED")
_PUBLIC_HISTORY_PAGE_SIZE = 20


class ChannelAuditBusy(ValueError):
    """Declared rate/cost refusal: ``reason`` names the limit that was hit
    and ``retry_after_seconds`` the wait when one is proven, so no audit is
    ever refused silently or with a generic busy."""

    def __init__(self, reason="CHANNEL_AUDIT_BUSY", retry_after_seconds=None):
        if reason not in ("CHANNEL_AUDIT_ACTIVE_LIMIT", "CHANNEL_AUDIT_CAPACITY_LIMIT",
                          "CHANNEL_AUDIT_COOLDOWN", "CHANNEL_AUDIT_DAILY_LIMIT"):
            reason = "CHANNEL_AUDIT_BUSY"
        super().__init__(reason)
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds


class ChannelAuditNotFound(ValueError):
    pass


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _now():
    return datetime.now(timezone.utc)


def _iso(value):
    return _utc(value).isoformat() if value is not None else None


def _observed_price_source(run):
    return {"name": run.provider or run.data_source, "status": run.data_as_of_status,
            "as_of": _iso(run.fetched_at)} if run is not None else None


def _report_item(message_id, state, reason, *, run=None, classification=None, risk=None, entry_zone=None,
                 published_at=None, source_uri=None, linked_message_id=None, claim_vs_replay=None,
                 asset=None, side=None, claimed_target_index=None, replay_target_hits=None,
                 target_count=None, claim_target_hit_at=None, replay_activated_at=None):
    row = {"message_id": str(message_id), "state": state.value, "reason": reason, "price_source": _observed_price_source(run)}
    for key, value in (("classification", classification), ("risk", risk), ("entry_zone", entry_zone),
                       ("published_at", published_at), ("source_uri", source_uri),
                       ("linked_message_id", linked_message_id), ("claim_vs_replay", claim_vs_replay),
                       ("asset", asset), ("side", side),
                       ("claimed_target_index", claimed_target_index),
                       ("replay_target_hits", replay_target_hits), ("target_count", target_count),
                       ("claim_target_hit_at", claim_target_hit_at),
                       ("replay_activated_at", replay_activated_at)):
        if value is not None:
            row[key] = value
    if run is not None:
        row["market_coverage"] = {"status": run.coverage_status, "ratio": run.coverage_ratio,
                                  "start": _iso(run.actual_start), "end": _iso(run.actual_end)}
    return row


def _from_replay(message_id, run):
    if run is None:
        return _report_item(message_id, AuditItemState.NON_AUDITABLE, "NO_REPLAY_RECORDED")
    # Status and lifecycle are from Core, not a recomputed performance engine.
    lifecycle = (run.result_json or {}).get("lifecycle_status")
    accepted = {"CLOSED_STOP", "CLOSED_TARGETS", "FINAL_CLOSE", "NOT_ACTIVATED"}
    if (run.status == "COMPLETED" and run.coverage_status == "FULL" and run.ambiguity_status == "NONE"
            and lifecycle in accepted and (run.provider or run.data_source) and run.fetched_at):
        return _report_item(message_id, AuditItemState.FULL_REPLAY, lifecycle, run=run)
    return _report_item(message_id, AuditItemState.NON_AUDITABLE, "REPLAY_NOT_FULLY_RESOLVED", run=run)


# Stage 7 collective-audit states. COMPLETED: scope read to the end.
# PARTIAL: provider failure left posts unread with a bounded scheduled
# retry still available under the cost cap. STALLED: unread posts remain
# and no retry is available (cap/budget exhausted) — the split denominator
# declares what was read and what could not be read, with reasons. No rate
# is ever computed on successes alone, and no channel verdict below the
# declared completion floor. Manual correction is individual only; it
# never enters this collective denominator.
_PROVIDER_UNREAD_REASONS = frozenset({
    "EXTRACTION_UNAVAILABLE", "EXTRACTION_RATE_LIMITED", "AUDIT_TIME_BUDGET",
    "CORE_REPLAY_UNAVAILABLE", "NO_REPLAY_RECORDED",
})
# Only truly-unread rows may spend another paid reader send on resume.
# A replay-only failure (CORE_REPLAY_UNAVAILABLE / NO_REPLAY_RECORDED)
# already has its reading; re-reading it would pay twice for one post.
_RETRYABLE_UNREAD_REASONS = frozenset({
    "EXTRACTION_UNAVAILABLE", "EXTRACTION_RATE_LIMITED",
})


def _retryable_unread(item):
    if item.get("state") != "NON_AUDITABLE":
        return False
    if item.get("reason") in _RETRYABLE_UNREAD_REASONS:
        return True
    # Budget expiry before any send is unread; after a send the reading
    # may exist, so it is never re-paid.
    return (item.get("reason") == "AUDIT_TIME_BUDGET"
            and not (item.get("ai_read_sends") or 0))


# Display-only failure-stage classifier (reviewer spec 2026-12-23): derived
# at GET from the saved state/reason/audit_detail and the send/response
# stamp. It never re-reads the post, never feeds audit_state, the retry
# list, the denominator or the publication gate, and an unproven stage is
# declared OTHER_OR_UNKNOWN instead of a default provider blame. The legacy
# split_denominator stays untouched for compatibility; nothing here is
# labelled "unreadable" -- a replay or budget row is not an unread post.
_FAILURE_STAGES = ("READER", "SOURCE_OR_TERMS", "REPLAY", "BUDGET", "OTHER_OR_UNKNOWN")
_BUDGET_EVIDENCE = ("NO_SEND_PROVEN", "SAVED_RESPONSE", "SENT_NO_SAVED_RESPONSE",
                    "EVIDENCE_INSUFFICIENT")
_READER_FAILURE_DETAILS = frozenset({
    "READER_NOT_AVAILABLE", "READ_SKIPPED_UNAVAILABLE", "READER_TIMED_OUT",
    "READER_OUTPUT_UNUSABLE", "READER_NOT_COMPLETED", "READER_ATTEMPTS_EXHAUSTED",
    "RESUME_SEND_LIMIT",
})
_SOURCE_OR_TERMS_REASONS = frozenset({
    "EDIT_MARKER_VISIBLE", "TEXT_OR_TIMESTAMP_UNAVAILABLE",
    "PERCENT_TARGET_AMBIGUOUS", "STANDALONE_LEVELS_NOT_PROVEN",
    # Saved partial-reading terms: the reading happened, a required term
    # was not proven -- evidence/terms, never a provider outage.
    "DIRECTION_MISSING", "DIRECTION_CONFLICTING", "ASSET_MISSING",
    "TARGET_PRICE_MISSING", "MESSAGE_KIND_PLAN_CONFLICT",
})
_REPLAY_REASONS = frozenset({
    # Eligibility/terms blockers before any proven G6 run, and failures of
    # the replay path itself; the stage names the replay side, it does not
    # claim a simulation executed.
    "HISTORICAL_WINDOW_NOT_FINISHED", "NO_STATED_STOP_UNDEFINED_RISK",
    "ENTRY_ZONE_EDGE_POLICY_NOT_PROVEN", "PERCENT_TARGET_NOT_PROVEN",
    "REPLAY_GATE_BLOCKED", "CORE_REPLAY_UNAVAILABLE", "NO_REPLAY_RECORDED",
    "REPLAY_NOT_FULLY_RESOLVED",
})
# The one reason each saved audit_detail is written with (the settlement
# paths in this module and the Web detailed-reason contract agree).
# A detail beside any other reason -- or a detail this contract does not
# know -- contradicts the row's own reason, so no stage is proven for it:
# e.g. CORE_REPLAY_UNAVAILABLE + OWNER_PAUSED must not read as a replay
# failure, and EXTRACTION_RATE_LIMITED + READER_TIMED_OUT must not merge a
# rate limit with a timeout. Both original codes stay on the row and the
# reason stays in the histogram; only the stage claim is withheld.
_DETAIL_REASON = {
    "PUBLIC_TEXT_MISSING": "TEXT_OR_TIMESTAMP_UNAVAILABLE",
    "PUBLISH_TIME_MISSING": "TEXT_OR_TIMESTAMP_UNAVAILABLE",
    "PUBLIC_TEXT_AND_TIME_MISSING": "TEXT_OR_TIMESTAMP_UNAVAILABLE",
    "SOURCE_RECORD_UNUSABLE": "TEXT_OR_TIMESTAMP_UNAVAILABLE",
    "READER_NOT_AVAILABLE": "EXTRACTION_UNAVAILABLE",
    "READ_SKIPPED_UNAVAILABLE": "EXTRACTION_UNAVAILABLE",
    "READER_REQUEST_LIMIT": "EXTRACTION_RATE_LIMITED",
    "READ_SKIPPED_REQUEST_LIMIT": "EXTRACTION_RATE_LIMITED",
    "READER_OUTPUT_UNUSABLE": "EXTRACTION_UNAVAILABLE",
    "READER_TIMED_OUT": "EXTRACTION_UNAVAILABLE",
    "READER_NOT_COMPLETED": "EXTRACTION_UNAVAILABLE",
    "READER_ATTEMPTS_EXHAUSTED": "EXTRACTION_UNAVAILABLE",
    "READER_NO_STANDALONE_PLAN": "STANDALONE_LEVELS_NOT_PROVEN",
    "READER_TERMS_NOT_VERIFIED": "STANDALONE_LEVELS_NOT_PROVEN",
    "RESUME_SEND_LIMIT": "EXTRACTION_UNAVAILABLE",
    "OWNER_PAUSED": "EXTRACTION_UNAVAILABLE",
}


def _budget_evidence(item):
    """Where the time budget expired, only as far as the stamp proves.

    A recorded zero proves no send (not why); a positive send count alone
    proves sending, never a completed reply; a saved reading proves a
    reply (even partial), never a replay. Absent or contradictory stamps
    (legacy receipts, zero sends beside a saved reading) stay unproven.
    """
    sends = item.get("ai_read_sends")
    if not isinstance(sends, int) or isinstance(sends, bool) or sends < 0:
        return "EVIDENCE_INSUFFICIENT"
    saved_reading = isinstance(item.get("reading"), dict) and bool(item["reading"])
    if sends == 0:
        return "EVIDENCE_INSUFFICIENT" if saved_reading else "NO_SEND_PROVEN"
    return "SAVED_RESPONSE" if saved_reading else "SENT_NO_SAVED_RESPONSE"


def _failure_stage(item):
    """(stage, budget_evidence|None) for a NON_AUDITABLE row, else None."""
    if item.get("state") != "NON_AUDITABLE":
        return None
    reason = item.get("reason")
    detail = item.get("audit_detail")
    if detail not in (None, "") and not (
            isinstance(detail, str) and _DETAIL_REASON.get(detail) == reason):
        # Conflicting (or unknown) reason/detail pair: compatibility is a
        # condition of any stage claim, budget evidence included.
        return "OTHER_OR_UNKNOWN", None
    if reason == "AUDIT_TIME_BUDGET":
        return "BUDGET", _budget_evidence(item)
    if reason == "EXTRACTION_RATE_LIMITED":
        # Throttling is its own named reason, distinct from an outage.
        return "READER", None
    if reason == "EXTRACTION_UNAVAILABLE":
        # The generic code alone proves no stage: the percent-target path
        # returns it with no audit_detail, and OWNER_PAUSED is not a
        # provider failure. Only a saved reader detail earns READER.
        if item.get("audit_detail") in _READER_FAILURE_DETAILS:
            return "READER", None
        return "OTHER_OR_UNKNOWN", None
    if reason in _SOURCE_OR_TERMS_REASONS:
        return "SOURCE_OR_TERMS", None
    partial = item.get("partial_reasons")
    if isinstance(partial, list) and isinstance(reason, str) \
            and reason.lower() in {str(p).lower() for p in partial}:
        return "SOURCE_OR_TERMS", None
    if reason in _REPLAY_REASONS:
        return "REPLAY", None
    # AUDIT_INTERRUPTED and anything unrecognized: separate, unproven.
    return "OTHER_OR_UNKNOWN", None


def _failure_breakdown(items):
    """Stage counts + reason histogram over NON_AUDITABLE rows only.

    PENDING is not a failure and EXCLUDED is outside the denominator, so
    neither enters; partial_reasons are evidence on their row, never extra
    rows. Stage counts sum to non_auditable by construction.
    """
    stages = {stage: {"count": 0, "reasons": {}} for stage in _FAILURE_STAGES}
    stages["BUDGET"]["budget_evidence"] = {key: 0 for key in _BUDGET_EVIDENCE}
    total = 0
    for item in items:
        classified = _failure_stage(item)
        if classified is None:
            continue
        stage, evidence = classified
        total += 1
        bucket = stages[stage]
        bucket["count"] += 1
        reason = item.get("reason")
        bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1
        if evidence is not None:
            bucket["budget_evidence"][evidence] += 1
    return {"total": total, "stages": stages}


def _with_failure_stage(item):
    """GET-time copy of a saved row carrying its display stage tag."""
    classified = _failure_stage(item)
    if classified is None:
        return item
    stage, evidence = classified
    tagged = {**item, "failure_stage": stage}
    if evidence is not None:
        tagged["budget_evidence"] = evidence
    return tagged


def audit_state(items, *, phase=None, scope_complete=False, retry_available=False):
    pending = sum(1 for i in items if i.get("state") == "PENDING")
    unread = [i for i in items if i.get("state") == "NON_AUDITABLE"
              and i.get("reason") in _PROVIDER_UNREAD_REASONS]
    if phase in ("INTERRUPTED", "SOURCE_INCOMPLETE"):
        return "STALLED"
    if pending or (phase in _ACTIVE):
        return "PARTIAL" if retry_available or phase in _ACTIVE else "STALLED"
    if scope_complete and not unread:
        return "COMPLETED"
    if unread:
        return "PARTIAL" if retry_available else "STALLED"
    return "COMPLETED" if scope_complete else "STALLED"


def _reader_version_composition(items):
    from .reader_version import denominator_composition
    # Composition describes the audit denominator only. Proven excluded
    # posts are outside that denominator and are disclosed separately via
    # the summary's excluded count/reasons; unread denominator posts remain
    # in the composition as unknown.
    return denominator_composition(
        {"reader_version": item.get("reader_version")} if item.get("reader_version")
        else ({"mode": item.get("reader_mode")} if item.get("reader_mode") else None)
        for item in items
        if getattr(item.get("state"), "value", item.get("state")) != AuditItemState.EXCLUDED.value)

def _summarize(items, *, scope_complete, phase=None, retry_available=False):
    sample = summarize_audit_sample((AuditItemState(item["state"]) for item in items), scope_complete=scope_complete)
    sends = [item["ai_read_sends"] for item in items
             if isinstance(item.get("ai_read_sends"), int) and not isinstance(item.get("ai_read_sends"), bool)]
    # Counts are reported per layer with their unit named: posts are never
    # summed with reader requests, and route attempts inside a request are
    # not measured by Core (unknown stays null, never a fabricated zero).
    count_layers = {
        "posts": {"unit": "post", "observed": sample.observed, "denominator": sample.denominator,
                  "excluded": sample.excluded, "non_auditable": sample.non_auditable,
                  "fully_replayed": sample.fully_replayed, "pending": sample.pending},
        "reader_requests": ({"unit": "reader_send", "sends": sum(sends),
                             "posts_sent": sum(1 for v in sends if v > 0)}
                            if len(sends) == len(items) and items else None),
        "route_attempts": None,
    }
    # Split denominator: what was read vs what could not be read, reasons
    # named. Excluded (proven out-of-scope) stays outside both sides.
    read_items = [i for i in items if i["state"] in ("FULL_REPLAY", "NON_AUDITABLE")
                  and i.get("reason") not in _PROVIDER_UNREAD_REASONS]
    unread_items = [i for i in items if i["state"] == "PENDING"
                    or (i["state"] == "NON_AUDITABLE" and i.get("reason") in _PROVIDER_UNREAD_REASONS)]
    split_denominator = {
        "denominator": sample.denominator,
        "read": len(read_items),
        "unreadable": len(unread_items),
        "unreadable_reasons": dict(Counter(i["reason"] for i in unread_items)),
        "excluded": sample.excluded,
        "fully_replayed": sample.fully_replayed,
        # Coverage is over the whole denominator, never successes alone.
        "coverage": {"numerator": sample.fully_replayed, "denominator": sample.denominator},
    }
    state = audit_state(items, phase=phase, scope_complete=scope_complete,
                        retry_available=retry_available)
    # Totals are descriptions of this audited sample only, never reputation or rankings.
    return {
        "audit_state": state,
        "split_denominator": split_denominator,
        "channel_verdict_allowed": bool(sample.sufficient_for_sample_result),
        "channel_verdict_floor": {"min_completed": MIN_FULL_REPLAYS,
                                  "min_coverage_percent": MIN_REPLAY_COVERAGE_PERCENT},
        "manual_correction_in_collective": False,
        # Stage 9: denominator composition by historical reader version;
        # disclosure only, no result or denominator changes by tagging.
        "reader_version_composition": _reader_version_composition(items),
        "count_layers": count_layers,
        "observed": sample.observed, "denominator": sample.denominator,
        "coverage_denominator": sample.denominator, "calculated": sample.fully_replayed,
        "excluded": sample.excluded,
        "non_auditable": sample.non_auditable, "fully_replayed": sample.fully_replayed, "pending": sample.pending,
        "coverage": {"numerator": sample.fully_replayed, "denominator": sample.denominator},
        "exclusion_reasons": dict(Counter(item["reason"] for item in items if item["state"] == "EXCLUDED")),
        "non_auditable_reasons": dict(Counter(item["reason"] for item in items if item["state"] == "NON_AUDITABLE")),
        # Same rows, separated by proven failure stage for display; the
        # flat count above and every gate input stay exactly as they were.
        "failure_breakdown": _failure_breakdown(items),
        "sample_outcomes": (dict(Counter(item["reason"] for item in items if item["state"] == "FULL_REPLAY"))
                            if sample.sufficient_for_sample_result else None),
    }


def _meta(batch):
    return dict((batch.metadata_json or {}).get("channel_audit") or {})


def _set_meta(batch, **values):
    batch.metadata_json = {**(batch.metadata_json or {}), "channel_audit": {**_meta(batch), **values}}


def _audit_batch(session, batch_id):
    return session.scalar(select(HistoricalImportBatch).where(
        HistoricalImportBatch.id == batch_id, HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
    ))


def _audit_age_seconds(created_at, now):
    return max(0, int((_utc(now) - _utc(created_at)).total_seconds()))


def _unreleased_audits(*columns):
    phase = HistoricalImportBatch.metadata_json["channel_audit"]["phase"].as_string()
    return select(*columns).where(
        HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
        or_(phase.is_(None), phase.not_in(_TERMINAL)),
    ), phase


def list_unreleased_public_audits(session):
    """Operator inventory; use the same nonterminal scope as admission, without locks or writes."""
    query, phase = _unreleased_audits(HistoricalImportBatch.id, HistoricalImportBatch.created_at)
    now = _now()
    return [{"batch_id": batch_id, "phase": stored_phase,
             "category": "MISSING" if stored_phase is None else "ACTIVE" if stored_phase in _ACTIVE else "UNKNOWN",
             "created_at": _iso(created_at), "age_seconds": _audit_age_seconds(created_at, now)}
            for batch_id, created_at, stored_phase in session.execute(
                query.add_columns(phase).order_by(HistoricalImportBatch.created_at, HistoricalImportBatch.id))]


def _lock_public_audit_capacity(session):
    if not session.scalar(text("SELECT pg_try_advisory_xact_lock(1769402119)")):
        # Advisory-lock holder is a short admission transaction.
        raise ChannelAuditBusy("CHANNEL_AUDIT_BUSY", retry_after_seconds=5)


class ChannelAuditReconciliationRefused(ValueError):
    pass


def inspect_public_audit_reconciliation(session, *, batch_id: int, lock: bool = False):
    """Return an exact PostgreSQL row version, never a worker liveness verdict."""
    if session.get_bind().dialect.name != "postgresql":
        raise ChannelAuditReconciliationRefused("POSTGRESQL_REQUIRED")
    query = select(HistoricalImportBatch, literal_column("historical_import_batches.xmin").cast(String)).where(
        HistoricalImportBatch.id == batch_id, HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
    ).execution_options(populate_existing=True)
    if lock:
        query = query.with_for_update(nowait=True)
    row = session.execute(query).one_or_none()
    if row is None:
        raise ChannelAuditReconciliationRefused("PUBLIC_PREVIEW_RESERVATION_NOT_FOUND")
    batch, version = row
    metadata = batch.metadata_json if batch.metadata_json is not None else {}
    if not isinstance(metadata, dict) or (metadata.get("channel_audit") is not None
                                          and not isinstance(metadata["channel_audit"], dict)):
        raise ChannelAuditReconciliationRefused("UNSUPPORTED_RESERVATION_METADATA")
    phase = _meta(batch).get("phase")
    token = hashlib.sha256(f"{batch.batch_ref}:{version}".encode()).hexdigest()
    return batch, {"batch_id": batch.id, "phase": phase, "created_at": _iso(batch.created_at),
                   "retains_slot": phase not in _TERMINAL, "apply_token": token}


def reconcile_stopped_public_audit(session, *, batch_id: int, token: str,
                                   workers_verified_stopped: bool, stop_evidence: str):
    """Operator attests verified runtime quiescence; a token or elapsed time alone cannot authorize release.

    The stop must be the owner's persisted global pause, read from the
    database in this session: a trader-only restriction still lets the
    analyst/owner start audits, and neither worker memory nor the
    legacy CHANNEL_AUDIT_ENABLED flag is a stop.
    """
    if not channel_audit_globally_paused(session):
        raise ChannelAuditReconciliationRefused("AUDIT_MUST_BE_GLOBALLY_PAUSED_BY_OWNER")
    if not workers_verified_stopped or not stop_evidence:
        raise ChannelAuditReconciliationRefused("VERIFIED_RUNTIME_STOP_EVIDENCE_REQUIRED")
    if session.get_bind().dialect.name != "postgresql":
        raise ChannelAuditReconciliationRefused("POSTGRESQL_REQUIRED")
    _lock_public_audit_capacity(session)
    batch, plan = inspect_public_audit_reconciliation(session, batch_id=batch_id, lock=True)
    if not plan["retains_slot"]:
        raise ChannelAuditReconciliationRefused("RESERVATION_ALREADY_TERMINAL")
    if plan["apply_token"] != token:
        raise ChannelAuditReconciliationRefused("RESERVATION_CHANGED_REVIEW_AGAIN")
    # Reconciliation only releases the reservation slot; it never writes a
    # result onto a pending receipt. Item settlement belongs to the worker.
    _set_meta(batch, phase="INTERRUPTED", failure="OPERATOR_VERIFIED_WORKER_STOP", operator_reconciliation={
        "at": _iso(_now()), "stop_evidence": stop_evidence, "previous_phase": plan["phase"],
    })
    session.flush()
    return {"batch_id": batch_id, "previous_phase": plan["phase"], "phase": "INTERRUPTED", "retains_slot": False}


def reserve_public_audit(session, *, actor_id: int, source: PublicChannelSource, agreed_limits=None):
    # Consent travels with the request: explicit limits are the window the
    # user was shown and confirmed. A link-only request (an older Web build
    # during a mixed-version rollout) confirmed only the legacy declared
    # window, so it is reserved under that ceiling, never today's wider one.
    if agreed_limits is None:
        limits, limits_source = legacy_scope_limits(), SCOPE_LIMITS_LEGACY_LINK_ONLY
    else:
        limits, limits_source = resolve_confirmed_scope_limits(agreed_limits), SCOPE_LIMITS_CONFIRMED
    now = _now()
    if session.get_bind().dialect.name == "postgresql":
        _lock_public_audit_capacity(session)
    session.scalar(select(User.id).where(User.id == actor_id).with_for_update())
    # The durable phase, not the age of a reservation, owns a slot. A worker
    # may still be inside a market read or a thread after the processing budget.
    # Release only after a terminal phase is persisted; absent proof, fail closed.
    query, _ = _unreleased_audits(HistoricalImportBatch.requested_by_user_id,
                                  HistoricalImportBatch.created_at)
    active_rows = list(session.execute(
        query.add_columns(HistoricalImportBatch.id)
        .order_by(HistoricalImportBatch.created_at).limit(MAX_ACTIVE_AUDITS_GLOBAL)))
    active_actors = [row[0] for row in active_rows]
    # A claimed PARTIAL resume is a running audit too: it holds the same
    # 3.3 slots (one per account, two global) while its lease is live.
    active_batch_ids = {row[2] for row in active_rows} if active_rows and len(active_rows[0]) > 2 else set()
    for job_batch, job_actor, lease_until in session.execute(select(
            ChannelAuditRetryJob.batch_id, ChannelAuditRetryJob.actor_id,
            ChannelAuditRetryJob.lease_until).where(
            ChannelAuditRetryJob.status == "CLAIMED")):
        # A live resume counts once, whether seen via its PROCESSING
        # batch, its CLAIMED job, or both.
        if job_batch not in active_batch_ids and lease_until is not None and _utc(lease_until) > now:
            active_actors.append(job_actor)
    def _slot_wait(rows):
        # Proven wait: the declared job budget from the oldest holding
        # reservation; bounded so the header is always present and sane.
        if not rows:
            return 60
        remaining = int((_utc(rows[0][1]) + _JOB_TIME_BUDGET - now).total_seconds()) + 1
        return max(60, min(int(_JOB_TIME_BUDGET.total_seconds()), remaining))
    if active_actors.count(actor_id) >= MAX_ACTIVE_AUDITS_PER_ACTOR:
        raise ChannelAuditBusy("CHANNEL_AUDIT_ACTIVE_LIMIT",
                               retry_after_seconds=_slot_wait([r for r in active_rows if r[0] == actor_id]))
    if len(active_actors) >= MAX_ACTIVE_AUDITS_GLOBAL:
        raise ChannelAuditBusy("CHANNEL_AUDIT_CAPACITY_LIMIT",
                               retry_after_seconds=_slot_wait(active_rows))
    # Declared daily cost ceiling per account (plan 3.3): without it the
    # cooldown alone allowed a fresh 200-post AI read every 10 minutes all
    # day. Counted on reservations actually created, oldest first, so the
    # refusal can name when the oldest one leaves the window.
    day_starts = list(session.scalars(select(HistoricalImportBatch.created_at).where(
        HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
        HistoricalImportBatch.requested_by_user_id == actor_id,
        HistoricalImportBatch.created_at > now - timedelta(hours=AUDIT_DAY_WINDOW_HOURS),
    ).order_by(HistoricalImportBatch.created_at)))
    if len(day_starts) >= MAX_AUDITS_PER_ACTOR_PER_DAY:
        retry = int((_utc(day_starts[0]) + timedelta(hours=AUDIT_DAY_WINDOW_HOURS) - now).total_seconds()) + 1
        raise ChannelAuditBusy("CHANNEL_AUDIT_DAILY_LIMIT", retry_after_seconds=max(1, retry))
    recent = session.scalar(select(HistoricalImportBatch.created_at).where(
        HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
        HistoricalImportBatch.requested_by_user_id == actor_id, HistoricalImportBatch.created_at > now - _COOLDOWN,
    ).order_by(HistoricalImportBatch.created_at.desc()).limit(1))
    if recent is not None:
        retry = int((_utc(recent) + _COOLDOWN - now).total_seconds()) + 1
        raise ChannelAuditBusy("CHANNEL_AUDIT_COOLDOWN", retry_after_seconds=max(1, retry))
    return HistoricalSignalService().create_import_batch(
        session, source_kind=PUBLIC_PREVIEW_SOURCE, manifest=[], requested_by_user_id=actor_id,
        metadata={"channel_audit": {
            "phase": "QUEUED", "link": source.canonical_url, "observed_at": None, "pages": 0,
            "observed": 0, "scope_start": None, "scope_end": None, "limit_reached": False, "scope_complete": False,
            # The receipt owns the agreed limits and where they came from;
            # reopening it after a later window change must not rewrite them.
            **limits, "scope_limits_source": limits_source,
        }},
    )


def _receipt_rows(session, batch_id):
    return list(session.scalars(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
                  .order_by(HistoricalForwardReceipt.id)))


def _owned_public_audits(actor_id):
    return select(HistoricalImportBatch).where(HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
                                               HistoricalImportBatch.requested_by_user_id == actor_id)


def _saved_public_item(message_id, saved_item):
    return saved_item or _report_item(message_id, AuditItemState.PENDING, "WAITING")


def _retry_job_for(session, batch_id):
    return session.scalar(select(ChannelAuditRetryJob).where(
        ChannelAuditRetryJob.batch_id == batch_id))


def _job_scheduled(job):
    """A PARTIAL audit is scheduled only while its durable work record is."""
    return job is not None and job.status in ("SCHEDULED", "CLAIMED")


def _public_sample_report(items, meta, retry_available=False):
    return _summarize(items, scope_complete=meta.get("phase") == "FINISHED" and bool(meta.get("scope_complete")),
                      phase=meta.get("phase"),
                      retry_available=bool(retry_available))


def list_owned_public_audits(session, *, actor_id: int, before_id: int | None = None):
    # The cursor is only an upper bound, never an authorization or a foreign row lookup.
    query = _owned_public_audits(actor_id)
    if before_id is not None:
        query = query.where(HistoricalImportBatch.id < before_id)
    batches = list(session.scalars(query.order_by(HistoricalImportBatch.id.desc()).limit(_PUBLIC_HISTORY_PAGE_SIZE + 1)))
    page = batches[:_PUBLIC_HISTORY_PAGE_SIZE]
    items_by_batch = defaultdict(list)
    if page:
        receipt = HistoricalForwardReceipt
        projection = select(receipt.batch_id, receipt.source_message_id, receipt.metadata_json["channel_audit_item"]).where(
            receipt.batch_id.in_(batch.id for batch in page))
        for batch_id, message_id, saved_item in session.execute(projection):
            items_by_batch[batch_id].append(_saved_public_item(message_id, saved_item))
    summaries = []
    for batch in page:
        meta = _meta(batch)
        phase = meta.get("phase")
        items = items_by_batch[batch.id]
        report = (_public_sample_report(items, meta, retry_available=_job_scheduled(
            _retry_job_for(session, batch.id)))
            if items and phase not in {"QUEUED", "READING"} else None)
        summaries.append({"id": batch.id, "link": meta.get("link"), "phase": phase,
                          "observed_at": meta.get("observed_at"),
                          "coverage_denominator": report["coverage_denominator"] if report else None,
                          "coverage": report["coverage"] if report else None,
                          # Stage summary from the same saved projection;
                          # no item rows or texts ride the history page,
                          # and no report means null, never a zero split.
                          "failure_breakdown": report["failure_breakdown"] if report else None})
    return {"audits": summaries, "limit": _PUBLIC_HISTORY_PAGE_SIZE,
            "next_before_id": page[-1].id if len(batches) > len(page) else None}


def _measured_provider_calls(attempt_budget, record=None):
    """Actual provider calls for one post, from measurement only.

    Returns 0 when Core sent no request (proven: nothing reached the
    reader). Otherwise returns the count measured and returned with the
    reading (``record["provider_calls"]``) when it covers every Core
    request for the post — a single request, or a measurement explicitly
    covering all sends via ``provider_calls_measured_sends``. In every
    other case returns None (unknown): one Core request that internally
    tried several provider routes must never be published as one call,
    and a partial measurement must never understate the total.
    """
    sends = (attempt_budget or {}).get("sends", 0)
    if not sends:
        return 0
    if not isinstance(record, dict):
        return None
    measured = record.get("provider_calls")
    if not isinstance(measured, int) or isinstance(measured, bool) or measured < 0:
        return None
    covered = record.get("provider_calls_measured_sends")
    if sends == 1 or covered == sends:
        return measured
    return None


def _record_send_usage(budget, usage):
    """Attribute one Core send's measured provider usage to this post.

    Called exactly once per send the attempt guard allowed, with the
    measurement ai-service returned for that send (or None when the send
    produced no measurement: timeout/transport/legacy reply). A send with
    no measurement makes the post's provider totals unknown, never zero
    and never the sum of the measured sends alone."""
    if not isinstance(budget, dict):
        return
    budget["usage_sends"] = budget.get("usage_sends", 0) + 1
    if not isinstance(usage, dict) or not isinstance(usage.get("provider_calls"), int) \
            or isinstance(usage.get("provider_calls"), bool) or usage["provider_calls"] < 0:
        budget["usage_unmeasured_sends"] = budget.get("usage_unmeasured_sends", 0) + 1
        return
    budget["provider_calls_sum"] = budget.get("provider_calls_sum", 0) + usage["provider_calls"]
    def _tok(key):
        value = usage.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    if usage.get("usage_complete") and all(_tok(k) is not None for k in
                                           ("prompt_tokens", "completion_tokens", "total_tokens")):
        budget["usage_complete_sends"] = budget.get("usage_complete_sends", 0) + 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            budget[key + "_sum"] = budget.get(key + "_sum", 0) + usage[key]
    elif usage.get("unavailable_reason"):
        budget.setdefault("usage_unavailable_reason", str(usage["unavailable_reason"])[:64])
    cost = usage.get("cost")
    if usage.get("cost_complete") and isinstance(cost, (int, float)) \
            and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0 \
            and (cost == 0 or usage.get("currency")):
        budget["cost_complete_sends"] = budget.get("cost_complete_sends", 0) + 1
        budget["cost_sum"] = budget.get("cost_sum", 0.0) + float(cost)
        currency = usage.get("currency")
        if currency:
            if budget.get("cost_currency") and budget["cost_currency"] != currency:
                budget["cost_currency_mismatch"] = True
            budget["cost_currency"] = currency
    elif usage.get("unavailable_reason"):
        budget.setdefault("usage_unavailable_reason", str(usage["unavailable_reason"])[:64])


def _budget_provider_measurement(budget, record=None):
    """(provider_calls, provider_usage) for the sends this run just made.

    Publishes only when every new send carries a measurement; a record
    measurement covering all new sends is the fallback for reader paths
    that return it with the reading. Otherwise both stay unknown."""
    budget = budget or {}
    new_sends = budget.get("sends", 0) - budget.get("prior_sends", 0)
    if new_sends <= 0:
        return 0, None
    if budget.get("usage_sends", 0) == new_sends and not budget.get("usage_unmeasured_sends"):
        usage_complete = budget.get("usage_complete_sends", 0) == new_sends
        cost_complete = (budget.get("cost_complete_sends", 0) == new_sends
                         and not budget.get("cost_currency_mismatch"))
        reason = budget.get("usage_unavailable_reason")
        if budget.get("cost_currency_mismatch"):
            reason = "PROVIDER_COST_CURRENCY_MISMATCH"
        if not usage_complete and not reason:
            reason = "PROVIDER_USAGE_NOT_REPORTED"
        elif usage_complete and not cost_complete and not reason:
            reason = "PROVIDER_COST_NOT_REPORTED"
        usage = {
            "provider_calls": budget.get("provider_calls_sum", 0),
            "prompt_tokens": budget.get("prompt_tokens_sum") if usage_complete else None,
            "completion_tokens": budget.get("completion_tokens_sum") if usage_complete else None,
            "total_tokens": budget.get("total_tokens_sum") if usage_complete else None,
            "cost": budget.get("cost_sum") if cost_complete else None,
            "currency": budget.get("cost_currency") if cost_complete else None,
            "usage_complete": usage_complete,
            "cost_complete": cost_complete,
            "measured_sends": new_sends,
            "unavailable_reason": None if usage_complete and cost_complete else reason,
        }
        return usage["provider_calls"], usage
    calls = _measured_provider_calls({"sends": new_sends}, record)
    if calls is not None:
        usage = record.get("provider_usage") if isinstance(record, dict) else None
        return calls, usage if isinstance(usage, dict) else None
    return None, None


def _cumulative_measurement(budget, record=None):
    """(provider_calls, provider_usage) covering prior + new sends of a post.

    A resumed post accumulates: its earlier sends and their measurement are
    never replaced by the resume round, and any unmeasured part (prior or
    new) keeps the matching total null with a named reason."""
    budget = budget or {}
    prior_item = budget.get("prior_item") or {}
    prior_sends = budget.get("prior_sends", 0)
    new_calls, new_usage = _budget_provider_measurement(budget, record)
    if not prior_sends:
        return new_calls, new_usage
    new_sends = budget.get("sends", 0) - prior_sends
    prior_calls = prior_item.get("provider_calls")
    if not isinstance(prior_calls, int) or isinstance(prior_calls, bool):
        prior_calls = None
    prior_usage = prior_item.get("provider_usage") if isinstance(
        prior_item.get("provider_usage"), dict) else None
    if new_sends <= 0:
        return prior_calls, prior_usage
    total_sends = prior_sends + new_sends
    if prior_calls is None or new_calls is None:
        reason = ((prior_usage or {}).get("unavailable_reason")
                  or (new_usage or {}).get("unavailable_reason")
                  or "PROVIDER_USAGE_NOT_REPORTED")
        return None, {"provider_calls": None, "prompt_tokens": None,
                      "completion_tokens": None, "total_tokens": None,
                      "cost": None, "currency": None, "usage_complete": False,
                      "cost_complete": False, "measured_sends": total_sends,
                      "unavailable_reason": reason}
    def _part(usage, flag, key):
        return bool(usage and usage.get(flag)
                    and isinstance(usage.get(key), (int, float))
                    and not isinstance(usage.get(key), bool))
    usage_complete = (_part(prior_usage, "usage_complete", "total_tokens")
                      and _part(new_usage, "usage_complete", "total_tokens"))
    currencies = {(prior_usage or {}).get("currency"), (new_usage or {}).get("currency")} - {None}
    cost_complete = (_part(prior_usage, "cost_complete", "cost")
                     and _part(new_usage, "cost_complete", "cost")
                     and len(currencies) <= 1)
    reason = None
    if not usage_complete:
        reason = ((prior_usage or {}).get("unavailable_reason")
                  or (new_usage or {}).get("unavailable_reason")
                  or "PROVIDER_USAGE_NOT_REPORTED")
    elif not cost_complete:
        reason = ("PROVIDER_COST_CURRENCY_MISMATCH" if len(currencies) > 1
                  else (prior_usage or {}).get("unavailable_reason")
                  or (new_usage or {}).get("unavailable_reason")
                  or "PROVIDER_COST_NOT_REPORTED")
    usage = {
        "provider_calls": prior_calls + new_calls,
        "prompt_tokens": (prior_usage["prompt_tokens"] + new_usage["prompt_tokens"]
                          if usage_complete else None),
        "completion_tokens": (prior_usage["completion_tokens"] + new_usage["completion_tokens"]
                              if usage_complete else None),
        "total_tokens": (prior_usage["total_tokens"] + new_usage["total_tokens"]
                         if usage_complete else None),
        "cost": (float(prior_usage["cost"]) + float(new_usage["cost"])
                 if cost_complete else None),
        "currency": (next(iter(currencies)) if cost_complete and currencies else None),
        "usage_complete": usage_complete, "cost_complete": cost_complete,
        "measured_sends": total_sends, "unavailable_reason": reason,
    }
    return usage["provider_calls"], usage


def _ai_cost(items, meta):
    """Measured AI-reading cost of this audit, never an estimate.

    ``posts_sent_to_reader``/``reader_sends`` count the sends the attempt
    guard actually allowed, stamped per post at settlement. Receipts from
    before that stamp carry no measurement: unknown stays null, never a
    fabricated zero. The denominator is the same report denominator.
    """
    sends = [item["ai_read_sends"] for item in items
             if isinstance(item.get("ai_read_sends"), int) and not isinstance(item.get("ai_read_sends"), bool)]
    if len(sends) != len(items):
        # Partial stamp (legacy or interrupted receipt): a subset count
        # presented as the measured cost would understate it.
        return None
    report = _public_sample_report(items, meta)
    # Provider calls are summed only when every post's count is an actual
    # measurement (or proven zero from no Core request), stamped as such
    # at settlement. A legacy stamp without that source was the Core
    # request counter under a provider name, so it stays unknown here.
    calls = [item["provider_calls"] for item in items
             if isinstance(item.get("provider_calls"), int) and not isinstance(item.get("provider_calls"), bool)
             and item.get("provider_calls_source") in ("measured", "no_core_request")]
    # Tokens/cost publish only when every sent post carries a complete
    # measurement for that part; a subset sum would understate the total,
    # so the matching total stays null with the named reason. Legacy usage
    # dicts without completeness flags count only with values present.
    sent_items = [item for item in items if (item.get("ai_read_sends") or 0) > 0]
    def _part_complete(item, flag, value_key, types):
        usage = item.get("provider_usage")
        if not isinstance(usage, dict) or usage.get(flag) is False:
            return False
        # The measurement must cover every send the post actually spent;
        # a legacy dict without coverage only proves a single send.
        covered = usage.get("measured_sends")
        sends = item.get("ai_read_sends") or 0
        if covered != sends and not (covered is None and sends == 1):
            return False
        value = usage.get(value_key)
        if not isinstance(value, types) or isinstance(value, bool) or value < 0:
            return False
        if value_key == "cost" and (not math.isfinite(value)
                                    or (value > 0 and not usage.get("currency"))):
            return False
        return True
    tokens_complete = bool(sent_items) and all(
        _part_complete(i, "usage_complete", "total_tokens", int) for i in sent_items)
    cost_complete = bool(sent_items) and all(
        _part_complete(i, "cost_complete", "cost", (int, float)) for i in sent_items)
    currencies = {(i.get("provider_usage") or {}).get("currency") for i in sent_items} - {None}
    if len(currencies) > 1:
        cost_complete = False
    tokens = (sum(i["provider_usage"]["total_tokens"] for i in sent_items)
              if tokens_complete else None)
    cost = (sum(float(i["provider_usage"]["cost"]) for i in sent_items)
            if cost_complete else None)
    unavailable_reason = next(
        ((i.get("provider_usage") or {}).get("unavailable_reason")
         for i in sent_items
         if (i.get("provider_usage") or {}).get("unavailable_reason")), None)
    if len(currencies) > 1:
        unavailable_reason = "PROVIDER_COST_CURRENCY_MISMATCH"
    if sent_items and not tokens_complete and not unavailable_reason:
        unavailable_reason = "PROVIDER_USAGE_NOT_REPORTED"
    elif sent_items and tokens_complete and not cost_complete and not unavailable_reason:
        unavailable_reason = "PROVIDER_COST_NOT_REPORTED"
    # Proven zero: every post settled with zero sends is a complete
    # measurement of nothing, distinct from an absent measurement.
    proven_zero = bool(items) and len(sends) == len(items) and not sent_items
    if proven_zero:
        tokens, cost, unavailable_reason = 0, 0.0, None
    return {"posts_sent_to_reader": sum(1 for value in sends if value > 0),
            # Core requests to the reader service (reader_sends kept as the
            # established name for the same measured unit).
            "core_requests": sum(sends),
            "reader_sends": sum(sends), "measured_posts": len(sends),
            # Actual provider calls from measurement only; unknown stays
            # null, never the Core request count and never a fabricated zero.
            "provider_calls": sum(calls) if len(calls) == len(items) and items else None,
            "provider_tokens": tokens,
            "provider_cost": cost,
            "provider_cost_currency": (next(iter(currencies)) if cost_complete and currencies else None),
            "provider_usage_unavailable_reason": (
                None if proven_zero or (tokens_complete and cost_complete)
                else unavailable_reason),
            "denominator": report["denominator"], "observed": report["observed"],
            "max_reader_sends_per_post": MAX_READER_SENDS_PER_POST}


def public_audit_status(session, *, actor_id: int, audit_id: int | None = None):
    query = _owned_public_audits(actor_id)
    if audit_id is not None:
        query = query.where(HistoricalImportBatch.id == audit_id)
    batch = session.scalar(query.order_by(HistoricalImportBatch.id.desc()).limit(1))
    if batch is None:
        if audit_id is not None:
            raise ChannelAuditNotFound("CHANNEL_AUDIT_NOT_FOUND")
        return None
    meta = _meta(batch)
    phase = meta.get("phase")
    age_seconds = _audit_age_seconds(batch.created_at, _now())
    # Light projection: status polls during processing must not drag 200
    # full receipt entities (raw text + metadata) through the pool.
    receipt = HistoricalForwardReceipt
    items = [_saved_public_item(message_id, saved_item) for message_id, saved_item in session.execute(
        select(receipt.source_message_id, receipt.metadata_json["channel_audit_item"])
        .where(receipt.batch_id == batch.id).order_by(receipt.id))]
    retry_job = _retry_job_for(session, batch.id)
    retry_scheduled = _job_scheduled(retry_job)
    return {"id": batch.id, "link": meta.get("link"), "kind": PUBLIC_PREVIEW_SOURCE,
            "phase": phase, "failure": meta.get("failure"), "age_seconds": age_seconds,
            "age_warning": phase in _ACTIVE and age_seconds >= _JOB_TIME_BUDGET.total_seconds(),
            "pages": meta.get("pages", 0),
            # Recorded/executed receipt limits only; None (unknown) for a
            # finished receipt that predates recording, never today's window.
            **recorded_scope_limits(meta),
            "scope_limits_source": (meta.get("scope_limits_source")
                                    if meta.get("scope_limits_source") in SCOPE_LIMITS_SOURCES else None),
            "observed": meta.get("observed", 0), "observed_at": meta.get("observed_at"),
            "scope_start": meta.get("scope_start"), "scope_end": meta.get("scope_end"),
            "limit_reached": bool(meta.get("limit_reached")), "scope_complete": bool(meta.get("scope_complete")),
            "window_hours": SIMULATION_WINDOW_HOURS,
            "relative_window_minutes": RELATIVE_SIMULATION_WINDOW_MINUTES, "min_sample": MIN_FULL_REPLAYS, "min_coverage_percent": MIN_REPLAY_COVERAGE_PERCENT,
            "report": _public_sample_report(items, meta, retry_available=retry_scheduled),
            "ai_cost": _ai_cost(items, meta),
            # Declared queue: position among active audits and the limits
            # that bound it; provider wait is named, never silent.
            "queue": {"phase": phase,
                      "active_global_limit": MAX_ACTIVE_AUDITS_GLOBAL,
                      "active_per_actor_limit": MAX_ACTIVE_AUDITS_PER_ACTOR,
                      "max_per_actor_per_day": MAX_AUDITS_PER_ACTOR_PER_DAY,
                      "cooldown_minutes": AUDIT_COOLDOWN_MINUTES,
                      "provider_wait_until": _iso(_AUDIT_PAUSE_UNTIL) if _AUDIT_PAUSE_UNTIL else None,
                      # Scheduled only with the durable work record behind
                      # it; a legacy retry_available flag alone proves none.
                      "retry_available": retry_scheduled,
                      "retry_status": retry_job.status if retry_job else None,
                      "retry_due_at": _iso(retry_job.next_attempt_at) if retry_scheduled else None,
                      "retry_after_seconds": (
                          max(0, int((_utc(retry_job.next_attempt_at) - _now()).total_seconds()))
                          if retry_scheduled and retry_job.next_attempt_at else None),
                      "retry_stalled_reason": (
                          retry_job.last_reason
                          if retry_job and retry_job.status == "EXHAUSTED" else None)},
            "price_sources": list({(entry["name"], entry["status"], entry["as_of"]): entry
                                   for item in items if (entry := item.get("price_source"))}.values()),
            "items": [{**item, "reason": "REPLAY_MEASURED"} if item["state"] == "FULL_REPLAY"
                      else _with_failure_stage(item) for item in items]}


async def _read_existing_extractor(raw_text, actor_id):
    if single_truth_live():
        inner = make_reader_call(actor_id)
        if inner is None:
            return await route_text_single_truth(raw_text, None, actor_id)
        async def guarded_single(text, feedback=None):
            budget = _AUDIT_ATTEMPTS.get()
            if feedback is None and budget is not None:
                feedback = budget.get("feedback")
            elif budget is not None and feedback is not None:
                budget["feedback"] = feedback
            await _guard_attempt()
            try:
                reply = await inner(text, feedback)
            except BaseException as exc:
                _record_send_usage(_AUDIT_ATTEMPTS.get(),
                                   getattr(exc, "provider_usage", None))
                raise
            _record_send_usage(
                _AUDIT_ATTEMPTS.get(),
                reply.get("_provider_usage") if isinstance(reply, dict) else None)
            return reply
        budget = _AUDIT_ATTEMPTS.get() or {}
        remaining_retries = max(0, 2 - max(0, budget.get("sends", 0) - 1))
        async with reader_lane("audit"):
            return await route_text_single_truth(
                raw_text, guarded_single, actor_id, provider_retries=remaining_retries)
    url = os.getenv("AI_SERVICE_URL")
    if not url:
        return None, None
    # Same configured reader and contract gate as Historical intake; no new provider or local fallback.
    # Receipt 838: httpx cut slow provider replies at 10s with no retry while
    # ai-service walks its routes at 8s each. The transport bound now sits
    # above one route walk, one transport retry is allowed inside the
    # per-post deadline, and the audit lane is bounded separately.
    http_call = make_http_ai_call(url, actor_id, timeout=25, ai_only=True)
    async def guarded(text):
        await _guard_attempt()
        try:
            reply = await http_call(text)
        except BaseException as exc:
            # 429/503 carry the failed send's measured usage; a transport
            # failure or deadline carries none and stays unknown.
            _record_send_usage(_AUDIT_ATTEMPTS.get(),
                               getattr(exc, "provider_usage", None))
            raise
        _record_send_usage(
            _AUDIT_ATTEMPTS.get(),
            reply.get("provider_usage") if isinstance(reply, dict) else None)
        return reply
    call, model = make_ai_first_call(guarded, retry_delays=(2.0,), transient_only=True)
    decision, unread = await read_verified_historical_text(
        NO_LOCAL, raw_text, call, deadline_seconds=30, lane="audit")
    decision, contract = gate_ai_decision(decision, raw_text, NO_LOCAL)
    record = live_record(decision, raw_text, NO_LOCAL, model, contract)
    if record and unread:
        # Any numbers left unread disqualify this unreviewed public snapshot.
        record["unread_numbers"] = unread[:8]
        record["needs_review"] = True
    return decision, record


# A public claim is a statement about something said to have happened, not a
# recommendation or paper return. Keep this audited-feed wording narrow.
_PUBLIC_PROFIT_CLAIM = re.compile(
    r"\A\s*(?:(?:#[A-Z0-9]{2,24}|[A-Z0-9]{2,15}USDT)\s+)*(?:عملات\s+)?(?:تم\s+تحقيق|حققنا)\s+(?:ال)?ربح[ًا]*(?!\w)",
    re.I,
)
# Normalize only the conservative veto markers. The opening claim and all
# input passed to the actual historical classifier/reader stay untouched.
_PUBLIC_MARKER_FOLD = str.maketrans("ىة", "يه", "ـًٌٍَُِّْٰ️")
# Grammatical markers only. Conjunctions attach to either Arabic family;
# nominal markers also take a preposition/article and a possessive ending.
_PUBLIC_AR_CONNECTOR = r"[وف]?"
_PUBLIC_AR_NOMINAL_PREFIX = r"(?:[بك]?(?:ال)?|ل(?:ل)?)"
_PUBLIC_AR_POSSESSIVE = r"(?:نا|هما|هم|هن|ها|ه|كما|كم|كن|ك|ي)"
# These unbound nouns end in ة (folded to ه); a possessive
# construction uses ت before the pronoun. Do not append to the folded ه.
_PUBLIC_AR_TA_ENDING = rf"(?:ه|ت{_PUBLIC_AR_POSSESSIVE})"
_PUBLIC_AR_CLOSURE = rf"(?:(?:ال)[إا]غلاق|[إا]غلاق{_PUBLIC_AR_POSSESSIVE}?)"
_PUBLIC_AR_CONDITION = (
    # The two idioms exclude only their own token, not later conditions.
    r"(?:[إا]ذا|إن(?!\s+شاء\s+الله(?!\w))|لو|لم|لن|ليس|ليست|هل|عندما|متي|حينما|حين|كلما|حالما|حتي|طالما"
    r"|في\s+(?!الحال(?!\w))(?:ال)?حاله?|ب(?:ال)?حاله?|(?:علي|بعد|قبل)\s+[أا]ن"
    rf"|(?:عند|حال|لدي)\s+{_PUBLIC_AR_CLOSURE}|(?:ب|في\s+)(?:ال)?انتظار{_PUBLIC_AR_POSSESSIVE}?\s+{_PUBLIC_AR_CLOSURE}"
    r"|(?:مرهون(?:ه|ان|ين|ون|ات)?|(?:م|ي|ت)توقف(?:ه|ان|ين|ون|ات)?)(?=\s+(?:ب(?=\w)|علي\s+))"
    rf"|{_PUBLIC_AR_NOMINAL_PREFIX}(?:(?:شرط|[اأإ]فتراض|رهن|[اأإ]شتراط)(?:ا|{_PUBLIC_AR_POSSESSIVE})?"
    rf"|(?:شريط|شرطي){_PUBLIC_AR_TA_ENDING})"
    rf"|{_PUBLIC_AR_NOMINAL_PREFIX}مجرد\s+(?:[أا]ن|ما|{_PUBLIC_AR_CLOSURE})|مشروط(?:ا|ه|ان|ين|ون|ات)?)"
)
_PUBLIC_EN_CONDITION = (
    r"(?:if|when|unless|provided\s+that|assuming|subject\s+to|in\s+case|once|until|as\s+long\s+as"
    r"|on\s+condition\s+that|pending)"
)
_PUBLIC_NON_STATEMENT = re.compile(
    rf"[؟?]|(?<!\w)(?:{_PUBLIC_AR_CONNECTOR}{_PUBLIC_AR_CONDITION}|{_PUBLIC_EN_CONDITION})(?!\w)", re.I,
)

# Level syntax = label, separator, optional modifier tokens, then a number
# marker. Underscores and punctuation in this grammar are structural.
_PUBLIC_LEVEL_AR = (
    rf"{_PUBLIC_AR_CONNECTOR}{_PUBLIC_AR_NOMINAL_PREFIX}"
    rf"(?:(?:دخول|وقف|هدف|[أا]هداف|شراء|شراؤ|بيع|خروج|ستوب|[إا]غلاق){_PUBLIC_AR_POSSESSIVE}?|"
    rf"تصفي{_PUBLIC_AR_TA_ENDING}|"
    # A compound attaches possession to its second noun, not the outer label.
    rf"(?:وقف|[إا]يقاف)\s+(?:الخساره|خسار{_PUBLIC_AR_TA_ENDING})|"
    rf"(?:جني|[أا]خذ)\s+(?:(?:ال)?(?:ربح|[أا]رباح)|(?:ربح|[أا]رباح){_PUBLIC_AR_POSSESSIVE})|"
    r"تيك[-_\s]+بروفيت|ستوب[-_\s]+لوس)"
)
_PUBLIC_LEVEL_EN = r"(?:entr(?:y|ies)|buy(?:ing)?|sell(?:ing)?|exit|sl|stop(?:[-_\s]*loss)?|tp|targets?|take[-_\s]*profit)"
_PUBLIC_LEVEL_SEPARATOR = r"(?:\s*(?:[:=：@_–—|/~(-✅✔🎯🚀📍➡]\s*){1,3}|\s+)"
_PUBLIC_LEVEL_ORDINAL = r"(?:رقم|number|no\.?)\s*(?:\d{1,2}|واحد|اثنين|ثلاثه|one|two|three|four|five)"
_PUBLIC_LEVEL_MODIFIER = (
    r"(?:عند|علي|من|[إا]لي|بسعر|(?:ال)?(?:سعر|مستوي|منطقه|نقطه|[أا]ول|ثاني|ثالث|رابع|خامس|سادس|سابع|ثامن|تاسع|عاشر)"
    rf"|at|(?:a|the)\s+(?:price|level)|price|level|zone|point|range|is|of|from|to|first|second|third|{_PUBLIC_LEVEL_ORDINAL})"
)
_PUBLIC_WRITTEN_LEVEL = re.compile(
    rf"(?<![^\W_])(?:{_PUBLIC_LEVEL_AR}|{_PUBLIC_LEVEL_EN})(?:"
    # A bare attached number must end its field; `TP1 hit` is not a written price.
    r"\d+(?:[.,٫]\d+)?(?=[ \t]*(?:$|[\n،,;؛|/)\]]))|"
    rf"\d{{0,2}}(?![^\W_]){_PUBLIC_LEVEL_SEPARATOR}"
    rf"(?:{_PUBLIC_LEVEL_MODIFIER}(?![^\W_]){_PUBLIC_LEVEL_SEPARATOR}){{0,4}}[$€£]?\d)", re.I,
)


# The one written level a closed-result card may state without becoming a
# prospective plan: its labelled exit price, exactly as closed_result
# recognises it ("Exit: 115", "Exit price: 115", "سعر الخروج: 115"). The
# exemption is scoped to that single span only, never to the whole post and
# never to every exit-labelled level in it: a second exit price beside the
# card (the next recommendation's "Exit: 120") is a prospective level.
_CLOSED_RESULT_EXIT = re.compile(
    r"(?:actual|historical)\s+(?:exit|close)(?:\s*price)?\s*[:：]?[^\w\n]{0,12}[\d,]+(?:\.\d+)?"
    r"|(?:exit|close)\s*price\s*[:：]?[^\w\n]{0,12}[\d,]+(?:\.\d+)?"
    r"|(?<![\w])exit\s*[:：][^\w\n]{0,12}[\d,]+(?:\.\d+)?"
    r"|سعر\s*(?:الخروج|الإغلاق)\s+الفعلي\s*[:：]?\s*[\d,]+(?:\.\d+)?"
    r"|(?:الخروج|الإغلاق)\s+الفعلي\s*[:：]?\s*[\d,]+(?:\.\d+)?"
    r"|سعر\s*(?:الخروج|الإغلاق)\s*[:：]?\s*[\d,]+(?:\.\d+)?", re.I)
# An exit explicitly labelled actual/historical is the finished trade's own
# exit wherever the card states it -- before or after its percent result.
# A plain "Exit:" after a percent result keeps the v5 reading: it may be
# the next plan's prospective level, so it still vetoes.
_HISTORICAL_EXIT_LABEL = re.compile(
    r"\b(?:actual|historical)\s+(?:exit|close)\b|(?:الخروج|الإغلاق)\s+الفعلي", re.I)


_NEXT_PLAN_HEADING = re.compile(
    r"(?im)^[^\n]*(?:next|new)\s+(?:recommendation|trade|signal|setup)\b"
    r"|^[^\n]*(?:التوصية|الصفقة|الإشارة)\s+(?:التالية|الجديدة)\b"
    r"|^[^\n]*(?:توصية|صفقة|إشارة)\s+(?:جديدة|تالية)\b")
_PERCENT_RESULT = re.compile(
    r"(?i)(?:result|profit|النتيجة|الربح)[^\n%٪]{0,24}[+-]?[\d,]+(?:\.\d+)?\s*[%٪]"
    r"|[+-][\d,]+(?:\.\d+)?\s*[%٪]")
_ENTRY_AFTER_LEVEL = re.compile(
    r"(?i)(?:entry|enter)\s+(?:after|above|over)\s*(?:(?:break|breaking|close above)\s+)?[:：]?\s*[\d,]+(?:\.\d+)?"
    r"|(?:الدخول|دخول)\s+بعد\s+(?:(?:كسر|اختراق|تجاوز|الإغلاق فوق)\s+)?[:：]?\s*[\d,]+(?:\.\d+)?")


def _without_proven_closed_exit(markers, text):
    """Drop only an exit span bound to the closed-result span itself.

    An exit is exempt only as the first exit-labelled level in the same
    heading-delimited segment that closed_result proves closed. A plain
    exit label is exempt only before that segment states a complete
    percent result: a percent card followed by a next-plan ``Exit: 120``
    -- with or without a next heading -- never borrows the card's closure,
    the exit stays a written prospective level and vetoes the claim label.
    An exit explicitly labelled actual/historical ("Actual Exit: 115",
    "سعر الخروج الفعلي: 115") is the finished trade's own exit in either
    order, so a clean closed card stating its percent result before its
    actual exit keeps the exemption exactly as the exit-first order does;
    swapping two lines of the same card never changes its classification.
    Any second exit stays and vetoes likewise.
    """
    headings = [m.start() for m in _NEXT_PLAN_HEADING.finditer(markers)]
    bounds = [0, *headings, len(markers)]
    for match in _CLOSED_RESULT_EXIT.finditer(markers):
        seg_start = max(b for b in bounds if b <= match.start())
        seg_end = min(b for b in bounds if b > match.start())
        segment = markers[seg_start:seg_end]
        if _CLOSED_RESULT_EXIT.search(segment).start() != match.start() - seg_start:
            continue
        historical = bool(_HISTORICAL_EXIT_LABEL.search(match.group(0)))
        if not historical and _PERCENT_RESULT.search(markers[seg_start:match.start()]):
            continue
        closed = classify_closed_result((text or markers)[seg_start:seg_end])
        proven = (closed or {}).get("exit_price")
        stated = re.search(r"[\d,]+(?:\.\d+)?$", match.group(0)).group(0).replace(",", "")
        if not proven and historical and re.search(
                r"trade\s*closed|final\s*close|net\s*result|تم\s*إغلاق\s*الصفقة|نتيجة\s*الصفقة",
                segment, re.I):
            # closed_result parses neither the actual/historical label nor
            # an Arabic percent result; the segment's own closed marker
            # (the same markers closed_result requires) plus the explicit
            # historical label prove this span is the finished exit.
            proven = stated
        if not proven:
            continue

        def normalised(value):
            return value.rstrip("0").rstrip(".") if "." in value else value

        if normalised(stated) != normalised(proven):
            continue
        return markers[:match.start()] + " " + markers[match.end():]
    return markers


def _non_statement(text):
    """Condition/question wording: never a retrospective claim or an update."""
    return bool(_PUBLIC_NON_STATEMENT.search((text or "").translate(_PUBLIC_MARKER_FOLD)))


def _claim_label_vetoed(text):
    """One veto for every audit path that could accept a success-claim label.

    A condition or question is never a retrospective claim. A written plan
    level likewise leaves the post to ordinary extraction/replay. An
    explicit closed-result card is exempt only for its one proven labelled
    exit price (the stated result, not a prospective level), so "Trade
    closed / Exit: 115" and the Arabic form stay claims; any other written
    level in the same post -- entry/stop/target, or a second exit price for
    the next recommendation -- is a prospective plan beside the card and
    vetoes it. These markers extract no price and give no recommendation
    authority.
    """
    markers = (text or "").translate(_PUBLIC_MARKER_FOLD)
    if _PUBLIC_NON_STATEMENT.search(markers):
        return True
    cleaned = _without_proven_closed_exit(markers, text)
    return bool(_PUBLIC_WRITTEN_LEVEL.search(cleaned) or _ENTRY_AFTER_LEVEL.search(cleaned))


def _audit_classification(text, projection=None):
    """Classify for the audit with the claim veto applied before any label.

    Initial intake, replay after the reader returns, and claim linking all
    go through here, so a vetoed post can never carry SUCCESS_CLAIM (or a
    claimed target) in one path after being cleared in another. Suppressing
    the claim re-derives the ordinary label from the same text/projection:
    a complete written plan is COMPLETE and replays on its own terms, an
    unresolved reading stays REVIEW_REQUIRED in the denominator. The update
    wording is suppressed with it: a vetoed condition/question (or vetoed
    written plan carrying a claim line) must not re-enter as an excluded
    UPDATE linked to the original instead of reaching the reader. The
    analysis wording is suppressed on the same non-statement condition: an
    analytical closing question carrying an Arabic target line ("تحليل /
    هل نغلق الصفقة عند الهدف؟ / تحقق الهدف") first derives the shared
    SUCCESS_CLAIM label, so without this it would re-derive
    ANALYSIS_WITHOUT_NUMBERS here and be excluded at intake before the
    reader ever sees it, leaving the link pass to repair the label after
    the fact. A genuine explicit update -- no condition, question or claim
    line -- keeps its UPDATE label and stays linkable exactly as before,
    and plain analysis with no condition/question keeps its excluded
    ANALYSIS_WITHOUT_NUMBERS label.
    """
    classification = classify_message(text, projection)
    kind = classification.get("kind")
    if kind == "SUCCESS_CLAIM" and _claim_label_vetoed(text):
        classification = classify_message(
            text, projection, suppress_claim=True, suppress_update=True,
            suppress_analysis=_non_statement(text))
    elif kind == UPDATE and _non_statement(text):
        classification = classify_message(text, projection, suppress_claim=True, suppress_update=True)
    elif kind == ANALYSIS_WITHOUT_NUMBERS and _non_statement(text):
        # An Arabic closing question mentioning a target is not analysis to
        # exclude before the reader: it stays in the denominator.
        classification = classify_message(
            text, projection, suppress_claim=True, suppress_update=True, suppress_analysis=True)
    return classification


def _saved_label_vetoed(kind, text):
    """Whether a saved SUCCESS_CLAIM/UPDATE label is vetoed by its own text.

    A saved claim is vetoed whenever the claim veto fires. A saved update is
    vetoed when the text is a condition/question, or when it carries a claim
    line inside a vetoed written plan (the reclassified-update shape); a
    genuine explicit update is never vetoed here.
    """
    if kind == "SUCCESS_CLAIM":
        return _claim_label_vetoed(text)
    if kind == ANALYSIS_WITHOUT_NUMBERS:
        return _non_statement(text)
    if kind == UPDATE:
        return _non_statement(text) or (
            _claim_label_vetoed(text) and classify_message(text).get("kind") == "SUCCESS_CLAIM")
    return False


def _public_profit_claim(text):
    # Only an opening assertion (possibly after asset tags), not a match
    # restarted on a later line after a condition or a question. Any written
    # plan level leaves the post to the ordinary classifier and replay gate.
    # These markers do not extract a price or give a recommendation authority.
    if not _PUBLIC_PROFIT_CLAIM.match(text):
        return False
    markers = text.translate(_PUBLIC_MARKER_FOLD)
    return not _PUBLIC_NON_STATEMENT.search(markers) and not _PUBLIC_WRITTEN_LEVEL.search(markers)


def _initial_item(receipt, *, now):
    meta = receipt.metadata_json or {}
    raw = receipt.raw_text or ""
    classification = _audit_classification(raw)
    if classification.get("kind") == REVIEW_REQUIRED and _public_profit_claim(raw):
        classification = {**classification, "kind": "SUCCESS_CLAIM", "claimed_target_index": None}
    kind = classification.get("kind")
    # Even when the post has to be excluded or withheld, preserve a recognized
    # statement as evidence, without promoting it into the replay denominator.
    claim = (classification,) if kind == "SUCCESS_CLAIM" else ()
    if meta.get("audit_repost"):
        return AuditItemState.EXCLUDED, "REPOST_OUTSIDE_SCOPE", *claim
    if receipt.validation_status == "DUPLICATE" and not meta.get("audit_edit_marker"):
        return AuditItemState.EXCLUDED, "DUPLICATE_TEXT", *claim
    if meta.get("audit_edit_marker"):
        return AuditItemState.NON_AUDITABLE, "EDIT_MARKER_VISIBLE", *claim
    if not raw or not receipt.source_message_timestamp or receipt.validation_status != "STAGED":
        return AuditItemState.NON_AUDITABLE, "TEXT_OR_TIMESTAMP_UNAVAILABLE", *claim
    if kind == "SUCCESS_CLAIM":
        return AuditItemState.EXCLUDED, "SUCCESS_CLAIM", classification
    if classification.get("percent_target_ambiguous"):
        return AuditItemState.NON_AUDITABLE, "PERCENT_TARGET_AMBIGUOUS", classification
    # Follow-ups and numberless analysis are excluded before the window
    # check: a recent update is not a denominator post awaiting its window.
    if kind == ANALYSIS_WITHOUT_NUMBERS:
        return AuditItemState.EXCLUDED, kind, classification
    if kind == UPDATE:
        return AuditItemState.EXCLUDED, "UPDATE_OF_ORIGINAL", classification
    if _utc(receipt.source_message_timestamp) + _WINDOW > now:
        return AuditItemState.NON_AUDITABLE, "HISTORICAL_WINDOW_NOT_FINISHED"
    return None


_PERCENT_VALUE = re.compile(
    r"^\s*(?:[-•]\s*)?(?:(?:target\s+price\s+(?:move|change)|حركة\s+سعر\s+الهدف)\s*[:：]?\s*\+?(\d+(?:[.٫]\d+)?)\s*[%٪]"
    r"|(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]?\s*\+(\d+(?:[.٫]\d+)?)\s*[%٪]\s*(?:profit|ربح)"
    r"|(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]\s*(\d+(?:[.٫]\d+)?)\s*[%٪]\s+(?:profit|ربح))\s*$",
    re.I | re.M)


def _percent_candidate_from_text(text):
    """Explicit percent plan proven from the source text alone, or None.

    The existing target study contract verifies every term against labelled
    source lines; a bare "TP1: 10%" never validates. No AI reading is trusted
    for these numbers, and none is needed when the text states them plainly.
    """
    text = text or ""
    if classify_message(text).get("percent_target_ambiguous"):
        # An explicit percent beside a bare one proves neither plan: the
        # bare percent's meaning is unstated, so no candidate may reach
        # basis proof or G6 behind the explicit line.
        return None
    match = _PERCENT_VALUE.search(text)
    asset = re.search(r"(?<![\w#$])[#$]([A-Z0-9]{2,15}(?:USDT|USDC))\b", text.upper())
    asset = asset or re.search(r"(?im)^\s*(?:asset|symbol|الرمز)\s*[:：]\s*([A-Z0-9]{2,15}(?:USDT|USDC))\s*$", text.upper())
    side = re.search(r"(?i)(?<!\w)(LONG|SHORT|شراء|بيع)(?!\w)", text)
    market = re.search(r"(?i)(?<!\w)(SPOT|FUTURES|سبوت|فيوتشر)(?!\w)", text)
    entry = re.search(r"(?im)^\s*(?:entry|الدخول|دخول)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*$", text)
    stop = re.search(r"(?im)^\s*(?:sl|stop(?:\s*loss)?|(?:ال)?وقف(?:\s+الخسارة)?|ستوب)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)\s*$", text)
    if not all((match, asset, side, market, entry, stop)):
        return None
    candidate = {
        "asset": asset.group(1), "side": {"شراء": "LONG", "بيع": "SHORT"}.get(side.group(1), side.group(1).upper()),
        "market": {"سبوت": "SPOT", "فيوتشر": "FUTURES"}.get(market.group(1), market.group(1).upper()),
        "entry": entry.group(1), "stop_state": "STATED", "stop_loss": stop.group(1),
        "targets": [{"unit": "PRICE_MOVE_PCT",
                     "value": next(g for g in match.groups() if g).replace("٫", ".")}],
    }
    typed = validate_target_study_candidate(text, candidate)
    return (candidate, typed) if typed else None


def _percent_ai_plan_proven(record, raw_text):
    """True only when the AI actually read this percent plan.

    AI alone interprets (2026-12-22): a truthy routing record is not a
    reading. A provider deadline/failure or unusable output leaves the
    post provider-unread, and a conflicting/non-signal reading never
    authorizes replaying terms extracted locally from the text. The
    deterministic fill proof may run only for the plan the AI read:
    asset/side/market/entry/stop matching the explicit source terms.
    """
    if not isinstance(record, dict) or record.get("outcome") != AI_PARSED:
        return False
    if record.get("failure_class"):
        return False
    proven = _percent_candidate_from_text(raw_text)
    if proven is None:
        return False
    _candidate, typed = proven
    reading = record.get("final_reading") or {}
    if not isinstance(reading, dict):
        return False
    from decimal import Decimal, InvalidOperation
    def _num(value):
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return None
    return (
        str(reading.get("asset") or "").upper() == str(typed["asset"]).upper()
        and str(reading.get("side") or "").upper() == str(typed["side"]).upper()
        and str(reading.get("market") or "").upper() == str(typed["market"]).upper()
        and _num(reading.get("entry")) is not None
        and _num(reading.get("entry")) == _num(typed["entry"])
        and _num(reading.get("stop_loss")) is not None
        and _num(reading.get("stop_loss")) == _num(typed["stop_loss"])
    )


def _prove_percent_basis(receipt, provider, start, deadline=None):
    """Prove the relative basis off the actual fill on the G6 candles.

    Written entry 100 filled at 97 with a 10% target proves 106.7, never
    110: the existing stopped-relative contract measures from the proved
    fill, and the same fetched candles are handed to G6 unchanged.
    """
    proven = _percent_candidate_from_text(receipt.raw_text)
    if proven is None:
        return None, None
    candidate, typed = proven
    end = start + _RELATIVE_WINDOW
    if deadline is not None and _now() >= deadline:
        raise _AuditBudgetExceeded
    try:
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider = BinanceHistoricalOhlcvProvider(max_pages=2)
        import inspect
        fetch_kwargs = {}
        if deadline is not None and "deadline" in inspect.signature(provider.fetch_with_coverage).parameters:
            fetch_kwargs["deadline"] = deadline
        bars, endpoint, coverage = provider.fetch_with_coverage(
            asset=typed["asset"], market=typed["market"], interval="1m", start=start, end=end,
            limit=RELATIVE_SIMULATION_WINDOW_MINUTES, **fetch_kwargs)
    except TimeoutError:
        if deadline is not None and _now() >= deadline:
            raise _AuditBudgetExceeded
        return None, None
    except Exception:
        return None, None
    coverage_label = getattr(getattr(coverage, "status", None), "value", None)
    basis = prove_stopped_relative_basis(
        terms=typed, candles=bars, decision_time=start, replay_end=end,
        evidence_as_of=_now(), interval="1m", coverage=coverage_label)
    if basis is None:
        return None, None
    receipt.metadata_json = {**(receipt.metadata_json or {}), "target_observation_terms": candidate}

    class _ReuseCandles:
        def fetch_with_coverage(self, **request):
            if (str(request.get("asset", "")).upper() != typed["asset"]
                    or str(request.get("market", "")).upper() != typed["market"]
                    or request.get("interval") != "1m" or request.get("start") != start
                    or request.get("end") != end):
                raise ValueError("Relative replay requested different market evidence")
            return bars, endpoint, coverage

    return basis, _ReuseCandles()


def _settle_interrupted(session, batch_id):
    """No pending item survives an interruption without a named final reason."""
    for receipt in _receipt_rows(session, batch_id):
        item = (receipt.metadata_json or {}).get("channel_audit_item")
        if not item:
            receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": _report_item(
                receipt.source_message_id, AuditItemState.NON_AUDITABLE, "AUDIT_INTERRUPTED",
                published_at=_iso(receipt.source_message_timestamp))}
        elif item.get("state") == "PENDING":
            # Begun but never settled: named outcome, spent attempt and
            # its unknown measurement preserved, never erased.
            receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": {
                **item, "state": AuditItemState.NON_AUDITABLE.value,
                "reason": "AUDIT_INTERRUPTED"}}


def _claim_outside_replay_window(original, claim_at):
    # A replay that ends by its observation limit, not a proven terminal
    # event, cannot rule out a later hit claimed outside that window.
    end = (original.get("market_coverage") or {}).get("end")
    return bool(end and original.get("reason") not in {"CLOSED_STOP", "CLOSED_TARGETS"}
                and datetime.fromisoformat(end) < claim_at)


def _apply_saved_claim_comparison(item, original, *, text, claim_at):
    """Compare to the existing verified replay only; never infer a profit metric."""
    claimed = item.get("claimed_target_index")
    if claimed is None and item["classification"] == UPDATE:
        if original.get("state") == "FULL_REPLAY":
            item["claim_vs_replay"] = f"ORIGINAL_REPLAY_{original['reason']}"
        else:
            item["claim_unresolved_reason"] = "ORIGINAL_REPLAY_NOT_VERIFIED"
        return
    if _public_profit_claim(text):
        item["claim_unresolved_reason"] = "CLAIM_PROFIT_BASIS_NOT_PROVEN"
        return
    if original.get("state") != "FULL_REPLAY":
        item["claim_unresolved_reason"] = "ORIGINAL_REPLAY_NOT_VERIFIED"
        return
    hits = sorted((r for r in original.get("replay_target_hits") or [] if r.get("index") and r.get("at")), key=lambda row: row["at"])
    activated_at = original.get("replay_activated_at")
    activated = datetime.fromisoformat(activated_at) if activated_at else None
    # Both claim forms require a strictly earlier verified fill. Equal OHLCV
    # timestamps can be the same candle open, not proof of touch order.
    # Do not treat event list order or candle closure as independent evidence.
    observed_hits = [(r, datetime.fromisoformat(r["at"])) for r in hits
                     if claimed is None or r["index"] == claimed]
    prior_hits = [(r, at) for r, at in observed_hits if at + timedelta(minutes=1) <= claim_at]
    hit = next((r for r, at in prior_hits if activated is not None and activated < at), None)
    if hit is not None:
        item["claim_vs_replay"] = f"ORIGINAL_REPLAY_TP{hit['index']}_HIT"
        item["claim_target_hit_at"] = hit["at"]
    elif activated is not None and any(activated == at for _, at in prior_hits):
        item["claim_unresolved_reason"] = "ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN"
    elif _claim_outside_replay_window(original, claim_at):
        item["claim_unresolved_reason"] = "ORIGINAL_REPLAY_OUTSIDE_CLAIM_WINDOW"
    elif activated is None or activated > claim_at or prior_hits:
        # If a relevant hit had already closed but none can be paired with an
        # earlier verified fill, it cannot support either form of claim.
        item["claim_vs_replay"] = "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN"
    elif claimed is not None:
        item["claim_vs_replay"] = "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED"
    else:
        item["claim_vs_replay"] = "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM"


def _link_updates_and_claims(session, batch_id):
    """Persist each claim's disposition even where no original can be proven."""
    # Copy nested JSON before changing it so a fresh session sees the verdict.
    rows = [(receipt, dict((receipt.metadata_json or {}).get("channel_audit_item") or {}))
            for receipt in _receipt_rows(session, batch_id)]
    by_id = {receipt.source_message_id: (receipt, item) for receipt, item in rows if receipt.source_message_id is not None}
    for receipt, item in rows:
        kind = item.get("classification")
        if _saved_label_vetoed(kind, receipt.raw_text or ""):
            # A saved claim/update label on a condition/question/written
            # plan is not evidence: strip every claim field, restore the
            # post to the denominator if the label had excluded it, and
            # never link or compare it against the original it replies to.
            for stale in ("linked_message_id", "claim_vs_replay", "claim_target_hit_at",
                          "claim_unresolved_reason", "claimed_target_index"):
                item.pop(stale, None)
            item["classification"] = REVIEW_REQUIRED
            if item.get("state") == "EXCLUDED" and item.get("reason") in {"SUCCESS_CLAIM", "UPDATE_OF_ORIGINAL", ANALYSIS_WITHOUT_NUMBERS}:
                item["state"] = AuditItemState.NON_AUDITABLE.value
                item["reason"] = "STANDALONE_LEVELS_NOT_PROVEN"
            receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": item}
            if session is not None:
                flag_modified(receipt, "metadata_json")
            continue
        if kind not in {UPDATE, "SUCCESS_CLAIM"}:
            continue
        for stale in ("linked_message_id", "claim_target_hit_at", "claim_unresolved_reason"):
            item.pop(stale, None)
        item["claim_vs_replay"] = "ORIGINAL_NOT_VERIFIED"
        parent_id = getattr(receipt, "source_reply_to_message_id", None)
        found = by_id.get(parent_id) if parent_id is not None else None
        text = receipt.raw_text or ""
        if item.get("claimed_target_index") is None and not _public_profit_claim(text):
            claimed = _audit_classification(text).get("claimed_target_index")
            if claimed is not None:
                item["claimed_target_index"] = claimed
        if item.get("reason") == "DUPLICATE_TEXT":
            item["claim_unresolved_reason"] = "CLAIM_DUPLICATE_TEXT"
        elif item.get("reason") in {"EDIT_MARKER_VISIBLE", "REPOST_OUTSIDE_SCOPE", "TEXT_OR_TIMESTAMP_UNAVAILABLE"}:
            item["claim_unresolved_reason"] = "CLAIM_POST_NOT_USABLE"
        elif parent_id is None:
            item["claim_unresolved_reason"] = "ORIGINAL_REPLY_NOT_OBSERVED"
        elif found is None:
            item["claim_unresolved_reason"] = "ORIGINAL_NOT_IN_SAMPLE"
        else:
            other, original = found
            claim_at = _utc(receipt.source_message_timestamp) if receipt.source_message_timestamp else None
            original_at = _utc(other.source_message_timestamp) if other.source_message_timestamp else None
            asset, side = original.get("asset"), original.get("side")
            symbols = set(re.findall(r"\b[A-Z0-9]{2,15}USDT\b", text.upper()))
            opposite = r"\bSHORT\b|بيع" if side == "LONG" else r"\bLONG\b|شراء" if side == "SHORT" else None
            if not claim_at or not original_at or original_at >= claim_at:
                item["claim_unresolved_reason"] = "ORIGINAL_CHRONOLOGY_NOT_PROVEN"
            elif (asset and symbols and str(asset).upper() not in symbols) or (opposite and re.search(opposite, text, re.I)):
                item["claim_unresolved_reason"] = "ORIGINAL_LINK_CONFLICT"
            elif not original.get("message_id"):
                item["claim_unresolved_reason"] = "ORIGINAL_TERMS_NOT_PROVEN"
            else:
                # This is the proven reply target, not a claim of trade eligibility.
                item["linked_message_id"] = original["message_id"]
                if original.get("classification") not in {"COMPLETE", "ENTRY_ZONE", "PERCENT_TARGET"} or not asset or not side:
                    item["claim_unresolved_reason"] = "ORIGINAL_TERMS_NOT_PROVEN"
                else:
                    _apply_saved_claim_comparison(item, original, text=text, claim_at=claim_at)
        receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": item}
        if session is not None:
            flag_modified(receipt, "metadata_json")
    if session is not None and hasattr(session, "flush"):
        session.flush()


def _replay_existing_engines(session, *, batch, receipt, record, provider=None, deadline=None):
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    session.flush()
    intake = HistoricalWebIntakeService()
    revision = intake.message_foundation.record_receipt(session, receipt=receipt)
    projection = intake.semantic_service.materialize_revision(session, revision_id=revision.id)
    classification = _audit_classification(receipt.raw_text, projection)
    kind = classification["kind"]
    terms = (projection.get("canonical") or {}) if isinstance(projection, dict) else {}
    extra = {"classification": kind, "risk": classification.get("risk"),
             "entry_zone": classification.get("entry_zone_bounds"),
             "asset": terms.get("asset"), "side": terms.get("side") or terms.get("direction")}
    if classification.get("percent_target_ambiguous"):
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "PERCENT_TARGET_AMBIGUOUS", **extra)
    if kind != "PERCENT_TARGET" and _percent_ai_plan_proven(record, receipt.raw_text):
        # The AI read this plan but a percent target carries no price, so
        # its reading can never become a SUCCESS projection (MISSING
        # targets) and classification stays REVIEW_REQUIRED. The explicit
        # percent contract below is proven from the labelled source lines
        # the AI read and the proved fill, not from the projection. A
        # provider deadline/failure or a conflicting reading never
        # reaches here: no local extraction replays an unread plan.
        kind = "PERCENT_TARGET"
        extra["classification"] = kind
    if kind == "PERCENT_TARGET" and not _percent_ai_plan_proven(record, receipt.raw_text):
        # Classification alone never authorizes a percent replay.
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "EXTRACTION_UNAVAILABLE", **extra)
    if kind == "NO_STATED_STOP":
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "NO_STATED_STOP_UNDEFINED_RISK", **extra)
    if kind == "ENTRY_ZONE":
        # No proven edge policy passes real bounds into G6; collapsing the
        # zone to one edge would fabricate a completed replay. Bounds are
        # reported, the item stays non-auditable with a named reason.
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "ENTRY_ZONE_EDGE_POLICY_NOT_PROVEN", **extra)
    relative_basis = None
    replay_provider = provider
    if kind == "PERCENT_TARGET":
        # The explicit percent plan is proven from source text and proved
        # fill, not from the AI projection: a needs-review reading of the
        # percent line must not stop it before G6 with a generic reason.
        if deadline is not None and _now() >= deadline:
            return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                                "AUDIT_TIME_BUDGET", **extra)
        try:
            relative_basis, replay_provider = _prove_percent_basis(
                receipt, provider, _utc(receipt.source_message_timestamp), deadline=deadline)
        except _AuditBudgetExceeded:
            return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                                "AUDIT_TIME_BUDGET", **extra)
        if relative_basis is None:
            return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                                "PERCENT_TARGET_NOT_PROVEN", **extra)
        extra.update(asset=relative_basis and (receipt.metadata_json or {}).get(
            "target_observation_terms", {}).get("asset"), side=(receipt.metadata_json or {}).get(
            "target_observation_terms", {}).get("side"))
    elif (projection.get("status") != "SUCCESS" or projection.get("reading_needs_review")
            or projection.get("reading_provisional") or kind != "COMPLETE"):
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "STANDALONE_LEVELS_NOT_PROVEN", **extra)
    draft = session.scalar(select(HistoricalRecommendationDraft).where(
        HistoricalRecommendationDraft.revision_id == revision.id, HistoricalRecommendationDraft.draft_kind == "NEW_RECOMMENDATION"))
    if draft is None and relative_basis is not None:
        from .historical_adjudication_service import HistoricalAdjudicationService
        draft = HistoricalAdjudicationService().adjudicate(session, revision_id=revision.id)
    if draft is None or draft.status not in {"DRAFT", "REVIEW_REQUIRED"}:
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "REPLAY_GATE_BLOCKED")
    HistoricalEvidenceIngestionService().ingest_public_audit_receipt(session, batch=batch, receipt=receipt, revision=revision)
    HistoricalForwardingService._accept_automatic_historical_draft(
        draft, policy="HISTORICAL_RELATIVE_STUDY_V1" if relative_basis else PUBLIC_PREVIEW_POLICY)
    signal = HistoricalSignalMaterializationService().materialize(
        session, draft_id=draft.id, verified_relative_basis=relative_basis)
    materialization = session.scalar(select(HistoricalSignalMaterialization).where(
        HistoricalSignalMaterialization.draft_id == draft.id, HistoricalSignalMaterialization.signal_id == signal.id))
    if materialization is None or signal.eligible_for_ranking or signal.trust_tier != "UNVERIFIED":
        raise ValueError("Public audit simulation isolation failed")
    if deadline is not None and _now() >= deadline:
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE,
                            "AUDIT_TIME_BUDGET", **extra)
    start = _utc(signal.decision_timestamp)
    replay = HistoricalMarketReplayService().replay_g6(session, signal_id=signal.id, materialization_id=materialization.id,
        start=start, replay_end=start + (_RELATIVE_WINDOW if relative_basis else _WINDOW),
        interval="1m", limit=RELATIVE_SIMULATION_WINDOW_MINUTES if relative_basis else 1500, provider=replay_provider)
    item = _from_replay(receipt.source_message_id, replay.get("run"))
    # The row announces the window it actually replayed: a percent-target
    # FULL_REPLAY covers the 1000-minute G6 bound, never the 24-hour window.
    item["window_minutes"] = (RELATIVE_SIMULATION_WINDOW_MINUTES if relative_basis
                              else SIMULATION_WINDOW_HOURS * 60)
    item.update({key: value for key, value in extra.items() if value is not None})
    hits = [{"index": int(event.event_type[2:]), "at": _iso(event.event_timestamp)}
            for event in replay.get("events") or []
            if str(getattr(event, "event_type", "")).startswith("TP")
            and str(getattr(event, "event_type", ""))[2:].isascii() and str(getattr(event, "event_type", ""))[2:].isdigit()
            and getattr(event, "replay_status", None) == "VERIFIED"
            and getattr(event, "event_timestamp", None) is not None]
    if hits:
        item["replay_target_hits"] = hits
    activated = next((_iso(event.event_timestamp) for event in replay.get("events") or []
                      if str(getattr(event, "event_type", "")) == "ACTIVATED"
                      and getattr(event, "replay_status", None) == "VERIFIED"
                      and getattr(event, "event_timestamp", None) is not None), None)
    if activated:
        item["replay_activated_at"] = activated
    if signal.targets:
        item["target_count"] = len(signal.targets)
    return item


# Existing reader outcomes, not a new extraction or qualification path. Only
# bounded facts reach the saved audit; no provider payload, trace or text.
_READER_STOP_CODES = frozenset({"SINGLE_TRUTH_NOT_CONFIGURED", "SINGLE_TRUTH_READER_DISABLED", "AI_NOT_CONFIGURED"})
_UNUSABLE_READER_OUTPUT = frozenset({"AI_MALFORMED_OUTPUT", "BAD_REPLY", "AI_UNUSABLE_DATA",
                                     "AI_INCONSISTENT_DATA", "SINGLE_TRUTH_UNREADABLE",
                                     # Empty success is not an explicit no-signal
                                     # answer: provider-unread, never counted read.
                                     "AI_EMPTY_SUCCESS"})


def _missing_public_source(receipt):
    has_text = bool(receipt.raw_text)
    has_time = receipt.source_message_timestamp is not None
    if not has_text and not has_time:
        return "PUBLIC_TEXT_AND_TIME_MISSING"
    if not has_text:
        return "PUBLIC_TEXT_MISSING"
    if not has_time:
        return "PUBLISH_TIME_MISSING"
    return "SOURCE_RECORD_UNUSABLE"


async def execute_public_audit(batch_id, *, sessions=independent_write_session, read_source=read_public_channel,
                               extractor=_read_existing_extractor, provider=None,
                               _resume_claim_token=None):
    """Run one reserved job outside the request, with checkpoints that survive navigation.

    With ``_resume_claim_token`` this is the durable PARTIAL resume of the
    same batch: same owner, id, scope and staged sample, only the claimed
    job's due rows re-read with their remaining attempts. The source is
    never re-read and a settled row is never re-settled."""
    def progress(pages, observed):
        with sessions() as session:
            batch = _audit_batch(session, batch_id)
            _set_meta(batch, pages=pages, observed=observed)

    resume = _resume_claim_token is not None
    snapshot = None
    scope_complete = False
    classified = None
    def _enter():
        # Entry locks (batch, then retry job) may wait on a settlement
        # fence; that wait belongs off the event loop.
        classified = None
        scope_complete = False
        with sessions() as session:
            batch = session.scalar(select(HistoricalImportBatch).where(
                HistoricalImportBatch.id == batch_id, HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE).with_for_update())
            if batch is None:
                return None
            actor_id = batch.requested_by_user_id
            if resume:
                job = session.scalar(select(ChannelAuditRetryJob).where(
                    ChannelAuditRetryJob.batch_id == batch_id).with_for_update())
                if (job is None or job.status != "CLAIMED"
                        or job.claim_token != _resume_claim_token
                        or job.actor_id != actor_id
                        or _meta(batch).get("phase") not in ("FINISHED", "PROCESSING", "INTERRUPTED")):
                    return None
                scope_complete = bool(_meta(batch).get("scope_complete"))
                due_ids = [int(r) for r in (job.receipt_ids or [])]
                rows = {row.id: row for row in _receipt_rows(session, batch_id)}
                classified = []
                for receipt_id in due_ids:
                    row = rows.get(receipt_id)
                    if row is None:
                        continue
                    item = _saved_public_item(
                        row.source_message_id,
                        (row.metadata_json or {}).get("channel_audit_item"))
                    if (_retryable_unread(item)
                            and (item.get("ai_read_sends") or 0) < MAX_READER_SENDS_PER_POST):
                        classified.append((row.id, row.raw_text, None, item))
                _set_meta(batch, phase="PROCESSING")
            elif _meta(batch).get("phase") != "QUEUED":
                return None
            source = PublicChannelSource.from_input(_meta(batch)["link"])
            # The reservation is the promise: execute under its recorded
            # limits, never overwrite them with newer ones at read start. A
            # queued reservation without recorded limits predates recording
            # and was promised only the legacy declared window, so it is
            # capped there; stamping the executed limits and their source
            # makes the denominator basis announce what actually ran.
            limits, limits_source = execution_scope_limits(_meta(batch))
            if not resume:
                _set_meta(batch, phase="READING", **limits, scope_limits_source=limits_source)
        return actor_id, source, limits, classified, scope_complete
    # Deferrable-lane start, linearized: the grant is one atomic
    # decision under the governor lock, and the slot is held through
    # entry -- but a grant is not a start.  The source-reading worker
    # itself claims begin_start immediately before invoking
    # read_source, so a degradation flip anywhere between grant,
    # entry, the last check, and the worker's actual start defers
    # the read instead of letting it begin degraded.  While degraded
    # the audit waits in its background task: no entry write, no
    # source read, no reader attempt, budget untouched.
    _start_token = await _resource_governor.acquire_queued_start(Lane.AUDIT)

    def _release_start_lane():
        nonlocal _start_token
        if _start_token is not None:
            _resource_governor.release_start(_start_token)
            _start_token = None

    try:
        entered = await asyncio.to_thread(_enter)
        if entered is None:
            _release_start_lane()
            return
        actor_id, source, limits, classified, scope_complete = entered
        if not resume:
            while True:
                token = _start_token

                def _read_source_started():
                    # The worker claims the start instant itself,
                    # immediately before read_source: a flip between
                    # the grant/entry/last check and this thread's
                    # start defers the read, never begins it degraded.
                    if not _resource_governor.begin_start(token):
                        raise _AuditSourceStartDeferred
                    return read_source(
                        source, on_progress=progress, limits=limits)

                try:
                    snapshot = await asyncio.to_thread(_read_source_started)
                    break
                except _AuditSourceStartDeferred:
                    _release_start_lane()
                    _start_token = (
                        await _resource_governor.acquire_queued_start(
                            Lane.AUDIT))
        if not resume:
            def stage():
                # Staging 200 receipts is synchronous DB work; keep it off the
                # event loop so status polls answer during processing.
                with sessions() as session:
                    batch = _audit_batch(session, batch_id)
                    if snapshot.source != source:
                        raise ValueError("Public audit source identity changed")
                    dates = [row.published_at for row in snapshot.posts if row.published_at]
                    _set_meta(batch, phase="PROCESSING" if snapshot.posts else "SOURCE_INCOMPLETE",
                              scope_complete=snapshot.scope_complete if snapshot.posts else False,
                              failure=snapshot.failure or (None if snapshot.posts else "SOURCE_NO_VISIBLE_POSTS"),
                              pages=snapshot.pages_read, observed=len(snapshot.posts), observed_at=_iso(snapshot.read_at),
                              scope_start=_iso(min(dates)) if dates else None, scope_end=_iso(max(dates)) if dates else None,
                              limit_reached=snapshot.limit_reached)
                    if not snapshot.posts:
                        return False
                    HistoricalWebIntakeService().stage_public_audit_snapshot(session, batch=batch, snapshot=snapshot)
                    return True
            if not await asyncio.to_thread(stage):
                _release_start_lane()
                return
            # The declared budget buys processing, not queueing: it starts when
            # the sample is staged, after source reading, never at reservation.

            def classify_all():
                # Synchronous classification for the whole sample off the event
                # loop, oldest first so window-finished signals are read before
                # recent posts can starve them (receipt 838 processed newest
                # first and ran out of budget on follow-ups).
                with sessions() as session:
                    rows = _receipt_rows(session, batch_id)
                    rows.sort(key=lambda r: (_utc(r.source_message_timestamp) if r.source_message_timestamp
                                             else _utc(snapshot.read_at), r.id))
                    return [(row.id, row.raw_text, _initial_item(row, now=snapshot.read_at), None) for row in rows]

            classified = await asyncio.to_thread(classify_all)
            scope_complete = bool(snapshot.scope_complete)
        _release_start_lane()
        # The declared budget buys processing, not queueing (initial run
        # and resume alike): lane waiting stands outside it, while
        # Retry-After waiting is scheduling inside it, as before.
        budget = _AuditProcessingBudget(_JOB_TIME_BUDGET)
        global _AUDIT_PROBE_LOCK, _AUDIT_PROBE_NEEDED, _AUDIT_PROBE_LOOP
        loop = asyncio.get_running_loop()
        if _AUDIT_PROBE_LOCK is None or _AUDIT_PROBE_LOOP is not loop:
            _AUDIT_PROBE_LOCK = asyncio.Lock()
            _AUDIT_PROBE_LOOP = loop
            if _AUDIT_PAUSE_UNTIL is None or _now() >= _AUDIT_PAUSE_UNTIL:
                _AUDIT_PROBE_NEEDED = False
        if _AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL:
            _AUDIT_PROBE_NEEDED = True
        probe_lock = _AUDIT_PROBE_LOCK
        state = {"block": None, "disabled": False, "workers": _AUDIT_READER_WORKERS}
        def _owner_paused():
            # No cache: a pause committed before the next send
            # authorization is seen by that authorization.
            with sessions() as _session:
                return channel_audit_globally_paused(_session)
        def _persist_attempt(receipt_id, sends):
            with sessions() as _session:
                if resume:
                    # Row lock is the fence: a takeover UPDATE waits for
                    # this attempt stamp to commit, then sees its count.
                    _job = _session.scalar(select(ChannelAuditRetryJob).where(
                        ChannelAuditRetryJob.batch_id == batch_id).with_for_update())
                    if _job is None or _job.claim_token != _resume_claim_token:
                        raise _AuditClaimLost
                if channel_audit_globally_paused(_session):
                    # Pause committed while waiting on the fence is seen
                    # before this attempt is authorized; nothing burns.
                    raise _AuditOwnerPause
                _receipt = _session.get(HistoricalForwardReceipt, receipt_id)
                if _receipt is None:
                    return
                _item = dict((_receipt.metadata_json or {}).get("channel_audit_item") or {})
                if not _item:
                    _item = _report_item(_receipt.source_message_id,
                                         AuditItemState.PENDING, "WAITING")
                _item["ai_read_sends"] = sends
                _item["core_requests"] = sends
                _item["provider_calls"] = None
                _item["provider_calls_source"] = "unknown"
                _item["provider_usage"] = {
                    "provider_calls": None, "prompt_tokens": None,
                    "completion_tokens": None, "total_tokens": None,
                    "cost": None, "currency": None, "usage_complete": False,
                    "cost_complete": False, "measured_sends": sends,
                    "unavailable_reason": "SEND_OUTCOME_UNKNOWN"}
                _receipt.metadata_json = {
                    **(_receipt.metadata_json or {}), "channel_audit_item": _item}

        async def settle(receipt_id, row, record, detail, ai_read_sends=None, provider_calls=None,
                         budget=None):
            # Hand off to the single settlement writer and return: this
            # reader lane moves to the next post while price/replay waits.
            # The measured provider usage of this post's sends (prior +
            # new on resume) is settled with the item, never dropped.
            if budget is not None:
                provider_calls, usage = _cumulative_measurement(budget, record)
                if usage is not None:
                    record = {**(record or {}), "provider_usage": usage}
            await settlement_queue.submit((receipt_id, row, record, detail, ai_read_sends, _now(), provider_calls))

        async def _settle_one(job):
            receipt_id, row, record, detail, ai_read_sends, enqueued_at, provider_calls = job
            def write():
                _AUDIT_DEADLINE.set(budget.deadline())
                with sessions() as session:
                    batch = _audit_batch(session, batch_id)
                    if _meta(batch).get("phase") in _TERMINAL:
                        return  # sealed receipt: no worker writes past it
                    if resume:
                        _job = session.scalar(select(ChannelAuditRetryJob).where(
                            ChannelAuditRetryJob.batch_id == batch_id).with_for_update())
                        if _job is None or _job.claim_token != _resume_claim_token:
                            return  # lease taken over: old writer writes nothing
                    receipt = session.get(HistoricalForwardReceipt, receipt_id)
                    if row:
                        state_, reason, *rest = row
                        classification = rest[0] if rest else {}
                        item = _report_item(receipt.source_message_id, state_, reason,
                                            classification=classification.get("kind"),
                                            risk=classification.get("risk"),
                                            claimed_target_index=classification.get("claimed_target_index"))
                    elif enqueued_at >= budget.deadline():
                        # Read finished after the budget: no late simulation.
                        # A reading queued before the deadline replays even
                        # if the writer reaches it after (price wait is
                        # separated from reader progress, plan 3.4 v2).
                        item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET")
                    else:
                        try:
                            with session.begin_nested():
                                item = _replay_existing_engines(session, batch=batch, receipt=receipt, record=record, provider=provider, deadline=budget.deadline())
                        except Exception as exc:
                            _LOG.warning("Channel audit replay failed: batch=%s exception=%s", batch_id, type(exc).__name__)
                            reason = "AUDIT_TIME_BUDGET" if enqueued_at >= budget.deadline() else "CORE_REPLAY_UNAVAILABLE"
                            item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, reason)
                    if enqueued_at >= budget.deadline() and item.get("reason") == "REPLAY_NOT_FULLY_RESOLVED":
                        item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET")
                    if item["reason"] == "TEXT_OR_TIMESTAMP_UNAVAILABLE":
                        item["audit_detail"] = _missing_public_source(receipt)
                    elif row and detail:
                        item["audit_detail"] = detail
                    if ai_read_sends is not None:
                        item["ai_read_sends"] = ai_read_sends
                        item["core_requests"] = ai_read_sends
                        # Explicit null = provider calls unknown (not
                        # measured), kept distinct from the Core counter.
                        item["provider_calls"] = provider_calls
                        item["provider_calls_source"] = (
                            "no_core_request" if not ai_read_sends
                            else "measured" if provider_calls is not None
                            else "unknown")
                    if isinstance(record, dict) and isinstance(record.get("provider_usage"), dict):
                        item["provider_usage"] = record["provider_usage"]
                    if isinstance(record, dict):
                        if record.get("partial_reasons"):
                            item["partial_reasons"] = list(record["partial_reasons"])
                        route = record.get("reader_route") or (record.get("model_info") or {}).get("route")
                        if route:
                            item["reader_route"] = str(route)[:120]
                        # Partial readings persist end to end (plan 3.4 v2):
                        # the full reader record and its fields (priceless
                        # target kept as explicit null, never renumbered)
                        # are saved on the receipt/item on EVERY settlement
                        # path, not only inside replay, so a fresh DB read
                        # after FINISHED still holds what was read.
                        # Both reader modes persist the same way: Single
                        # Truth writes record["reading"], AI-first writes
                        # record["final_reading"] (targets as dicts).
                        reading = record.get("reading") or record.get("final_reading")
                        if isinstance(reading, dict):
                            _targets = reading.get("targets")
                            if isinstance(_targets, list):
                                _prices = [(t.get("price") if isinstance(t, dict) else t)
                                           for t in _targets]
                                reading = {**reading, "targets": _prices}
                            item["reading"] = reading
                            for field in ("asset", "side", "entry", "stop_loss", "targets", "market"):
                                if field in reading:
                                    item.setdefault(field, reading[field])
                    item.setdefault("published_at", _iso(receipt.source_message_timestamp))
                    link = _meta(batch).get("link")
                    if link and receipt.source_message_id is not None:
                        item.setdefault("source_uri", f"{link}/{receipt.source_message_id}")
                    _meta_out = {**(receipt.metadata_json or {}), "channel_audit_item": item}
                    if isinstance(record, dict) and record:
                        _meta_out["ai_routing"] = record
                    receipt.metadata_json = _meta_out
            # Shield + wait through cancellation: the settlement thread is
            # resolved before the writer (and the seal) can proceed.
            budget.active_begin()
            try:
                task = asyncio.ensure_future(asyncio.to_thread(write))
                cancelled = False
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        cancelled = True
                if cancelled:
                    raise asyncio.CancelledError
            finally:
                budget.active_end()

        settlement_queue = _SettlementQueue(_settle_one, maxsize=_AUDIT_READER_WORKERS * 2).start()

        queue: asyncio.Queue = asyncio.Queue()
        for receipt_id, raw_text, already, prior_item in classified:
            prior_sends = (prior_item or {}).get("ai_read_sends") or 0
            # A resume spends only the post's remaining attempts and never
            # requeues inside the round: attempts=1 closes the in-run retry.
            queue.put_nowait((receipt_id, raw_text, already, 1 if resume else 0,
                                  {"sends": prior_sends, "core_requests": prior_sends,
                                   "retries": 0, "prior_sends": prior_sends,
                                   "prior_item": prior_item,
                                   "receipt_id": receipt_id,
                                   # One Core send per due row per resume
                                   # round, transport/feedback retries
                                   # included, in both reader modes.
                                   "send_cap": prior_sends + 1 if resume else None}))

        async def worker():
            global _AUDIT_PROBE_NEEDED, _AUDIT_PROBE_GENERATION
            global _AUDIT_PAUSE_UNTIL
            while True:
                try:
                    receipt_id, raw_text, already, attempts, attempt_budget = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    if already:
                        await settle(receipt_id, already, None, None, ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                        continue
                    if budget.expired():
                        await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                     ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                        continue
                    while _AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL:
                        # Retry-After is the provider's quota boundary, not
                        # a suggestion: never request before it, even when
                        # it outlasts this job's budget (then budget row).
                        # Loop: a later 429 may extend the pause mid-sleep.
                        wait = min((_AUDIT_PAUSE_UNTIL - _now()).total_seconds(),
                                   max(0.0, (budget.deadline() - _now()).total_seconds()))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        if budget.expired():
                            break
                    if budget.expired():
                        await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                     ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                        continue
                    if state["block"]:
                        # AI alone reads (2026-12-22): with the reader
                        # unavailable no post -- percent plan included --
                        # is read locally; it stays provider-unread in
                        # the split denominator (stage 7), never settled
                        # as if its levels had been examined.
                        detail = ("READ_SKIPPED_REQUEST_LIMIT" if state["block"] == "EXTRACTION_RATE_LIMITED"
                                  else "READ_SKIPPED_UNAVAILABLE")
                        await settle(receipt_id, (AuditItemState.NON_AUDITABLE, state["block"]), None, detail,
                                     ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                        continue
                    probe_held = False
                    probe_generation = _AUDIT_PROBE_GENERATION
                    if _AUDIT_PROBE_NEEDED:
                        await probe_lock.acquire()
                        if _AUDIT_PROBE_NEEDED:
                            probe_held = True
                            probe_generation = _AUDIT_PROBE_GENERATION
                        else:
                            # Probe succeeded while waiting: bounded
                            # parallelism resumes, no serial tail.
                            probe_lock.release()
                    try:
                      # The governor's queued audit lane is the binding
                      # reader cap (3) across every audit job in this
                      # process; workers beyond it queue FIFO, and the
                      # lane waits out live degradation instead of
                      # burning a reader attempt.  The wait stands
                      # outside the processing budget (no timeout): a
                      # queued or paused row is never settled as
                      # AUDIT_TIME_BUDGET and consumes no resume round
                      # for waiting; it reads when the lane grants.
                      lane_token = (
                          await _resource_governor.acquire_queued_start(
                              Lane.AUDIT,
                              on_wait_begin=budget.wait_begin,
                              on_wait_end=budget.wait_end))
                      budget.active_begin()
                      try:
                        # Last gate: pause/deadline rechecked after waiting,
                        # immediately before the provider request.
                        if budget.expired() or (_AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL):
                            queue.put_nowait((receipt_id, raw_text, already, attempts, attempt_budget))
                            continue
                        if not _resource_governor.begin_start(lane_token):
                            # Degradation flipped between grant and
                            # this worker's start: requeue unread,
                            # no attempt burned, wait stands outside
                            # the budget on the next grant.
                            queue.put_nowait((receipt_id, raw_text, already, attempts, attempt_budget))
                            continue
                        token = _AUDIT_DEADLINE.set(budget.deadline())
                        attempt_token = _AUDIT_ATTEMPTS.set(attempt_budget)
                        probe_token = _AUDIT_PROBE_HOLDER.set(_AUDIT_PROBE_GENERATION if probe_held else False)
                        pause_token = _AUDIT_OWNER_PAUSED.set(_owner_paused)
                        persist_token = _AUDIT_ATTEMPT_PERSIST.set(_persist_attempt)
                        try:
                            decision, record = await extractor(raw_text, actor_id)
                        except _AuditBudgetExceeded:
                            await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                         ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                            continue
                        except _AuditAttemptsExhausted:
                            _detail = ("RESUME_SEND_LIMIT"
                                       if attempt_budget.get("send_cap")
                                       and attempt_budget.get("sends", 0) < MAX_READER_SENDS_PER_POST
                                       else "READER_ATTEMPTS_EXHAUSTED")
                            await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "EXTRACTION_UNAVAILABLE"),
                                         None, _detail,
                                         ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                            continue
                        except _AuditOwnerPause:
                            # Paused after admission: settle unread with
                            # sends untouched; finish reschedules the job.
                            await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "EXTRACTION_UNAVAILABLE"),
                                         None, "OWNER_PAUSED",
                                         ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                            continue
                        except _AuditClaimLost:
                            # Newer worker owns this row; write nothing.
                            _LOG.info("Channel audit claim lost; old worker "
                                      "skips receipt_id=%s", receipt_id)
                            continue
                        except _AuditQuotaPause:
                            queue.put_nowait((receipt_id, raw_text, already, attempts, attempt_budget))
                            continue
                        finally:
                            _AUDIT_PROBE_HOLDER.reset(probe_token)
                            _AUDIT_ATTEMPTS.reset(attempt_token)
                            _AUDIT_DEADLINE.reset(token)
                            _AUDIT_OWNER_PAUSED.reset(pause_token)
                            _AUDIT_ATTEMPT_PERSIST.reset(persist_token)
                      finally:
                          budget.active_end()
                          _resource_governor.release_start(lane_token)
                    finally:
                        if probe_held:
                            probe_lock.release()
                    code = getattr(decision, "failure_class", None)
                    if (((getattr(decision, "outcome", None) == AI_PARSED and record
                            and not record.get("needs_review"))
                            or (getattr(decision, "outcome", None) == NON_SIGNAL
                                and getattr(decision, "failure_class", None) in ("AI_NO_SIGNAL", "AI_NON_TRADE_ANALYSIS")))
                            and probe_held and probe_generation == _AUDIT_PROBE_GENERATION):
                        # Only a usable provider reply proves the quota
                        # boundary passed; provider failure keeps probing.
                        _AUDIT_PROBE_NEEDED = False
                    outcome = getattr(decision, "outcome", None)
                    if code == "AI_PROVIDER_RATE_LIMITED":
                        hint = getattr(decision, "retry_after_seconds", None) or 45.0
                        candidate = _now() + timedelta(seconds=float(hint))
                        if _AUDIT_PAUSE_UNTIL is None or candidate > _AUDIT_PAUSE_UNTIL:
                            _AUDIT_PAUSE_UNTIL = candidate
                        _AUDIT_PROBE_NEEDED = True
                        _AUDIT_PROBE_GENERATION += 1
                    if code == "AI_PROVIDER_RATE_LIMITED" and attempts < 1:
                        # Honest pause, not sample execution: wait out the
                        # provider hint (capped), halve concurrency, retry
                        # this post once; the rest of the sample survives.
                        # No lane retires: retiring every lane on repeated
                        # 429s would strand the requeued row pending in a
                        # FINISHED receipt. The shared pause serializes
                        # resumption; workers wait it out at the gate.
                        queue.put_nowait((receipt_id, raw_text, already, attempts + 1, attempt_budget))
                        continue
                    row = None
                    detail = None
                    if code == "AI_PROVIDER_RATE_LIMITED":
                        detail = "READER_REQUEST_LIMIT"
                        row = AuditItemState.NON_AUDITABLE, "EXTRACTION_RATE_LIMITED"
                    elif decision is None or code in _READER_STOP_CODES:
                        state["block"] = "EXTRACTION_UNAVAILABLE"
                        state["disabled"] = code == "SINGLE_TRUTH_READER_DISABLED"
                        detail = "READER_NOT_AVAILABLE"
                    # Plan 3.4 v2: a partial reading (missing/conflicting
                    # direction, missing asset, priceless target, kind/plan
                    # conflict) stays IN the denominator with its named
                    # reason and is never simulated or guessed. Only a
                    # proven out-of-scope kind with no plan is excluded.
                    _partial = []
                    if isinstance(record, dict):
                        _partial = list(record.get("partial_reasons") or [])
                    _data = getattr(decision, "data", None) or {}
                    if isinstance(_data, dict):
                        for _r in _data.get("partial_reasons") or []:
                            if _r not in _partial:
                                _partial.append(_r)
                        if _partial and isinstance(record, dict) and not record.get("partial_reasons"):
                            record["partial_reasons"] = _partial
                    if row is None and isinstance(record, dict) and record.get("excluded_reason"):
                        row = AuditItemState.EXCLUDED, record["excluded_reason"]
                        detail = None
                    elif row is None and _partial:
                        row = AuditItemState.NON_AUDITABLE, str(_partial[0]).upper()
                        detail = None
                    if row is None and (outcome != AI_PARSED or not record or record.get("needs_review")):
                        if classify_message(raw_text).get("percent_target_ambiguous"):
                            row = AuditItemState.NON_AUDITABLE, "PERCENT_TARGET_AMBIGUOUS"
                            detail = None
                        elif not state["block"] and _percent_ai_plan_proven(record, raw_text):
                            row = None  # AI read this plan; percent proven in replay
                        elif state["block"]:
                            row = AuditItemState.NON_AUDITABLE, state["block"]
                        elif code in _UNUSABLE_READER_OUTPUT:
                            row = AuditItemState.NON_AUDITABLE, "EXTRACTION_UNAVAILABLE"
                            detail = "READER_OUTPUT_UNUSABLE"
                        elif outcome == PROVIDER_FAILURE:
                            row = AuditItemState.NON_AUDITABLE, "EXTRACTION_UNAVAILABLE"
                            detail = "READER_TIMED_OUT" if code == "AI_DEADLINE" else "READER_NOT_COMPLETED"
                        else:
                            row = AuditItemState.NON_AUDITABLE, "STANDALONE_LEVELS_NOT_PROVEN"
                            detail = ("READER_NO_STANDALONE_PLAN" if outcome == NON_SIGNAL and code == "AI_NO_SIGNAL"
                                      else "READER_TERMS_NOT_VERIFIED")
                    if row is None and budget.expired():
                        # Budget covers reading + retry (lane waiting
                        # stands outside it): a late reader return
                        # never starts a late simulation.
                        row = AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"
                        record = None
                    await settle(receipt_id, row, record, detail, ai_read_sends=attempt_budget.get("sends", 0), budget=attempt_budget)
                finally:
                    queue.task_done()

        workers = [asyncio.create_task(worker()) for _ in range(_AUDIT_READER_WORKERS)]
        try:
            await asyncio.gather(*workers)
            # Seal only after the single writer drained every settlement:
            # no write lands after the receipt closes.
            await settlement_queue.close()
        except BaseException:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            settlement_queue.cancel()
            raise

        def finish():
            with sessions() as session:
                batch = _audit_batch(session, batch_id)
                if resume:
                    _job = session.scalar(select(ChannelAuditRetryJob).where(
                        ChannelAuditRetryJob.batch_id == batch_id).with_for_update())
                    if _job is None or _job.claim_token != _resume_claim_token:
                        return  # claim lost: old worker writes nothing
                _link_updates_and_claims(session, batch_id)
                # Stage 7 + durable resume: provider-unread posts with
                # attempts left get a persisted work record due after the
                # provider Retry-After boundary (never described as
                # scheduled without it); exhausted unread posts end
                # STALLED with the named reason on the same record.
                receipt = HistoricalForwardReceipt
                rows = [(rid, _saved_public_item(mid, saved)) for rid, mid, saved in session.execute(
                    select(receipt.id, receipt.source_message_id,
                           receipt.metadata_json["channel_audit_item"])
                    .where(receipt.batch_id == batch_id))]
                unread = [(rid, item) for rid, item in rows
                          if item.get("state") == "NON_AUDITABLE"
                          and item.get("reason") in _PROVIDER_UNREAD_REASONS]
                remaining = [rid for rid, item in unread
                             if _retryable_unread(item)
                             and (item.get("ai_read_sends") or 0) < MAX_READER_SENDS_PER_POST]
                job = _retry_job_for(session, batch_id)
                if resume and (job is None or job.claim_token != _resume_claim_token):
                    return  # claim lost to a newer worker; it owns settlement
                now = _now()
                scheduled = bool(remaining) and scope_complete
                if scheduled:
                    due = max(now + timedelta(seconds=60),
                              _AUDIT_PAUSE_UNTIL or now)
                    if job is None:
                        job = ChannelAuditRetryJob(batch_id=batch_id, actor_id=actor_id)
                        session.add(job)
                    job.actor_id = actor_id
                    job.status = "SCHEDULED"
                    job.receipt_ids = remaining
                    job.next_attempt_at = due
                    job.lease_until = None
                    job.claim_token = None
                    job.last_reason = unread[0][1].get("reason")
                    job.updated_at = now
                elif unread and scope_complete:
                    if job is None:
                        job = ChannelAuditRetryJob(batch_id=batch_id, actor_id=actor_id)
                        session.add(job)
                    job.actor_id = actor_id
                    job.status = "EXHAUSTED"
                    job.receipt_ids = [rid for rid, _item in unread]
                    job.next_attempt_at = now
                    job.lease_until = None
                    job.claim_token = None
                    job.last_reason = (
                        "READER_ATTEMPTS_EXHAUSTED"
                        if any(_retryable_unread(item) for _rid, item in unread)
                        else str(unread[0][1].get("reason") or "READER_ATTEMPTS_EXHAUSTED"))
                    job.updated_at = now
                elif job is not None:
                    job.status = "DONE" if not unread else "EXHAUSTED"
                    job.receipt_ids = [rid for rid, _item in unread]
                    job.lease_until = None
                    job.claim_token = None
                    job.last_reason = None if not unread else "SCOPE_INCOMPLETE"
                    job.updated_at = now
                _set_meta(batch, phase="FINISHED" if scope_complete else "SOURCE_INCOMPLETE",
                          retry_available=scheduled,
                          provider_unread=len(unread))
        await asyncio.to_thread(finish)
    except Exception as exc:
        _release_start_lane()
        _LOG.warning("Channel audit interrupted: batch=%s exception=%s", batch_id, type(exc).__name__)

        def _mark_interrupted():
            # The fence wait belongs off the event loop, like every other
            # claim-fence wait in this path.
            with sessions() as session:
                batch = _audit_batch(session, batch_id)
                if batch:
                    if resume:
                        _job = session.scalar(select(ChannelAuditRetryJob).where(
                            ChannelAuditRetryJob.batch_id == batch_id).with_for_update())
                        if _job is None or _job.claim_token != _resume_claim_token:
                            return  # takeover owns the batch; old worker marks nothing
                    _settle_interrupted(session, batch_id)
                    _set_meta(batch, phase="INTERRUPTED", failure="CORE_AUDIT_INTERRUPTED")

        await asyncio.to_thread(_mark_interrupted)
    except BaseException:
        # Cancellation before the processing section: the start slot
        # must not leak; the batch state is the caller's to settle.
        _release_start_lane()
        raise


_RETRY_LEASE = _JOB_TIME_BUDGET
_MAX_RESUME_ROUNDS = 10


def claim_due_audit_retry(sessions, *, batch_id, now=None):
    """Atomically claim one due PARTIAL resume; exactly one worker wins.

    A single conditional UPDATE is the claim: SCHEDULED and due, or CLAIMED
    with an expired lease (a crashed worker's job survives restart). Before
    the due time, or while another lease is live, no claim is granted."""
    now = _utc(now) if now is not None else _now()
    token = uuid.uuid4().hex
    with sessions() as session:
        # Admission is one atomic decision: the same capacity lock the
        # reservation path takes (PostgreSQL), then pause/capacity, then
        # the conditional claim — no slot can be taken between check and
        # claim by a new reservation or another resume.
        if session.get_bind().dialect.name == "postgresql":
            try:
                _lock_public_audit_capacity(session)
            except ChannelAuditBusy:
                return None  # another admission holds the lock; retry later
        job = _retry_job_for(session, batch_id)
        if job is None:
            return None
        due_or_expired = (
            (job.status == "SCHEDULED" and _utc(job.next_attempt_at) <= now)
            or (job.status == "CLAIMED" and job.lease_until is not None
                and _utc(job.lease_until) <= now))
        if due_or_expired and _resume_deferred(session, job, now):
            return None
        if job.rounds >= _MAX_RESUME_ROUNDS and job.status in ("SCHEDULED", "CLAIMED"):
            session.execute(update(ChannelAuditRetryJob).where(
                ChannelAuditRetryJob.batch_id == batch_id,
                ChannelAuditRetryJob.status.in_(("SCHEDULED", "CLAIMED")),
            ).values(status="EXHAUSTED", lease_until=None, claim_token=None,
                     last_reason="RESUME_ROUNDS_EXHAUSTED", updated_at=now)
                     .execution_options(synchronize_session=False))
            return None
        result = session.execute(update(ChannelAuditRetryJob).where(
            ChannelAuditRetryJob.batch_id == batch_id,
            or_((ChannelAuditRetryJob.status == "SCHEDULED")
                & (ChannelAuditRetryJob.next_attempt_at <= now),
                (ChannelAuditRetryJob.status == "CLAIMED")
                & (ChannelAuditRetryJob.lease_until.is_not(None))
                & (ChannelAuditRetryJob.lease_until <= now)),
        ).values(status="CLAIMED", lease_until=now + _RETRY_LEASE,
                 claim_token=token, rounds=ChannelAuditRetryJob.rounds + 1,
                 updated_at=now).execution_options(synchronize_session=False))
        if not result.rowcount:
            return None
        return {"batch_id": batch_id, "claim_token": token,
                "actor_id": job.actor_id, "lease_until": now + _RETRY_LEASE}


def _resume_deferred(session, job, now):
    """Owner pause / provider pause / 3.3 active limits, before any send."""
    if channel_audit_globally_paused(session):
        return True
    if _resource_governor.live_degraded:
        return True
    if _AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL and now <= _now():
        return True
    query, _phase = _unreleased_audits(HistoricalImportBatch.id,
                                       HistoricalImportBatch.requested_by_user_id)
    active_rows = [(bid, actor) for bid, actor in session.execute(query)
                   if bid != job.batch_id]
    active = [actor for _bid, actor in active_rows]
    active_batches = {bid for bid, _actor in active_rows}
    for other_batch, other_actor, lease_until in session.execute(select(
            ChannelAuditRetryJob.batch_id, ChannelAuditRetryJob.actor_id,
            ChannelAuditRetryJob.lease_until).where(
            ChannelAuditRetryJob.status == "CLAIMED")):
        if (other_batch != job.batch_id and other_batch not in active_batches
                and lease_until is not None and _utc(lease_until) > now):
            active.append(other_actor)
    return (active.count(job.actor_id) >= MAX_ACTIVE_AUDITS_PER_ACTOR
            or len(active) >= MAX_ACTIVE_AUDITS_GLOBAL)


async def resume_due_audit_retries(*, sessions=independent_write_session,
                                   extractor=_read_existing_extractor,
                                   provider=None, now=None):
    """Run every due PARTIAL resume once; returns how many ran.

    Pause/restriction and the 3.3 active limits are checked before the
    claim, so a deferred job stays SCHEDULED with its due time intact and
    no send is spent. Each claimed job resumes its own batch only."""
    now = _utc(now) if now is not None else _now()
    def _candidates():
        with sessions() as session:
            return list(session.scalars(select(ChannelAuditRetryJob.batch_id).where(
                or_((ChannelAuditRetryJob.status == "SCHEDULED")
                    & (ChannelAuditRetryJob.next_attempt_at <= now),
                    (ChannelAuditRetryJob.status == "CLAIMED")
                    & (ChannelAuditRetryJob.lease_until.is_not(None))
                    & (ChannelAuditRetryJob.lease_until <= now)),
            ).order_by(ChannelAuditRetryJob.next_attempt_at, ChannelAuditRetryJob.batch_id)))
    candidates = await asyncio.to_thread(_candidates)
    ran = 0
    for batch_id in candidates:
        def _deferred(batch_id=batch_id):
            with sessions() as session:
                job = _retry_job_for(session, batch_id)
                return job is None or _resume_deferred(session, job, now)
        if await asyncio.to_thread(_deferred):
            continue
        # The claim UPDATE may wait on a settlement-held job row; that
        # wait (advisory lock held) must not stall the event loop.
        claim = await asyncio.to_thread(
            claim_due_audit_retry, sessions, batch_id=batch_id, now=now)
        if claim is None:
            continue
        await execute_public_audit(
            batch_id, sessions=sessions, extractor=extractor, provider=provider,
            _resume_claim_token=claim["claim_token"])
        ran += 1
    return ran


async def audit_retry_loop(interval_seconds=30):
    """Core consumer: due PARTIAL resumes run without any user action."""
    while True:
        try:
            await resume_due_audit_retries()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOG.warning("Channel audit retry sweep failed: exception=%s",
                         type(exc).__name__)
        await asyncio.sleep(interval_seconds)


def _forward_query(actor_id):
    return select(HistoricalForwardReceipt).join(HistoricalImportBatch, HistoricalImportBatch.id == HistoricalForwardReceipt.batch_id).where(
        HistoricalImportBatch.source_kind == "TELEGRAM_FORWARD", HistoricalImportBatch.requested_by_user_id == actor_id,
        HistoricalForwardReceipt.forwarding_user_id == actor_id, HistoricalForwardReceipt.source_origin_type == "CHANNEL",
        HistoricalForwardReceipt.source_chat_id.is_not(None), HistoricalForwardReceipt.source_message_id.is_not(None),
        HistoricalForwardReceipt.source_message_timestamp.is_not(None),
    )


def list_owned_audit_forwards(session, *, actor_id):
    return [{"id": row.id, "published_at": _iso(row.source_message_timestamp)} for row in session.scalars(
        _forward_query(actor_id).order_by(HistoricalForwardReceipt.id.desc()).limit(20))]


def read_owned_forward_audit(session, *, actor_id, receipt_id):
    receipt = session.scalar(_forward_query(actor_id).where(HistoricalForwardReceipt.id == receipt_id))
    if receipt is None:
        raise ChannelAuditNotFound("CHANNEL_AUDIT_FORWARD_NOT_FOUND")
    # Only a run that traces directly to the selected, owned Telegram receipt may be reused.
    run = None
    if receipt.evidence_id:
        run = session.scalar(select(HistoricalReplayRun).join(HistoricalSignalMaterialization,
            HistoricalSignalMaterialization.id == HistoricalReplayRun.materialization_id).join(HistoricalMessageRevision,
            HistoricalMessageRevision.id == HistoricalSignalMaterialization.revision_id).where(
                HistoricalMessageRevision.receipt_id == receipt.id, HistoricalMessageRevision.evidence_id == receipt.evidence_id,
            ).order_by(HistoricalReplayRun.id.desc()).limit(1))
    row = _from_replay(receipt.source_message_id, run)
    return {"kind": "PROVEN_TELEGRAM_FORWARD", "published_at": _iso(receipt.source_message_timestamp),
            "scope_start": _iso(run.window_start) if run else None, "scope_end": _iso(run.window_end) if run else None,
            "report": _summarize([row], scope_complete=True),
            "price_sources": [row["price_source"]] if row["price_source"] else []}
