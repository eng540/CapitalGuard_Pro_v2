"""Actor-scoped audit orchestration over historical intake, AI reading and G6."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import logging
import os
import re

from sqlalchemy import String, literal_column, or_, select, text
from sqlalchemy.orm.attributes import flag_modified

from capitalguard.infrastructure.db.models import (
    HistoricalForwardReceipt, HistoricalImportBatch, HistoricalMessageRevision,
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


async def _guard_attempt():
    """Checked before every Core reader request, Core retries included.

    This counts requests Core sends to the reader service only. One such
    request may fan out into several provider attempts inside ai-service
    (route walk / retries), which Core does not observe, so this counter
    must never be published as provider calls.
    """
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
    attempts = _AUDIT_ATTEMPTS.get()
    if attempts is not None:
        if attempts.get("sends", 0) >= MAX_READER_SENDS_PER_POST:
            raise _AuditAttemptsExhausted
        attempts["sends"] = attempts.get("sends", 0) + 1
        # Separate name for the same measured unit: Core requests. Actual
        # provider calls are only ever taken from a measurement returned
        # with the reading (see _measured_provider_calls); absent that
        # measurement they stay unknown, never equal to this counter.
        attempts["core_requests"] = attempts["sends"]
_AUDIT_GATES: dict = {}


def _audit_gate():
    loop = asyncio.get_running_loop()
    gate = _AUDIT_GATES.get(loop)
    if gate is None:
        _AUDIT_GATES.clear()
        gate = _AUDIT_GATES[loop] = asyncio.Semaphore(_AUDIT_READER_WORKERS)
    return gate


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
        query.order_by(HistoricalImportBatch.created_at).limit(MAX_ACTIVE_AUDITS_GLOBAL)))
    active_actors = [row[0] for row in active_rows]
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


def _public_sample_report(items, meta):
    return _summarize(items, scope_complete=meta.get("phase") == "FINISHED" and bool(meta.get("scope_complete")),
                      phase=meta.get("phase"),
                      retry_available=bool(meta.get("retry_available")))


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
        report = _public_sample_report(items, meta) if items and phase not in {"QUEUED", "READING"} else None
        summaries.append({"id": batch.id, "link": meta.get("link"), "phase": phase,
                          "observed_at": meta.get("observed_at"),
                          "coverage_denominator": report["coverage_denominator"] if report else None,
                          "coverage": report["coverage"] if report else None})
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
    usage = [item["provider_usage"] for item in items if isinstance(item.get("provider_usage"), dict)]
    # Tokens/cost are measured only when every sent post carries usage;
    # a subset sum would understate the cost, so it stays unknown.
    sent_posts = sum(1 for value in sends if value > 0)
    usage_complete = bool(usage) and len(usage) >= sent_posts
    tokens = (sum(u.get("total_tokens") or 0 for u in usage)
              if usage_complete and all(isinstance(u.get("total_tokens"), int) for u in usage) else None)
    cost = (sum(u.get("cost") or 0 for u in usage)
            if usage_complete and all(isinstance(u.get("cost"), (int, float)) for u in usage) else None)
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
            "report": _public_sample_report(items, meta),
            "ai_cost": _ai_cost(items, meta),
            # Declared queue: position among active audits and the limits
            # that bound it; provider wait is named, never silent.
            "queue": {"phase": phase,
                      "active_global_limit": MAX_ACTIVE_AUDITS_GLOBAL,
                      "active_per_actor_limit": MAX_ACTIVE_AUDITS_PER_ACTOR,
                      "max_per_actor_per_day": MAX_AUDITS_PER_ACTOR_PER_DAY,
                      "cooldown_minutes": AUDIT_COOLDOWN_MINUTES,
                      "provider_wait_until": _iso(_AUDIT_PAUSE_UNTIL) if _AUDIT_PAUSE_UNTIL else None,
                      "retry_available": bool(meta.get("retry_available")),
                      "retry_after_seconds": meta.get("retry_after_seconds")},
            "price_sources": list({(entry["name"], entry["status"], entry["as_of"]): entry
                                   for item in items if (entry := item.get("price_source"))}.values()),
            "items": [{**item, "reason": "REPLAY_MEASURED"} if item["state"] == "FULL_REPLAY" else item for item in items]}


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
            return await inner(text, feedback)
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
        return await http_call(text)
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
        if not (receipt.metadata_json or {}).get("channel_audit_item"):
            receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": _report_item(
                receipt.source_message_id, AuditItemState.NON_AUDITABLE, "AUDIT_INTERRUPTED",
                published_at=_iso(receipt.source_message_timestamp))}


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
            and str(getattr(event, "event_type", ""))[2:].isdigit()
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
                               extractor=_read_existing_extractor, provider=None):
    """Run one reserved job outside the request, with checkpoints that survive navigation."""
    def progress(pages, observed):
        with sessions() as session:
            batch = _audit_batch(session, batch_id)
            _set_meta(batch, pages=pages, observed=observed)

    try:
        with sessions() as session:
            batch = session.scalar(select(HistoricalImportBatch).where(
                HistoricalImportBatch.id == batch_id, HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE).with_for_update())
            if batch is None or _meta(batch).get("phase") != "QUEUED":
                return
            source = PublicChannelSource.from_input(_meta(batch)["link"])
            actor_id = batch.requested_by_user_id
            # The reservation is the promise: execute under its recorded
            # limits, never overwrite them with newer ones at read start. A
            # queued reservation without recorded limits predates recording
            # and was promised only the legacy declared window, so it is
            # capped there; stamping the executed limits and their source
            # makes the denominator basis announce what actually ran.
            limits, limits_source = execution_scope_limits(_meta(batch))
            _set_meta(batch, phase="READING", **limits, scope_limits_source=limits_source)
        snapshot: PublicChannelSnapshot = await asyncio.to_thread(
            read_source, source, on_progress=progress, limits=limits)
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
            return
        # The declared budget buys processing, not queueing: it starts when
        # the sample is staged, after source reading, never at reservation.
        deadline = _now() + _JOB_TIME_BUDGET

        def classify_all():
            # Synchronous classification for the whole sample off the event
            # loop, oldest first so window-finished signals are read before
            # recent posts can starve them (receipt 838 processed newest
            # first and ran out of budget on follow-ups).
            with sessions() as session:
                rows = _receipt_rows(session, batch_id)
                rows.sort(key=lambda r: (_utc(r.source_message_timestamp) if r.source_message_timestamp
                                         else _utc(snapshot.read_at), r.id))
                return [(row.id, row.raw_text, _initial_item(row, now=snapshot.read_at)) for row in rows]

        classified = await asyncio.to_thread(classify_all)
        reader_gate = _audit_gate()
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

        async def settle(receipt_id, row, record, detail, ai_read_sends=None, provider_calls=None):
            # Hand off to the single settlement writer and return: this
            # reader lane moves to the next post while price/replay waits.
            await settlement_queue.submit((receipt_id, row, record, detail, ai_read_sends, _now(), provider_calls))

        async def _settle_one(job):
            receipt_id, row, record, detail, ai_read_sends, enqueued_at, provider_calls = job
            def write():
                _AUDIT_DEADLINE.set(deadline)
                with sessions() as session:
                    batch = _audit_batch(session, batch_id)
                    if _meta(batch).get("phase") in _TERMINAL:
                        return  # sealed receipt: no worker writes past it
                    receipt = session.get(HistoricalForwardReceipt, receipt_id)
                    if row:
                        state_, reason, *rest = row
                        classification = rest[0] if rest else {}
                        item = _report_item(receipt.source_message_id, state_, reason,
                                            classification=classification.get("kind"),
                                            risk=classification.get("risk"),
                                            claimed_target_index=classification.get("claimed_target_index"))
                    elif enqueued_at >= deadline:
                        # Read finished after the budget: no late simulation.
                        # A reading queued before the deadline replays even
                        # if the writer reaches it after (price wait is
                        # separated from reader progress, plan 3.4 v2).
                        item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET")
                    else:
                        try:
                            with session.begin_nested():
                                item = _replay_existing_engines(session, batch=batch, receipt=receipt, record=record, provider=provider, deadline=deadline)
                        except Exception as exc:
                            _LOG.warning("Channel audit replay failed: batch=%s exception=%s", batch_id, type(exc).__name__)
                            reason = "AUDIT_TIME_BUDGET" if enqueued_at >= deadline else "CORE_REPLAY_UNAVAILABLE"
                            item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, reason)
                    if enqueued_at >= deadline and item.get("reason") == "REPLAY_NOT_FULLY_RESOLVED":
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
            task = asyncio.ensure_future(asyncio.to_thread(write))
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

        settlement_queue = _SettlementQueue(_settle_one, maxsize=_AUDIT_READER_WORKERS * 2).start()

        queue: asyncio.Queue = asyncio.Queue()
        for receipt_id, raw_text, already in classified:
            queue.put_nowait((receipt_id, raw_text, already, 0,
                                  {"sends": 0, "core_requests": 0, "retries": 0}))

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
                        await settle(receipt_id, already, None, None, ai_read_sends=0, provider_calls=0)
                        continue
                    if _now() >= deadline:
                        await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                     ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget))
                        continue
                    while _AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL:
                        # Retry-After is the provider's quota boundary, not
                        # a suggestion: never request before it, even when
                        # it outlasts this job's budget (then budget row).
                        # Loop: a later 429 may extend the pause mid-sleep.
                        wait = min((_AUDIT_PAUSE_UNTIL - _now()).total_seconds(),
                                   max(0.0, (deadline - _now()).total_seconds()))
                        if wait > 0:
                            await asyncio.sleep(wait)
                        if _now() >= deadline:
                            break
                    if _now() >= deadline:
                        await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                     ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget))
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
                                     ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget))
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
                      async with reader_gate:
                        # Last gate: pause/deadline rechecked after waiting,
                        # immediately before the provider request.
                        if _now() >= deadline or (_AUDIT_PAUSE_UNTIL is not None and _now() < _AUDIT_PAUSE_UNTIL):
                            queue.put_nowait((receipt_id, raw_text, already, attempts, attempt_budget))
                            continue
                        token = _AUDIT_DEADLINE.set(deadline)
                        attempt_token = _AUDIT_ATTEMPTS.set(attempt_budget)
                        probe_token = _AUDIT_PROBE_HOLDER.set(_AUDIT_PROBE_GENERATION if probe_held else False)
                        try:
                            decision, record = await extractor(raw_text, actor_id)
                        except _AuditBudgetExceeded:
                            await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"), None, None,
                                         ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget))
                            continue
                        except _AuditAttemptsExhausted:
                            await settle(receipt_id, (AuditItemState.NON_AUDITABLE, "EXTRACTION_UNAVAILABLE"),
                                         None, "READER_ATTEMPTS_EXHAUSTED",
                                         ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget))
                            continue
                        except _AuditQuotaPause:
                            queue.put_nowait((receipt_id, raw_text, already, attempts, attempt_budget))
                            continue
                        finally:
                            _AUDIT_PROBE_HOLDER.reset(probe_token)
                            _AUDIT_ATTEMPTS.reset(attempt_token)
                            _AUDIT_DEADLINE.reset(token)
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
                    if row is None and _now() >= deadline:
                        # Budget covers gate wait + reading + retry: a late
                        # reader return never starts a late simulation.
                        row = AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"
                        record = None
                    await settle(receipt_id, row, record, detail, ai_read_sends=attempt_budget.get("sends", 0), provider_calls=_measured_provider_calls(attempt_budget, record))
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
                _link_updates_and_claims(session, batch_id)
                # Stage 7: provider-unread posts keep a bounded scheduled
                # retry declared on the receipt (PARTIAL), never a local
                # reading and never silent exclusion from the denominator.
                receipt = HistoricalForwardReceipt
                items = [_saved_public_item(mid, saved) for mid, saved in session.execute(
                    select(receipt.source_message_id, receipt.metadata_json["channel_audit_item"])
                    .where(receipt.batch_id == batch_id))]
                unread = [i for i in items if i.get("state") == "NON_AUDITABLE"
                          and i.get("reason") in _PROVIDER_UNREAD_REASONS]
                sends = sum(i.get("ai_read_sends") or 0 for i in items)
                retry_cap = MAX_READER_SENDS_PER_POST * max(1, len(items))
                _set_meta(batch, phase="FINISHED" if snapshot.scope_complete else "SOURCE_INCOMPLETE",
                          retry_available=bool(unread) and sends < retry_cap,
                          provider_unread=len(unread))
        await asyncio.to_thread(finish)
    except Exception as exc:
        _LOG.warning("Channel audit interrupted: batch=%s exception=%s", batch_id, type(exc).__name__)
        with sessions() as session:
            batch = _audit_batch(session, batch_id)
            if batch:
                _settle_interrupted(session, batch_id)
                _set_meta(batch, phase="INTERRUPTED", failure="CORE_AUDIT_INTERRUPTED")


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
