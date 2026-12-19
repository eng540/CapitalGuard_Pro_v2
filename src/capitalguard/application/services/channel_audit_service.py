"""Actor-scoped audit orchestration over historical intake, AI reading and G6."""
from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from datetime import datetime, timedelta, timezone
import logging
import os

from sqlalchemy import String, literal_column, or_, select, text

from capitalguard.infrastructure.db.models import (
    HistoricalForwardReceipt, HistoricalImportBatch, HistoricalMessageRevision,
    HistoricalRecommendationDraft, HistoricalReplayRun, HistoricalSignalMaterialization, User,
)
from capitalguard.infrastructure.db.uow import independent_write_session

from .channel_audit_public_reader import PublicChannelSnapshot, read_public_channel
from .channel_audit_scope import (
    AuditItemState, MAX_PUBLIC_PAGES, MAX_PUBLIC_POSTS, MIN_FULL_REPLAYS, MIN_REPLAY_COVERAGE_PERCENT,
    PUBLIC_PREVIEW_POLICY, PUBLIC_PREVIEW_SOURCE,
    PublicChannelSource, channel_audit_enabled, summarize_audit_sample,
)
from .historical_ai_routing import AI_PARSED, NO_LOCAL, PROVIDER_FAILURE, make_http_ai_call
from .historical_ai_shadow import gate_ai_decision, live_record, make_ai_first_call, read_verified_historical_text
from .historical_channel_classification import ANALYSIS_WITHOUT_NUMBERS, classify_message
from .historical_evidence_ingestion_service import HistoricalEvidenceIngestionService
from .historical_forwarding_service import HistoricalForwardingService
from .historical_market_replay_service import HistoricalMarketReplayService
from .historical_signal_materialization_service import HistoricalSignalMaterializationService
from .historical_signal_service import HistoricalSignalService
from .historical_single_truth import make_reader_call, route_text_single_truth, single_truth_live
from .historical_web_intake_service import HistoricalWebIntakeService

_LOG = logging.getLogger(__name__)
_WINDOW = timedelta(hours=24)
_COOLDOWN = timedelta(minutes=10)
_JOB_TIME_BUDGET = timedelta(minutes=20)
_ACTIVE = frozenset({"QUEUED", "READING", "PROCESSING"})
_TERMINAL = ("FINISHED", "SOURCE_INCOMPLETE", "INTERRUPTED")


class ChannelAuditBusy(ValueError):
    pass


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


def _report_item(message_id, state, reason, *, run=None):
    row = {"message_id": str(message_id), "state": state.value, "reason": reason, "price_source": _observed_price_source(run)}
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


def _summarize(items, *, scope_complete):
    sample = summarize_audit_sample((AuditItemState(item["state"]) for item in items), scope_complete=scope_complete)
    # Totals are descriptions of this audited sample only, never reputation or rankings.
    return {
        "observed": sample.observed, "denominator": sample.denominator, "excluded": sample.excluded,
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
        raise ChannelAuditBusy("CHANNEL_AUDIT_BUSY")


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
    """Operator attests verified runtime quiescence; a token or elapsed time alone cannot authorize release."""
    if channel_audit_enabled():
        raise ChannelAuditReconciliationRefused("AUDIT_FLAG_MUST_BE_OFF")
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
    _set_meta(batch, phase="INTERRUPTED", failure="OPERATOR_VERIFIED_WORKER_STOP", operator_reconciliation={
        "at": _iso(_now()), "stop_evidence": stop_evidence, "previous_phase": plan["phase"],
    })
    session.flush()
    return {"batch_id": batch_id, "previous_phase": plan["phase"], "phase": "INTERRUPTED", "retains_slot": False}


def reserve_public_audit(session, *, actor_id: int, source: PublicChannelSource):
    now = _now()
    if session.get_bind().dialect.name == "postgresql":
        _lock_public_audit_capacity(session)
    session.scalar(select(User.id).where(User.id == actor_id).with_for_update())
    # The durable phase, not the age of a reservation, owns a slot. A worker
    # may still be inside a market read or a thread after the processing budget.
    # Release only after a terminal phase is persisted; absent proof, fail closed.
    query, _ = _unreleased_audits(HistoricalImportBatch.requested_by_user_id)
    active_actors = list(session.scalars(query.limit(2)))
    if len(active_actors) >= 2 or actor_id in active_actors:
        raise ChannelAuditBusy("CHANNEL_AUDIT_BUSY")
    recent = session.scalar(select(HistoricalImportBatch.id).where(
        HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
        HistoricalImportBatch.requested_by_user_id == actor_id, HistoricalImportBatch.created_at > now - _COOLDOWN,
    ).limit(1))
    if recent is not None:
        raise ChannelAuditBusy("CHANNEL_AUDIT_BUSY")
    return HistoricalSignalService().create_import_batch(
        session, source_kind=PUBLIC_PREVIEW_SOURCE, manifest=[], requested_by_user_id=actor_id,
        metadata={"channel_audit": {
            "phase": "QUEUED", "link": source.canonical_url, "observed_at": None, "pages": 0,
            "observed": 0, "scope_start": None, "scope_end": None, "limit_reached": False, "scope_complete": False,
        }},
    )


def _receipt_rows(session, batch_id):
    return list(session.scalars(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
                  .order_by(HistoricalForwardReceipt.id)))


def public_audit_status(session, *, actor_id: int, audit_id: int | None = None):
    query = select(HistoricalImportBatch).where(HistoricalImportBatch.source_kind == PUBLIC_PREVIEW_SOURCE,
                                               HistoricalImportBatch.requested_by_user_id == actor_id)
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
    items = [(row.metadata_json or {}).get("channel_audit_item") or _report_item(
        row.source_message_id, AuditItemState.PENDING, "WAITING") for row in _receipt_rows(session, batch.id)]
    return {"id": batch.id, "link": meta.get("link"), "kind": PUBLIC_PREVIEW_SOURCE,
            "phase": phase, "failure": meta.get("failure"), "age_seconds": age_seconds,
            "age_warning": phase in _ACTIVE and age_seconds >= _JOB_TIME_BUDGET.total_seconds(),
            "pages": meta.get("pages", 0), "max_pages": MAX_PUBLIC_PAGES, "max_posts": MAX_PUBLIC_POSTS,
            "observed": meta.get("observed", 0), "observed_at": meta.get("observed_at"),
            "scope_start": meta.get("scope_start"), "scope_end": meta.get("scope_end"),
            "limit_reached": bool(meta.get("limit_reached")), "scope_complete": bool(meta.get("scope_complete")),
            "window_hours": 24, "min_sample": MIN_FULL_REPLAYS, "min_coverage_percent": MIN_REPLAY_COVERAGE_PERCENT,
            "report": _summarize(items, scope_complete=phase == "FINISHED" and bool(meta.get("scope_complete"))),
            "price_sources": list({(entry["name"], entry["status"], entry["as_of"]): entry
                                   for item in items if (entry := item.get("price_source"))}.values()),
            "items": [{**item, "reason": "REPLAY_MEASURED"} if item["state"] == "FULL_REPLAY" else item for item in items]}


async def _read_existing_extractor(raw_text, actor_id):
    if single_truth_live():
        return await route_text_single_truth(raw_text, make_reader_call(actor_id), actor_id)
    url = os.getenv("AI_SERVICE_URL")
    if not url:
        return None, None
    # Same configured reader and contract gate as Historical intake; no new provider or local fallback.
    call, model = make_ai_first_call(make_http_ai_call(url, actor_id, timeout=10, ai_only=True), retry_delays=())
    decision, unread = await read_verified_historical_text(NO_LOCAL, raw_text, call, deadline_seconds=20)
    decision, contract = gate_ai_decision(decision, raw_text, NO_LOCAL)
    record = live_record(decision, raw_text, NO_LOCAL, model, contract)
    if record and unread:
        # Any numbers left unread disqualify this unreviewed public snapshot.
        record["unread_numbers"] = unread[:8]
        record["needs_review"] = True
    return decision, record


def _initial_item(receipt, *, now):
    meta = receipt.metadata_json or {}
    if meta.get("audit_repost"):
        return AuditItemState.EXCLUDED, "REPOST_OUTSIDE_SCOPE"
    if receipt.validation_status == "DUPLICATE" and not meta.get("audit_edit_marker"):
        return AuditItemState.EXCLUDED, "DUPLICATE_TEXT"
    if meta.get("audit_edit_marker"):
        return AuditItemState.NON_AUDITABLE, "EDIT_MARKER_VISIBLE"
    if not receipt.raw_text or not receipt.source_message_timestamp or receipt.validation_status != "STAGED":
        return AuditItemState.NON_AUDITABLE, "TEXT_OR_TIMESTAMP_UNAVAILABLE"
    if _utc(receipt.source_message_timestamp) + _WINDOW > now:
        return AuditItemState.NON_AUDITABLE, "HISTORICAL_WINDOW_NOT_FINISHED"
    classification = classify_message(receipt.raw_text).get("kind")
    if classification in {ANALYSIS_WITHOUT_NUMBERS, "SUCCESS_CLAIM"}:
        return AuditItemState.EXCLUDED, classification
    return None


def _replay_existing_engines(session, *, batch, receipt, record, provider=None):
    receipt.metadata_json = {**(receipt.metadata_json or {}), "ai_routing": record}
    session.flush()
    intake = HistoricalWebIntakeService()
    revision = intake.message_foundation.record_receipt(session, receipt=receipt)
    projection = intake.semantic_service.materialize_revision(session, revision_id=revision.id)
    if (projection.get("status") != "SUCCESS" or projection.get("reading_needs_review")
            or projection.get("reading_provisional") or classify_message(receipt.raw_text, projection)["kind"] != "COMPLETE"):
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "STANDALONE_LEVELS_NOT_PROVEN")
    draft = session.scalar(select(HistoricalRecommendationDraft).where(
        HistoricalRecommendationDraft.revision_id == revision.id, HistoricalRecommendationDraft.draft_kind == "NEW_RECOMMENDATION"))
    if draft is None or draft.status not in {"DRAFT", "REVIEW_REQUIRED"}:
        return _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "REPLAY_GATE_BLOCKED")
    HistoricalEvidenceIngestionService().ingest_public_audit_receipt(session, batch=batch, receipt=receipt, revision=revision)
    HistoricalForwardingService._accept_automatic_historical_draft(draft, policy=PUBLIC_PREVIEW_POLICY)
    signal = HistoricalSignalMaterializationService().materialize(session, draft_id=draft.id)
    materialization = session.scalar(select(HistoricalSignalMaterialization).where(
        HistoricalSignalMaterialization.draft_id == draft.id, HistoricalSignalMaterialization.signal_id == signal.id))
    if materialization is None or signal.eligible_for_ranking or signal.trust_tier != "UNVERIFIED":
        raise ValueError("Public audit simulation isolation failed")
    start = _utc(signal.decision_timestamp)
    replay = HistoricalMarketReplayService().replay_g6(session, signal_id=signal.id, materialization_id=materialization.id,
        start=start, replay_end=start + _WINDOW, interval="1m", limit=1500, provider=provider)
    return _from_replay(receipt.source_message_id, replay.get("run"))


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
            deadline = _utc(batch.created_at) + _JOB_TIME_BUDGET
            _set_meta(batch, phase="READING")
        snapshot: PublicChannelSnapshot = await asyncio.to_thread(read_source, source, on_progress=progress)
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
                return
            HistoricalWebIntakeService().stage_public_audit_snapshot(session, batch=batch, snapshot=snapshot)
            receipts = [row.id for row in _receipt_rows(session, batch_id)]
        reader_block = None
        for receipt_id in receipts:
            with sessions() as session:
                receipt = session.get(HistoricalForwardReceipt, receipt_id)
                already = _initial_item(receipt, now=snapshot.read_at)
                raw_text = receipt.raw_text
            row = None
            record = None
            if already:
                row = already
            elif _now() >= deadline:
                row = AuditItemState.NON_AUDITABLE, "AUDIT_TIME_BUDGET"
            elif reader_block:
                row = AuditItemState.NON_AUDITABLE, reader_block
            else:
                decision, record = await extractor(raw_text, actor_id)
                reason = getattr(decision, "failure_class", None)
                if decision is None or reason in {"AI_PROVIDER_RATE_LIMITED", "SINGLE_TRUTH_NOT_CONFIGURED", "AI_NOT_CONFIGURED"}:
                    reader_block = "EXTRACTION_RATE_LIMITED" if reason == "AI_PROVIDER_RATE_LIMITED" else "EXTRACTION_UNAVAILABLE"
                if getattr(decision, "outcome", None) != AI_PARSED or not record or record.get("needs_review"):
                    row = (AuditItemState.NON_AUDITABLE, reader_block or
                           ("EXTRACTION_UNAVAILABLE" if getattr(decision, "outcome", None) == PROVIDER_FAILURE else "STANDALONE_LEVELS_NOT_PROVEN"))

            def settle():
                with sessions() as session:
                    batch = _audit_batch(session, batch_id)
                    receipt = session.get(HistoricalForwardReceipt, receipt_id)
                    if row:
                        item = _report_item(receipt.source_message_id, *row)
                    else:
                        try:
                            with session.begin_nested():
                                item = _replay_existing_engines(session, batch=batch, receipt=receipt, record=record, provider=provider)
                        except Exception as exc:
                            _LOG.warning("Channel audit replay failed: batch=%s exception=%s", batch_id, type(exc).__name__)
                            item = _report_item(receipt.source_message_id, AuditItemState.NON_AUDITABLE, "CORE_REPLAY_UNAVAILABLE")
                    receipt.metadata_json = {**(receipt.metadata_json or {}), "channel_audit_item": item}
            await asyncio.to_thread(settle)
        with sessions() as session:
            batch = _audit_batch(session, batch_id)
            _set_meta(batch, phase="FINISHED" if snapshot.scope_complete else "SOURCE_INCOMPLETE")
    except Exception as exc:
        _LOG.warning("Channel audit interrupted: batch=%s exception=%s", batch_id, type(exc).__name__)
        with sessions() as session:
            batch = _audit_batch(session, batch_id)
            if batch:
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
