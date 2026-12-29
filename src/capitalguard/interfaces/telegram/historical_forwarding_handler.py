from __future__ import annotations

import asyncio
import time
import threading
import logging
import os
import re
from functools import wraps
from html import escape
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from telegram import ReplyParameters, InlineKeyboardButton, InlineKeyboardMarkup, MessageOriginChannel, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, ConversationHandler, MessageHandler, filters

from capitalguard.application.display_presentation import (
    arabic_status_label, display_ref_or_unavailable, qualified_display_ref, qualified_owner_code,
)
from capitalguard.application.services.closed_result import classify_closed_result
from capitalguard.application.services.frictionless_ingestion_service import (
    FrictionlessIngestionService,
)
from capitalguard.interfaces.telegram.historical_forward_diagnostic import ForwardDiagnostic
from capitalguard.interfaces.telegram.historical_ai_retry import MISFIRE_KWARGS, RETRY_STATE, defer_empty_read, verdict_already_sent, defer_provider_failure, mark_retry_done, register_ai_retry_sweeper
from capitalguard.application.services.historical_single_truth import single_truth_live, make_reader_call, route_text_single_truth, review_reasons_ar, entry_note_from_record, single_truth_record, RECORD_MODE as _ST_MODE
from capitalguard.application.services.historical_ai_routing import AI_PARSED, CHART_LEVELS, NON_SIGNAL, PROVIDER_FAILURE, TARGET_OBSERVATION, RoutingDecision, make_http_ai_call, route_image, route_text_ai_first, route_text_ai_first_verified, NO_LOCAL
from capitalguard.application.services import market_entry as market_entry_mod
from capitalguard.application.services.chart_levels_card import chart_levels_allowed_for
from capitalguard.application.services.historical_ai_shadow import AI_FIRST, store_record, live_record, make_ai_first_call, gate_ai_decision, WRITTEN
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.image_parsing_service import ImageParsingService
from capitalguard.application.services.historical_replay_gate_service import HistoricalReplayGateService
from capitalguard.application.services.live_review_service import LiveReviewService
from capitalguard.application.services.historical_evidence_ingestion_service import (
    HistoricalEvidenceIngestionError,
    HistoricalEvidenceIngestionService,
)
from capitalguard.application.services.historical_owner_review_service import (
    HistoricalOwnerReviewError,
    HistoricalOwnerReviewService,
)
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.historical_forwarding_service import (
    ForwardedMessageInput,
    HistoricalForwardingService,
)
from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
from capitalguard.interfaces.telegram.keyboards import MAIN_MENU_NAV_TEXTS, build_watch_market_confirm_keyboard
from capitalguard.infrastructure.db.models import (
    ChannelCatalog,
    HistoricalForwardReceipt,
    HistoricalImportBatch,
    HistoricalShadowChannel,
    HistoricalSignal,
    UserTrade,
    UserTradeStatusEnum,
    UserType,
)
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.db.uow import independent_read_session, queue_telegram_after_commit, session_scope, uow_transaction
from capitalguard.interfaces.telegram.admin_commands import _is_admin_private_user
from capitalguard.interfaces.telegram.auth import require_active_user
from capitalguard.interfaces.telegram.handler_flow import consumes_update, dispatch_main_menu_nav, end_other_nav_dialogues
from capitalguard.interfaces.telegram.leverage_text import extract_leverage
from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary, build_single_result_card, structured_review_card_lines

log = logging.getLogger(__name__)

STAGING = 1
BATCH_KEY = "historical_forward_batch_id"
AUTO_BATCH_KEY = "frictionless_auto_batch_id"
# Plan stage 3: ONE historical entry. A staging session captures forwards
# only when it was explicitly declared by /historical_forward_start or
# /historical_forward_one in this chat; a stale/undeclared batch id never
# captures a Direct forward and silently changes its reader/result.
STAGING_DECLARED_KEY = "historical_staging_declared"
AUTO_JOB_PREFIX = "frictionless-historical"
AUTO_DEBOUNCE_SECONDS = 3
FINALIZE_TIMEOUT_SECONDS = 150
PROVIDER_FAILURE_CLASSES = frozenset({"AiProviderError", "AI_DEADLINE", "BAD_REPLY", "AI_PROVIDER_RATE_LIMITED", "AI_PROVIDER_UNAVAILABLE", "AI_AI_UNREACHABLE", "AI_LLM_UNEXPECTED"})
AI_UNAVAILABLE_REASON_AR = "خدمة قراءة الصور/النصوص بالذكاء الاصطناعي كانت غير متاحة وقت المعالجة، لذلك لم تُقرأ القيم. الرسالة محفوظة؛ أعد إرسالها لاحقًا."
REVIEW_RECORD_MISSING_REASON_AR = "لم يُحفَظ سجل القراءة وقت المعالجة؛ الرسالة محفوظة وتحتاج مراجعة يدوية."
PREVIEW_ACTION_PREFIX = "historical-preview"
AUTO_PROGRESS_MESSAGE_KEY = "frictionless_auto_progress_message_id"
AUTO_REPLY_TO_KEY = "frictionless_auto_reply_to_message_id"


def historical_forwarding_active(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return whether this private chat is currently staging historical forwards."""
    return bool(context.user_data.get(BATCH_KEY) or context.user_data.get(AUTO_BATCH_KEY))


def staging_session_declared(context) -> bool:
    """True only for a staging session explicitly declared in this chat."""
    user_data = getattr(context, "user_data", None) or {}
    return bool(user_data.get(BATCH_KEY) and user_data.get(STAGING_DECLARED_KEY))


def _declare_staging_session(context, batch_id) -> None:
    context.user_data[BATCH_KEY] = batch_id
    context.user_data[STAGING_DECLARED_KEY] = True


def _clear_staging_session(context) -> None:
    context.user_data.pop(BATCH_KEY, None)
    context.user_data.pop(STAGING_DECLARED_KEY, None)


async def historical_forward_entry_handler(update, context, **kwargs):
    """The ONE historical entry for a forwarded message: an explicitly
    declared staging session receives it as staging; everything else goes
    to Direct. No second handler competes for the same update."""
    if staging_session_declared(context):
        return await historical_forward_message_handler(update, context, **kwargs)
    return await direct_historical_forward_handler(update, context, **kwargs)


def _origin_details(message):
    origin = getattr(message, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) if origin else None
    origin_type = type(origin).__name__.upper() if origin else "UNKNOWN"
    normalized_origin_type = "CHANNEL" if "CHANNEL" in origin_type else origin_type
    return {
        "origin": origin,
        "origin_type": normalized_origin_type,
        "source_timestamp": getattr(origin, "date", None) if origin else None,
        "source_message_id": getattr(origin, "message_id", None) if origin else None,
        "source_chat_id": getattr(origin_chat, "id", None) if origin_chat else None,
        "source_title": getattr(origin_chat, "title", None) if origin_chat else None,
        "source_username": getattr(origin_chat, "username", None) if origin_chat else None,
    }


def _forwarded_input(message, *, user_id: int, details: dict, direct: bool = True) -> ForwardedMessageInput:
    origin = details["origin"]
    photos = list(getattr(message, "photo", None) or [])
    largest_photo = photos[-1] if photos else None
    media = None
    if largest_photo is not None:
        media = {
            "media_type": "PHOTO",
            "file_id": getattr(largest_photo, "file_id", None),
            "media_unique_id": getattr(largest_photo, "file_unique_id", None),
            "width": getattr(largest_photo, "width", None),
            "height": getattr(largest_photo, "height", None),
        }
    return ForwardedMessageInput(
        receiver_chat_id=message.chat_id,
        receiver_message_id=message.message_id,
        forwarding_user_id=user_id,
        source_chat_id=details["source_chat_id"],
        source_message_id=details["source_message_id"],
        source_origin_type=details["origin_type"],
        source_message_timestamp=details["source_timestamp"],
        source_edit_date=getattr(message, "edit_date", None),
        raw_text=message.text or message.caption or "",
        metadata={
            "receiver_date": message.date.astimezone(timezone.utc).isoformat() if message.date else None,
            "receiver_reply_to_message_id": getattr(
                getattr(message, "reply_to_message", None), "message_id", None
            ),
            "origin_author_signature": getattr(origin, "author_signature", None) if origin else None,
            **({
                "source_title": details["source_title"],
                "source_username": details["source_username"],
                "intake_mode": "DIRECT_AUTO",
            } if direct else {}),
            "media": media,
        },
    )


async def _materialize_historical_content(db_session, db_user, receipt: HistoricalForwardReceipt, image_result=None):
    """Materialize staged text and, when present, image through existing contracts."""
    if receipt.validation_status != "STAGED":
        return None
    media = (receipt.metadata_json or {}).get("media") or {}
    file_id = media.get("file_id")
    try:
        if file_id and image_result is None:
            image_result = await ImageParsingService().parse_image_from_file_id(db_user.id, str(file_id), caption=getattr(receipt, "raw_text", None))
        if file_id and isinstance(image_result, dict) and image_result.get("status") == "error" and image_result.get("error_code") in ("provider_unavailable", "provider_rate_limited"):
            # Marker only (a class, never provider text): lets the deferred re-read find a receipt the provider could not read.
            _m = dict(receipt.metadata_json or {})
            _m["ai_read_failure"] = {"class": image_result.get("error_code")}
            receipt.metadata_json = _m
        forwarding = HistoricalForwardingService()
        revision = forwarding.message_foundation_service.record_receipt(db_session, receipt=receipt)
        projection = HistoricalSemanticMaterializationService().materialize_revision(
            db_session,
            revision_id=revision.id,
            image_result=image_result,
            default_market=(
                "FUTURES"
                if (receipt.metadata_json or {}).get("intake_mode") == "DIRECT_AUTO"
                else None
            ),
            image_provenance={
                "media_id": media.get("media_unique_id"),
                "file_id": media.get("file_id"),
                "media_type": media.get("media_type"),
                "source_message_id": receipt.source_message_id,
                "source_chat_id": receipt.source_chat_id,
                "parser_path": (image_result or {}).get("parser_path_used"),
            } if file_id else None,
        )
        receipt_metadata = dict(receipt.metadata_json or {})
        receipt_metadata["semantic_projection"] = projection
        receipt_metadata["historical_preview"] = {
            **projection,
            "source_verification": "VERIFIED_PROVENANCE"
            if receipt.source_chat_id is not None and receipt.source_message_id is not None
            else "UNVERIFIED",
            "extraction_source": "TELEGRAM_IMAGE_OR_TEXT_MATERIALIZATION",
        }
        receipt.metadata_json = receipt_metadata
        db_session.flush()
        return projection
    except Exception as exc:
        log.error("Historical semantic materialization failed for receipt %s: error_type=%s", receipt.id, type(exc).__name__)
        metadata = dict(receipt.metadata_json or {})
        metadata["semantic_materialization"] = {
            "status": "FAILED",
            "modality": "IMAGE" if file_id else "TEXT",
            "error": "HISTORICAL_SEMANTIC_MATERIALIZATION_FAILED",
        }
        receipt.metadata_json = metadata
        return None


def _rematerialize_after_read(receipt_id):
    """The SHADOW record arrives after staging, when the draft projection was already built from the rules reading.
    Rebuild the projection once, for a still-staged receipt with no evidence, so a verified reading is seen by the gate.
    Same strict conditions as the adapter (an unqualified record changes nothing). Never raises."""
    try:
        with session_scope() as session:
            receipt = session.get(HistoricalForwardReceipt, int(receipt_id))
            if receipt is None or receipt.validation_status != "STAGED" or receipt.evidence_id is not None:
                return "SKIPPED"
            if single_truth_record(session, receipt.id, HistoricalForwardReceipt) is None:
                return "NOT_QUALIFIED"
            media = (receipt.metadata_json or {}).get("media") or {}
            revision = HistoricalForwardingService().message_foundation_service.record_receipt(session, receipt=receipt)
            HistoricalSemanticMaterializationService().materialize_revision(
                session,
                revision_id=revision.id,
                default_market=("FUTURES" if (receipt.metadata_json or {}).get("intake_mode") == "DIRECT_AUTO" else None),
                image_provenance={"media_id": media.get("media_unique_id"), "file_id": media.get("file_id"), "media_type": media.get("media_type")},
            )
            return "REMATERIALIZED"
    except Exception as exc:
        log.warning("Historical shadow rematerialize failed: error_type=%s", type(exc).__name__)
        return "ERROR"


def _receipt_entry_note(session, receipt_id):
    try:
        if not receipt_id:
            return None
        receipt = session.get(HistoricalForwardReceipt, int(receipt_id))
        return entry_note_from_record(dict(getattr(receipt, "metadata_json", None) or {}).get("ai_routing"))
    except Exception:
        return None


def _receipt_review_reasons(session, receipt_id) -> list:
    """Specific Arabic reasons from the stored single-truth record (empty for other modes). Display only."""
    try:
        if not receipt_id:
            return []
        receipt = session.get(HistoricalForwardReceipt, int(receipt_id))
        md = dict(getattr(receipt, "metadata_json", None) or {})
        projection = md.get("semantic_projection") or {}
        if projection.get("reading_source") in {"ai", "local_fallback"}:
            return []  # the card renders the named validation facts of the selected reading; no shadow hints
        record = md.get("ai_routing")
        reasons = review_reasons_ar(record)
        if not reasons and isinstance(record, dict) and record.get("failure_class") in PROVIDER_FAILURE_CLASSES:
            # The AI service was busy or down: say so, instead of the misleading "values did not match the text".
            return [AI_UNAVAILABLE_REASON_AR]
        if not reasons and record is None and md.get("needs_review") is True:
            # Staging set the review flag but the reading record was never stored: say that plainly instead of
            # showing a review card with an empty reason list.
            return [REVIEW_RECORD_MISSING_REASON_AR]
        return reasons
    except Exception:
        return []


def _receipt_needs_review(session, receipt_id) -> bool:
    """True when the receipt was staged in AI_FIRST mode and its record says review (or the record is missing)."""
    try:
        if not receipt_id:
            return False
        receipt = session.get(HistoricalForwardReceipt, int(receipt_id))
        md = dict(getattr(receipt, "metadata_json", None) or {})
        projection = md.get("semantic_projection") or {}
        if projection.get("reading_source") in {"ai", "local_fallback"}:
            return projection.get("status") != "SUCCESS"
        if md.get("needs_review") is True:
            return True
        rec = md.get("ai_routing")
        if isinstance(rec, dict) and rec.get("mode") == "AI_FIRST" and rec.get("needs_review") is True:
            # Complete, text-verified readings are consumed (and replayed); only the rest still needs review.
            from capitalguard.application.services.historical_ai_first_adapter import blockers
            return bool(blockers(rec, getattr(receipt, "raw_text", None)))
        return isinstance(rec, dict) and rec.get("mode") in ("AI_FIRST", _ST_MODE) and rec.get("needs_review") is True
    except Exception:
        return False


def _auto_slots(context) -> dict:
    """Per-batch reply slots (progress message, reply-to, last forward time, finalize started).

    They used to live in the single per-user user_data slot, so a second forward arriving while the first was still being
    finalized overwrote or popped the first one's reply target: the card landed under the wrong post or under none."""
    app = getattr(context, "application", None)
    store = getattr(app, "bot_data", None) if app is not None else None
    if store is None:
        store = context.__dict__.setdefault("_auto_slots_fallback", {})
        return store.setdefault("auto_slots", {})
    return store.setdefault("auto_slots", {})


def _reusable_auto_batch(context):
    batch_id = context.user_data.get(AUTO_BATCH_KEY)
    slot = _auto_slots(context).get(batch_id) if batch_id else None
    if not slot or slot.get("started"):
        return None
    if time.monotonic() - slot.get("last_ts", 0) > AUTO_DEBOUNCE_SECONDS:
        return None
    return batch_id


def _auto_job_name(chat_id: int, batch_id: int) -> str:
    return f"{AUTO_JOB_PREFIX}:{chat_id}:{batch_id}"


_OPEN_LIFECYCLES = {"ACTIVE_POSITION", "PENDING_ORDER"}
_LEGACY_OPEN_REPLAY_STATUSES = {"ACTIVE": "ACTIVE_POSITION", "PENDING_ORDER": "PENDING_ORDER"}


def _follow_allowed(progression_items) -> bool:
    """«متابعة» is offered only for a recommendation the simulation shows is still OPEN: the entry not hit yet (PENDING_ORDER) or in
    position with targets left (ACTIVE_POSITION). One that already ended (CLOSED_STOP, CLOSED_TARGETS, CLOSED_UNVERIFIABLE) is a finished
    simulated result and gets no Follow. The engine's own lifecycle_status decides (a COMPLETED replay run can still be an OPEN
    position: the run reached now); a missing or unknown state offers nothing."""
    items = list(progression_items or [])
    if len(items) != 1:
        return False
    item = items[0]
    lifecycle = str(item.get("lifecycle_status") or "").upper()
    if not lifecycle:
        lifecycle = _LEGACY_OPEN_REPLAY_STATUSES.get(str(item.get("replay_status") or "").upper(), "")
    return lifecycle in _OPEN_LIFECYCLES


def _complete_sim_offer_for_single_card(progression_items) -> dict | None:
    """ق-9: the manual «إكمال المحاكاة الآن» choice, offered on exactly the cards whose simulation is still OPEN
    (the same gate as «متابعة»). The offer stores the signal id so the press completes exactly what the card showed;
    it is stored on the batch like watch_offer, and the press runs the same single-owner path as the hourly sweep."""
    if not _follow_allowed(progression_items):
        return None
    item = list(progression_items)[0]
    try:
        signal_id = int(item.get("signal_id"))
    except (TypeError, ValueError):
        return None
    return {"signal_id": signal_id}


_FAILED_SIMULATION_STATUSES = {"REVIEW_REQUIRED", "REPLAY_FAILED", "FAILED", "PROGRESSION_FAILED", "NOT_MATERIALIZED"}


def _edit_allowed(progression_items) -> bool:
    """Owner 80134611: when the simulation FAILED, the extracted values come back as the editable draft card and an edit re-runs the
    simulation. A provider outage (PROVIDER_UNAVAILABLE), a pending run or a finished result do not qualify: editing values would not help."""
    items = list(progression_items or [])
    return len(items) == 1 and (_semantic_review_block(items[0])
                                or str(items[0].get("replay_status") or "").upper() in _FAILED_SIMULATION_STATUSES)


def _semantic_review_block(item: dict) -> bool:
    return (item.get("status") == "REVIEW_REQUIRED"
            and item.get("reason") in {"AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED",
                                       "AUTO_PROGRESS_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED"})


def _edit_offer_for_single_card(session, parsed_results, source_label, *, semantic_review=False, expected_receipt_id=None) -> dict | None:
    """The stored reading the EDIT button turns into the draft card (same fields as the WATCH offer, no completeness requirement:
    a failed simulation is often exactly an incomplete reading)."""
    if len(parsed_results) != 1:
        return None
    data, record, _status = parsed_results[0]
    meta = (record or {}).get("metadata") or {}
    published = meta.get("source_message_timestamp") or meta.get("source_timestamp")
    if hasattr(published, "isoformat"):
        published = published.isoformat()
    try:
        rid = meta.get("forwarding_receipt_id")
        receipt = session.get(HistoricalForwardReceipt, int(rid)) if rid is not None else None
    except (TypeError, ValueError):
        receipt = None
    channel_id = getattr(receipt, "source_chat_id", None)
    raw_text = getattr(receipt, "raw_text", None)
    if semantic_review and (receipt is None or (expected_receipt_id is not None and int(rid) != expected_receipt_id)):
        return None  # no unbound result can open an owner draft
    if not semantic_review and not (channel_id and published and raw_text):
        return None
    targets = [
        {"price": str(t["price"]), "close_percent": (t.get("close_percent")
         if not semantic_review or t.get("pct_observed") is not False else None)}
        for t in (data.get("targets") or []) if isinstance(t, dict) and t.get("price") not in (None, "")
    ]
    if semantic_review and not targets:
        targets = [{"price": str(t)} for t in (data.get("targets") or []) if isinstance(t, (int, float, str))]
    reading = {
        "asset": data.get("asset"), "side": data.get("side"), "entry": data.get("entry"), "stop_loss": data.get("stop_loss"),
        "targets": targets,
        "market": data.get("market"), "entry_kind": data.get("entry_kind"),
        "stop_close": data.get("stop_close"), "leverage": data.get("leverage"),
        "entry_terms": data.get("entry_terms"), "entry_high": data.get("entry_high"),
    }
    reading = {k: (str(v) if v is not None and k in ("entry", "stop_loss") else v) for k, v in reading.items()}
    channel = {"id": channel_id, "title": (meta.get("source_title") or source_label or "المصدر")} if channel_id else None
    if channel is not None and getattr(receipt, "source_message_id", None) is not None:
        channel["message_id"] = receipt.source_message_id
    if not semantic_review:
        return {"reading": reading, "published_at": published, "raw_text": raw_text, "channel": channel,
                "receipt_id": int(rid) if receipt is not None else None, "source_message_id": getattr(receipt, "source_message_id", None)}
    projection = meta.get("semantic_projection") or {}
    return {"reading": reading, "published_at": published, "channel": channel, "receipt_id": int(rid),
            "source_message_id": getattr(receipt, "source_message_id", None),
            "review_only": True, "missing_fields": projection.get("missing_fields") or [],
            "conflicting_fields": projection.get("conflicting_fields") or [],
            "structured_review": projection.get("structured_review") or {},
            "field_evidence": projection.get("field_evidence") or {},
            "market_resolution": projection.get("market_resolution") or {}}


def _watch_offer_for_single_card(session, parsed_results, source_label, progression_item=None) -> dict | None:
    """M3: the WATCH choice on the single result card, always offered (no flag).
    The offer is stored on the batch so the button press reads exactly what the card showed. The publish time is NOT required
    to show the button: a missing time is refused with PUBLISH_TIME_MISSING when it is pressed (never rebased on created_at)."""
    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.domain.signal_candidate import CandidateError, from_reading
    if len(parsed_results) != 1:
        return None
    data, record, _status = parsed_results[0]
    if str((data or {}).get("semantic_status") or "").upper() != "SUCCESS" and _status not in ("PARSED", "SUCCESS"):
        return None
    meta = (record or {}).get("metadata") or {}
    published = meta.get("source_message_timestamp") or meta.get("source_timestamp")
    if hasattr(published, "isoformat"):
        published = published.isoformat()
    receipt = None
    try:
        rid = meta.get("forwarding_receipt_id")
        receipt = session.get(HistoricalForwardReceipt, int(rid)) if rid is not None else None
    except (TypeError, ValueError):
        receipt = None
    channel_id = getattr(receipt, "source_chat_id", None)
    reading = {
        "asset": data.get("asset"), "side": data.get("side"), "entry": data.get("entry"), "stop_loss": data.get("stop_loss"),
        "targets": [{"price": str(t.get("price")), "close_percent": t.get("close_percent")} for t in (data.get("targets") or []) if isinstance(t, dict)],
        "market": data.get("market"), "entry_kind": data.get("entry_kind"), "entry_high": data.get("entry_high"),
    }
    reading = {k: (str(v) if v is not None and k in ("entry", "stop_loss", "entry_high") else v) for k, v in reading.items()}
    try:
        from_reading(reading, original_published_at=None, channel_info=None, source_kind="FORWARD")
    except CandidateError:
        return None   # an incomplete reading offers no WATCH (the card keeps its other actions)
    item = progression_item or {}
    return {
        "reading": reading, "published_at": published,
        "channel": {"id": channel_id, "title": (meta.get("source_title") or source_label or "المصدر")} if channel_id else None,
        "raw_text": getattr(receipt, "raw_text", None),
        # PR3+M4: the historical run behind the card is the single source. Following adopts its coverage end as the boundary.
        "run": _run_for_offer(session, item),
    }


# A run with a hole (GAPPED), no data (UNAVAILABLE) or a coverage ratio below 1 is not adopted as the point where live tracking
# continues: Follow says so instead. PARTIAL_WINDOW alone is not a barrier (a minute-grid off-by-one at ratio 1.0, not missing data).
_NON_ADOPTING_COVERAGE = {"GAPPED", "UNAVAILABLE"}


def _coverage_blocks_adoption(status, ratio) -> bool:
    try:
        below_one = ratio is not None and float(ratio) < 1.0
    except (TypeError, ValueError):
        below_one = True
    return str(status or "") in _NON_ADOPTING_COVERAGE or below_one


def _run_for_offer(session, item: dict) -> dict:
    """The run behind the card. Items built through the duplicate path or rebuilt from stored rows carry the run id but not its
    coverage end or signal id (only the fresh-simulation branch writes them), so the missing fields are read back from the stored
    run row. Without a run id nothing can be recovered: the press then says so instead of staying silent."""
    run = {"signal_id": item.get("signal_id"), "replay_run_id": item.get("replay_run_id"),
           "coverage_end": item.get("coverage_end"), "lifecycle_status": item.get("lifecycle_status")}
    if run["coverage_end"] or run["replay_run_id"] is None:
        if _coverage_blocks_adoption(item.get("coverage_status"), item.get("coverage_ratio")):
            run["coverage_end"] = None
        return run
    try:
        from capitalguard.infrastructure.db.models import HistoricalReplayRun
        row = session.get(HistoricalReplayRun, int(run["replay_run_id"]))
    except (TypeError, ValueError):
        row = None
    if row is not None:
        run["signal_id"] = run["signal_id"] or row.signal_id
        run["coverage_end"] = row.actual_end.isoformat() if row.actual_end and not _coverage_blocks_adoption(row.coverage_status, row.coverage_ratio) else None
    return run


def _preview_action_markup(batch_id: int, allowed_actions: set[str]) -> InlineKeyboardMarkup | None:
    """Backward-compatible keyboard wrapper for the shared presentation adapter."""
    ordered_actions = [
        action
        for action in ("IMPORT_HISTORICAL", "TRACK_ONLY", "DISMISS")
        if action in allowed_actions
    ]
    view = build_batch_summary(
        {},
        allowed_actions=ordered_actions,
        callback_data_factory=lambda action: f"{PREVIEW_ACTION_PREFIX}:{batch_id}:{action}",
    )
    if view.reply_markup is None:
        return None
    buttons = [button for row in view.reply_markup.inline_keyboard for button in row]
    return InlineKeyboardMarkup([buttons]) if buttons else None


async def _safe_edit_historical_message(
    bot,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup=None,
) -> bool:
    """Reuse the live parser's Telegram edit/fallback behavior without a module cycle."""
    from capitalguard.interfaces.telegram.forward_parsing_handler import smart_safe_edit

    return await smart_safe_edit(
        bot,
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        reply_markup=reply_markup,
    )


def _label_possible_duplicates(session, extracted_items) -> None:
    """Label only: mark an item whose signal repeats an earlier signal of the SAME analyst (and channel)
    with the same asset, side, entry and stop.

    Nothing is blocked or merged. Signals with no analyst are never labeled. The lookup runs in a SAVEPOINT,
    so a database error cannot abort the caller's transaction; any failure leaves the items unlabeled.
    """
    for item in extracted_items:
        try:
            signal_id = (item.get("_replay") or {}).get("signal_id")
            if signal_id is None:
                continue
            with session.begin_nested():
                signal = session.get(HistoricalSignal, int(signal_id))
                if signal is None or signal.entry is None or signal.stop_loss is None or signal.analyst_id is None:
                    continue
                conditions = [
                    HistoricalSignal.id < signal.id,
                    HistoricalSignal.analyst_id == signal.analyst_id,
                    HistoricalSignal.asset == signal.asset,
                    HistoricalSignal.side == signal.side,
                    HistoricalSignal.entry == signal.entry,
                    HistoricalSignal.stop_loss == signal.stop_loss,
                ]
                if signal.channel_id is not None:
                    conditions.append(HistoricalSignal.channel_id == signal.channel_id)
                earlier = session.execute(
                    select(HistoricalSignal.public_ref).where(*conditions).order_by(HistoricalSignal.id).limit(1)
                ).scalar_one_or_none()
            if earlier:
                item["_possible_duplicate_of"] = str(earlier)
        except Exception as exc:
            log.warning("Possible-duplicate label skipped: error_type=%s", type(exc).__name__)


async def _send_historical_html(bot, *, chat_id: int, text: str, reply_markup=None, reply_to_message_id=None):
    """Send a card built for Telegram HTML. If Telegram rejects the markup, send plain text
    with tags removed and entities decoded, so users never see raw tags or &gt;."""
    import html as _html
    import re as _re
    from telegram.constants import ParseMode
    from telegram.error import BadRequest

    try:
        return await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=ParseMode.HTML, reply_to_message_id=reply_to_message_id, allow_sending_without_reply=True)
    except BadRequest:
        plain = _html.unescape(_re.sub(r"<[^>]+>", "", text or ""))
        return await bot.send_message(chat_id=chat_id, text=plain, reply_markup=reply_markup, reply_to_message_id=reply_to_message_id, allow_sending_without_reply=True)


def closed_label_and_warnings(record, semantic_projection):
    """(closed-result label or None, up to 3 plain warnings from the recorded sanity issues). Display only."""
    closed = classify_closed_result((record or {}).get("raw_text"))
    warnings = [
        str(i.get("reason_ar")) for i in ((semantic_projection or {}).get("semantic_issues") or [])
        if isinstance(i, dict) and i.get("reason_ar")
    ][:3]
    return closed, warnings


def _intake_trace_suffix(trace_ref, *, html: bool = True) -> str:
    # Only platform-generated opaque batch refs, never Telegram IDs or input text.
    if not isinstance(trace_ref, str) or re.fullmatch(r"HIMP-[0-9A-F]{24}", trace_ref) is None:
        return ""
    # D: the intake ref is an internal record key; it stays in the record,
    # never on the private face (no HIMP/hash on user surfaces).
    return ""


def _c_contract_for_batch(session, batch_id: int, *, items=()):
    from capitalguard.application.services.summary_contract import summarize_batch

    try:
        return summarize_batch(session, batch_id, items=items)
    except Exception as exc:
        log.warning("C batch summary contract unavailable batch=%s error_type=%s", batch_id, type(exc).__name__)
        return {"contract": "summary_c_v1", "unavailable": True}


def _batch_review_view(session, batch):
    metadata = batch.metadata_json or {}
    # Only the existing persisted canonical progression supplies measurement evidence.
    # Staged (not simulated) receipts have no measured result and remain outside the denominator.
    items = (metadata.get("auto_progression") or {}).get("items") or ()
    contract = _c_contract_for_batch(session, batch.id, items=items)
    catalog = session.get(ChannelCatalog, batch.channel_catalog_id) if batch.channel_catalog_id else None
    return build_batch_summary({
        "source_title": (catalog.title if catalog else None) or metadata.get("source_title"),
        "review_batch_ref": getattr(batch, "batch_ref", None),
        "review_state": batch.status,
    }, contract=contract)


def _build_auto_single_result_card(candidate, **kwargs):
    """One card builder for accepted regular and corrected readings."""
    return build_single_result_card(candidate, **kwargs)


def _fallback_item_cards(batch_id, reason_ar: str) -> list:
    """One individual card per saved receipt when batch finalization itself
    fails/times out (phase-10 ZK: a bare generic line, no card). Values come
    from the stored reading only; the simulation state is named, never faked."""
    cards = []
    try:
        from sqlalchemy import select as _select
        with independent_read_session() as session:
            receipts = session.execute(
                _select(HistoricalForwardReceipt)
                .where(HistoricalForwardReceipt.batch_id == batch_id)
                .order_by(HistoricalForwardReceipt.id)
            ).scalars().all()
            for receipt in receipts:
                md = dict(receipt.metadata_json or {})
                reading = dict(md.get("decision_reading") or {})
                if not reading:
                    reading = dict((md.get("semantic_projection") or {}).get("canonical") or {})
                    if reading.get("direction") and not reading.get("side"):
                        reading["side"] = reading["direction"]
                if not any(reading.get(k) not in (None, "", []) for k in ("asset", "side", "entry", "targets")):
                    cards.append("⚠️ رسالة محفوظة لم تكتمل قراءتها بعد؛ " + reason_ar)
                    continue
                card = build_single_result_card(
                    reading, temporal_route="HISTORICAL_CANDIDATE",
                    source_timestamp=receipt.source_message_timestamp,
                    source_title=md.get("source_title") or "المصدر",
                    replay_result={"status": "FAILED", "replay_status": "FAILED"},
                    value_warnings=(reason_ar,))
                cards.append(card.text)
    except Exception as exc:  # fallback must never raise into the error path
        log.warning("fallback item cards failed batch=%s error_type=%s", batch_id, type(exc).__name__)
    return cards


async def _finalize_auto_batch_job(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    batch_id = data.get("batch_id")
    chat_id = data.get("chat_id")
    if not batch_id or not chat_id:
        return
    _cancel = threading.Event()
    correction_id = data.get("correction_request_id")
    correction_receipt_id = data.get("correction_receipt_id")
    slot_key = (batch_id, correction_id) if correction_receipt_id is not None else batch_id
    _slot = _auto_slots(context).setdefault(slot_key, {})
    _slot["started"] = True  # a forward arriving from now on opens its own batch and its own reply target

    @contextmanager
    def _finalize_transaction():
        with session_scope() as session:
            yield session
            # Check every successful result path, after all work and before the session commits.
            if _cancel.is_set():
                raise RuntimeError("finalize cancelled after timeout")

    def _compute():
        # Synchronous DB, gate and replay work. It runs in a worker thread so a slow provider or query can never freeze the
        # update loop, /ready or other users; the caller bounds it with FINALIZE_TIMEOUT_SECONDS.
        with _finalize_transaction() as session:
            if correction_receipt_id is not None:
                receipt, record, projection, result = HistoricalForwardingService().run_confirmed_correction(
                    session, batch_id=batch_id, receipt_id=correction_receipt_id, chat_id=chat_id,
                    request_id=correction_id)
                values = projection["canonical"]
                values = {**values, "targets": [{"price": t["price"], "close_percent": t["pct"]}
                                                for t in record["reading"]["target_levels"]]}
                card = _build_auto_single_result_card(values, temporal_route="HISTORICAL_CANDIDATE", internal_status="SUCCESS",
                    source_timestamp=receipt.source_message_timestamp, source_title=(receipt.metadata_json or {}).get("source_title"),
                    provenance=projection, replay_result=result, allowed_actions=[],
                    callback_data_factory=lambda action: f"{PREVIEW_ACTION_PREFIX}:{batch_id}:{action}")
                return card.text, card.reply_markup, []
            preview = FrictionlessIngestionService().preview(session, batch_id=batch_id)
            parsed_count = 0
            partial_count = 0
            parsed_assets = []
            extracted_items = []
            parsed_results = []
            temporal_modes = Counter()
            temporal_routes = Counter()
            temporal_reasons = Counter()
            temporal_ages = []
            financial_outcome_status = Counter()
            financial_outcome_warnings = Counter()
            replay_gate_status = Counter()
            replay_gate_reasons = Counter()
            review_actions_by_mode = {}
            replay_gate = HistoricalReplayGateService()
            closed_result_count = 0
            live_review = LiveReviewService()
            for record in preview.manifest.get("records", []):
                if _cancel.is_set():
                    raise RuntimeError("finalize cancelled after timeout")  # timed out: roll the session back, write nothing more
                try:
                    record_metadata = record.get("metadata") or {}
                    temporal_decision = record_metadata.get("temporal_decision") or {}
                    if temporal_decision.get("mode"):
                        temporal_modes[temporal_decision["mode"]] += 1
                    if temporal_decision.get("route"):
                        temporal_routes[temporal_decision["route"]] += 1
                    if temporal_decision.get("mode"):
                        review_actions_by_mode[temporal_decision["mode"]] = list(
                            live_review.prepare(temporal_decision).allowed_actions
                        )
                    temporal_reasons.update(temporal_decision.get("reason_codes") or [])
                    if temporal_decision.get("age_seconds") is not None:
                        temporal_ages.append(temporal_decision["age_seconds"])
                    validation_status = str(record_metadata.get("validation_status") or "").upper()
                    duplicate_resolution = record_metadata.get("duplicate_resolution") or {}
                    canonical_signal = duplicate_resolution.get("canonical_signal") or {}
                    st_rec = None
                    if validation_status == "DUPLICATE" and duplicate_resolution:
                        # A duplicate is identified strictly by source chat/message ID.
                        # Never re-run the current parser: reuse the persisted canonical
                        # signal and prior replay result so parser drift cannot change the
                        # result shown to the user.
                        parsed_status = "PARSED" if canonical_signal else "DUPLICATE"
                        parsed_data = dict(canonical_signal)
                        parsed_data["_duplicate_resolution"] = duplicate_resolution
                    else:
                        st_rec = single_truth_record(session, record_metadata.get("forwarding_receipt_id"), HistoricalForwardReceipt)
                        if st_rec is not None:
                            # Single truth: the AI reading (stored as the semantic projection) is the only record. The local
                            # parser never runs in this display path, so it cannot override the reading.
                            parsed_status = ""
                            parsed_data = {}
                        else:
                            parsed_status = ""  # rules reader stopped (owner 50594998): no local values in the display path
                            parsed_data = {}
                    semantic_projection = record_metadata.get("semantic_projection") or ({} if canonical_signal else duplicate_resolution.get("previous_semantic_projection")) or {}
                    projection_canonical = semantic_projection.get("canonical") or {}
                    semantic_status = str(semantic_projection.get("status") or "").upper()
                    materialized_data = {
                        "asset": projection_canonical.get("asset"),
                        "side": projection_canonical.get("direction", projection_canonical.get("side")),
                        "entry": projection_canonical.get("entry"),
                        "stop_loss": projection_canonical.get("stop_loss"),
                        "targets": projection_canonical.get("targets") or [],
                        "market": projection_canonical.get("market"),
                        "entry_high": projection_canonical.get("entry_high"),
                        "stop_close": projection_canonical.get("stop_close"),   # D28(a): model value only, never filled from text
                    }
                    if st_rec is not None:
                        parsed_status = "PARSED" if semantic_status == "SUCCESS" else "PARTIAL"
                        parsed_data = {**materialized_data, "semantic_status": semantic_status}
                    elif semantic_status == "SUCCESS":
                        parsed_data = {**materialized_data, **parsed_data}
                    elif projection_canonical and (not parsed_data or (validation_status == "DUPLICATE" and not any(
                        parsed_data.get(field) not in (None, "", [])
                        for field in ("asset", "side", "entry", "stop_loss", "targets")
                    ))):  # a duplicate carries a "_duplicate_resolution" key, so emptiness is judged on the signal fields only
                        parsed_data = {**materialized_data, "semantic_status": semantic_status}
                    parsed_data = _card_data_with_reading(
                        parsed_data, materialized_data, record_metadata.get("decision_reading") or ({} if canonical_signal else duplicate_resolution.get("previous_decision_reading")) or {}, semantic_status
                    )
                    parsed_data = _mark_market_assumption(parsed_data, semantic_projection)
                    displayable = bool(parsed_data) and any(
                        parsed_data.get(field) not in (None, "", [])
                        for field in ("asset", "side", "entry", "stop_loss", "targets")
                    )
                    if displayable and not parsed_data.get("leverage") and (st_rec is None or st_rec.get("adapted_from")):
                        _lev = extract_leverage(record.get("raw_text"))
                        if _lev:
                            parsed_data["leverage"] = _lev
                    is_complete = parsed_status == "PARSED" or semantic_status == "SUCCESS"
                    if is_complete:
                        parsed_count += 1
                    else:
                        partial_count += 1
                    outcome = parsed_data.get("financial_outcome") or {}
                    if outcome.get("status"):
                        financial_outcome_status[outcome["status"]] += 1
                    financial_outcome_warnings.update(outcome.get("warnings") or [])
                    gate = replay_gate.assess(
                        parse_status=parsed_status,
                        financial_outcome=outcome,
                        market_data_available=False,
                    )
                    replay_gate_status[gate.status] += 1
                    replay_gate_reasons.update(gate.reason_codes)
                    asset = parsed_data.get("asset")
                    display_result = (parsed_data, record, semantic_status or parsed_status)
                    parsed_results.append(display_result)
                    if displayable:
                        if asset:
                            parsed_assets.append(str(asset))
                        extracted_item = dict(parsed_data)
                        extracted_item["_receipt_id"] = record_metadata.get("forwarding_receipt_id")
                        # Batch cards carry the same source time and structured
                        # review as the single card (phase-10: "وقت النشر: —"
                        # and weighted levels lost on batch cards).
                        extracted_item["_source_timestamp"] = (record_metadata.get("source_message_timestamp")
                                                              or record_metadata.get("source_timestamp"))
                        extracted_item["_structured_review"] = semantic_projection.get("structured_review") or {}
                        extracted_item["_semantic_status"] = semantic_projection.get("status")
                        if parsed_data.get("semantic_status") == READING_STATUS and not single_truth_record(session, record_metadata.get("forwarding_receipt_id"), HistoricalForwardReceipt):
                            extracted_item["_needs_review"] = True  # the card says: not matched with the source yet (single truth: only its own record decides)
                        if _receipt_needs_review(session, record_metadata.get("forwarding_receipt_id")):
                            extracted_item["_needs_review"] = True
                        extracted_item["_review_reasons"] = (
                            structured_review_card_lines(semantic_projection.get("structured_review") or {}, include_terms=False)
                            + _receipt_review_reasons(session, record_metadata.get("forwarding_receipt_id"))
                        )
                        extracted_item["_entry_note"] = _receipt_entry_note(session, record_metadata.get("forwarding_receipt_id"))
                        _closed, _warn = closed_label_and_warnings(record, semantic_projection)
                        _mt = (record or {}).get("raw_text") or ""
                        _rt = ""
                        if not _closed:
                            # The manifest record may not carry the text; the stored receipt always does.
                            try:
                                _rid = record_metadata.get("forwarding_receipt_id")
                                _rcp = session.get(HistoricalForwardReceipt, int(_rid)) if _rid is not None else None
                                _rt = getattr(_rcp, "raw_text", None) or ""
                                _closed = classify_closed_result(_rt)
                            except Exception as exc:  # display only, never blocks the card
                                log.warning("closed-result fallback failed (%s)", type(exc).__name__)
                        # Counts only (no text): why a closed-trade card does or does not carry its label.
                        log.warning("closed-result label: manifest_len=%s receipt_len=%s marker_in_manifest=%s marker_in_receipt=%s found=%s",
                                    len(_mt), len(_rt), bool(re.search(r"trade\s*closed|final\s*close|net\s*result", _mt, re.I)),
                                    bool(re.search(r"trade\s*closed|final\s*close|net\s*result", _rt, re.I)), bool(_closed))
                        if _closed:
                            extracted_item["_closed_result"] = _closed
                            closed_result_count += 1
                        extracted_item["_value_warnings"] = _warn
                        extracted_items.append(extracted_item)
                except Exception as _exc:
                    # One broken record must never take down the cards of the others in the same batch.
                    import traceback as _tb
                    _fr = _tb.extract_tb(_exc.__traceback__)[-1]
                    log.error("Finalize record skipped: error_type=%s at=%s:%s receipt_id=%s", type(_exc).__name__, _fr.filename.rsplit('/', 1)[-1], _fr.lineno, (record.get('metadata') or {}).get('forwarding_receipt_id'))
                    partial_count += 1
                    continue
            forwarding_service = HistoricalForwardingService()
            auto_progression = forwarding_service.auto_progress_canonical_batch(
                session,
                batch_id=batch_id,
            )
            progression_items = auto_progression.get("items") or []
            log.warning(
                "Historical auto progression finalized batch=%s status=%s progressed=%s review_required=%s failed=%s items=%s replay_statuses=%s",
                batch_id,
                auto_progression.get("status"),
                auto_progression.get("progressed"),
                auto_progression.get("review_required"),
                auto_progression.get("failed"),
                len(progression_items),
                [str(item.get("replay_status") or item.get("status") or "UNKNOWN") for item in progression_items],
            )
            log.warning(
                "Historical progression item diagnostics batch=%s details=%s",
                batch_id,
                [
                    {
                        "receipt_id": item.get("receipt_id"),
                        "status": item.get("status"),
                        "reason": item.get("reason"),
                        "replay_status": item.get("replay_status"),
                    }
                    for item in progression_items
                ],
            )
            auto_by_receipt = {
                int(item["receipt_id"]): item
                for item in (auto_progression.get("items") or [])
                if item.get("receipt_id") is not None
            }
            target_reports = {key: item["target_study"] for key, item in auto_by_receipt.items() if isinstance(item.get("target_study"), dict)}
            progression_items = [item for item in progression_items if item.get("receipt_id") not in target_reports]
            for item in extracted_items:
                receipt_id = item.get("_receipt_id")
                try:
                    receipt_id = int(receipt_id) if receipt_id is not None else None
                except (TypeError, ValueError):
                    receipt_id = None
                replay = auto_by_receipt.get(receipt_id)
                if replay:
                    item["_replay"] = replay
            _label_possible_duplicates(session, extracted_items)
            batch = session.get(HistoricalImportBatch, batch_id)
            metadata = dict(batch.metadata_json or {}) if batch else {}
            metadata["parser_preview"] = {
                "parsed_count": parsed_count,
                "partial_count": partial_count,
                "assets": parsed_assets,
                "replay_status": (
                    "REPLAYED" if auto_progression.get("progressed") and not auto_progression.get("failed") else
                    "REPLAY_PENDING" if auto_progression.get("review_required") else
                    "REPLAY_FAILED" if auto_progression.get("failed") else
                    "REPLAY_PENDING" if parsed_count else "NOT_PARSED"
                ),
                "auto_progression": {
                    **{k: v for k, v in auto_progression.items() if k not in ("items", "channel_message_cohort")},
                    "items": [
                        {k: v for k, v in item.items() if k not in ("channel_message_classification", "claim_comparison")}
                        for item in progression_items
                    ],
                },
                "financial_outcome_status": dict(financial_outcome_status),
                "financial_outcome_warnings": dict(financial_outcome_warnings),
                "replay_gate_status": dict(replay_gate_status),
                "replay_gate_reasons": dict(replay_gate_reasons),
                "review_actions_by_mode": review_actions_by_mode,
            }
            metadata["temporal_summary"] = {
                "modes": dict(temporal_modes),
                "routes": dict(temporal_routes),
                "reason_codes": dict(temporal_reasons),
                "min_age_seconds": min(temporal_ages) if temporal_ages else None,
                "max_age_seconds": max(temporal_ages) if temporal_ages else None,
            }
            metadata["intake_status"] = "DRY_RUN"
            metadata["auto_batch_finalized"] = True
            if batch:
                batch.metadata_json = metadata
            target_text = "\n\n".join(_target_study_display(report) for report in list(target_reports.values())[:3])
            if len(target_reports) > 3:
                target_text += f"\nدراسات أهداف إضافية في السجل: {len(target_reports) - 3}."
            claim_text = _historical_claim_study_display(auto_by_receipt.values())
            if target_reports and len(target_reports) == preview.total_records:
                return target_text + _intake_trace_suffix(getattr(preview, "trace_ref", None)), None, []
            # The user-facing historical result is informational and direct. Core
            # progression already runs in the background; owner commands must not
            # leak into this card or block the user's result.
            allowed_actions = {"DISMISS"}
            watch_offer = _watch_offer_for_single_card(
                session, parsed_results if preview.total_records == 1 else [], None,
                progression_item=(progression_items[0] if len(progression_items) == 1 else None),
            ) if _follow_allowed(progression_items) else None
            if watch_offer is not None:
                allowed_actions = watch_card_actions(watch_offer)   # M3: the explicit second choice (v4.1 4d-1); no default, nothing is created until one is pressed
                if batch:
                    batch.metadata_json = {**dict(batch.metadata_json or {}), "watch_offer": watch_offer,
                                           "card_issued_at": datetime.now(timezone.utc).isoformat()}   # policy slice A: the 30-minute card validity counts from the card's issue
            source_label = metadata.get("source_title") or "المصدر"
            if _edit_allowed(progression_items):
                edit_offer = _edit_offer_for_single_card(
                    session, parsed_results if preview.total_records == 1 else [], source_label,
                    semantic_review=_semantic_review_block(progression_items[0]),
                    expected_receipt_id=(progression_items[0].get("receipt_id") or 0))
                if edit_offer is not None:
                    allowed_actions = ["EDIT", "DISMISS"]
                    if batch:
                        batch.metadata_json = {**dict(batch.metadata_json or {}), "edit_offer": edit_offer}
            complete_offer = _complete_sim_offer_for_single_card(progression_items)
            if complete_offer is not None:
                allowed_actions = [*allowed_actions, "COMPLETE_SIM"]   # ق-9: the manual completion choice rides with whatever else the card offers
                if batch:
                    batch.metadata_json = {**dict(batch.metadata_json or {}), "complete_sim_offer": complete_offer}
            replay_completed = sum(
                1 for item in progression_items
                if str(item.get("replay_status") or "").upper()
                in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}
            )
            replay_failed = sum(
                1 for item in progression_items
                if str(item.get("replay_status") or "").upper()
                in {"FAILED", "REPLAY_FAILED", "PROVIDER_UNAVAILABLE", "PARTIAL_WINDOW"}
            )
            replay_pending = max(0, len(progression_items) - replay_completed - replay_failed)
            summary_data = {
                "source_title": source_label,
                "total_records": preview.total_records,
                "processed_records": preview.total_records,
                "complete_records": parsed_count,
                "incomplete_records": partial_count,
                "unavailable_records": preview.rejected_records,
                "duplicate_records": preview.duplicate_records,
                "replay_status": auto_progression.get("status"),
                "replay_cycle_completed": bool(auto_progression.get("cycle_completed")),
                "replay_completed_records": replay_completed,
                "replay_failed_records": replay_failed,
                "replay_pending_records": replay_pending,
                "replay_market_assumed_records": sum(1 for item in progression_items if item.get("market_assumed")),
                "closed_result_records": closed_result_count,
            }
            summary_contract = _c_contract_for_batch(session, batch_id, items=auto_progression.get("items") or ())
            callback_factory = lambda action: f"{PREVIEW_ACTION_PREFIX}:{batch_id}:{action}"
            if preview.total_records == 1 and len(parsed_results) == 1:
                single_data, single_record, single_status = parsed_results[0]
                single_metadata = single_record.get("metadata") or {}
                temporal_decision = single_metadata.get("temporal_decision") or {}
                single_receipt_id = single_metadata.get("forwarding_receipt_id")
                try:
                    single_receipt_id = int(single_receipt_id) if single_receipt_id is not None else None
                except (TypeError, ValueError):
                    single_receipt_id = None
                replay_result = auto_by_receipt.get(single_receipt_id)
                log.warning(
                    "Historical single card binding batch=%s receipt=%s matched=%s item_count=%s",
                    batch_id,
                    single_receipt_id,
                    bool(replay_result),
                    len(progression_items),
                )
                if replay_result is None:
                    progression_items = auto_progression.get("items") or []
                    if len(progression_items) == 1:
                        replay_result = progression_items[0]
                    else:
                        overall_replay_status = str(auto_progression.get("status") or "").upper()
                        if overall_replay_status:
                            replay_result = {
                                "replay_status": overall_replay_status,
                                "status": overall_replay_status,
                                "reason": auto_progression.get("reason"),
                            }
                semantic_review = _semantic_review_block(replay_result or {})
                review_projection = single_metadata.get("semantic_projection") or {}
                summary_view = _build_auto_single_result_card(
                    single_data,
                    temporal_route=temporal_decision.get("route"),
                    source_timestamp=single_metadata.get("source_message_timestamp") or single_metadata.get("source_timestamp"),
                    source_title=single_metadata.get("source_title") or source_label,
                    internal_status=single_status,
                    substatus=(single_status if semantic_review else single_data.get("semantic_status")),
                    provenance={key: review_projection.get(key) for key in
                                ("missing_fields", "conflicting_fields", "structured_review", "market_resolution", "field_evidence", "reading_source", "intake_scope", "intake_read_available")},
                    financial_outcome=single_data.get("financial_outcome"),
                    replay_result=replay_result,
                    allowed_actions=allowed_actions,
                    callback_data_factory=callback_factory,
                    possible_duplicate_of=(extracted_items[0].get("_possible_duplicate_of") if extracted_items else None),
                    needs_review=(semantic_review or bool(extracted_items and extracted_items[0].get("_needs_review"))),
                    review_reasons=tuple((extracted_items[0].get("_review_reasons") if extracted_items else None) or ()),
                    entry_note=(extracted_items[0].get("_entry_note") if extracted_items else None),
                    closed_result=(extracted_items[0].get("_closed_result") if extracted_items else None),
                    value_warnings=tuple((extracted_items[0].get("_value_warnings") if extracted_items else None) or ()),
                )
            elif preview.total_records == 1:
                summary_view = build_single_result_card(
                    {},
                    temporal_route="QUARANTINE",
                    source_timestamp=None,
                    source_title=source_label,
                    internal_status="FAILED",
                    allowed_actions=allowed_actions,
                    callback_data_factory=callback_factory,
                )
            else:
                summary_view = build_batch_summary(
                    summary_data,
                    extracted_items=extracted_items,
                    allowed_actions=allowed_actions,
                    callback_data_factory=callback_factory,
                    contract=summary_contract,
                )
                # Stage 6: a card for every recommendation, in arrival
                # order, each linked by reply to the forwarded batch; the
                # summary above is a count header, never a substitute that
                # hides items behind samples.
                item_cards = []
                # F: one truth from the record — cards ordered by source
                # publication time, never by arrival order.
                _ordered_items = sorted(
                    extracted_items,
                    key=lambda _i: str(_i.get("_source_timestamp") or "9999"))
                for _item in _ordered_items:
                    try:
                        _card = build_single_result_card(
                            _item,
                            temporal_route="HISTORICAL_CANDIDATE",
                            source_timestamp=_item.get("_source_timestamp"),
                            provenance={"structured_review": _item.get("_structured_review") or {}},
                            source_title=source_label,
                            replay_result=_item.get("_replay"),
                            possible_duplicate_of=_item.get("_possible_duplicate_of"),
                            needs_review=bool(_item.get("_needs_review")),
                            review_reasons=tuple(_item.get("_review_reasons") or ()),
                            entry_note=_item.get("_entry_note"),
                            closed_result=_item.get("_closed_result"),
                            value_warnings=tuple(_item.get("_value_warnings") or ()),
                        )
                        item_cards.append(_card.text)
                    except Exception as _card_exc:  # one card never hides the rest
                        log.warning("Batch item card failed batch=%s error_type=%s",
                                    batch_id, type(_card_exc).__name__)
                        item_cards.append("⚠️ تعذر عرض بطاقة هذا العنصر؛ حالته محفوظة في سجل الاستلام.")
            trace_ref = getattr(preview, "trace_ref", None)
            suffix = _intake_trace_suffix(trace_ref)
            appendix = "\n\n".join(part for part in (target_text, claim_text) if part)
            return (summary_view.text + ("\n\n" + appendix if appendix else "") + suffix,
                    summary_view.reply_markup, locals().get("item_cards") or [])

    try:
        text, markup, item_cards = await asyncio.wait_for(asyncio.to_thread(_compute), timeout=FINALIZE_TIMEOUT_SECONDS)
        progress_message_id = _slot.get("progress")
        if progress_message_id:
            edited = await _safe_edit_historical_message(
                context.bot,
                chat_id=chat_id,
                message_id=progress_message_id,
                text=text,
                reply_markup=markup,
            )
        else:
            edited = False
        if not edited:
            await _send_historical_html(context.bot, chat_id=chat_id, text=text, reply_markup=markup, reply_to_message_id=_slot.get("reply_to"))
        # Stage 6/F: every recommendation gets its own linked card after the
        # count summary, ordered by source publication time (the record).
        for _item_card in item_cards:
            await _send_historical_html(context.bot, chat_id=chat_id, text=_item_card,
                                        reply_to_message_id=_slot.get("reply_to"))
    except Exception as exc:
        _cancel.set()  # a still-running worker stops at its next record and rolls back
        log.error("Automatic historical batch finalization failed for batch %s: error_type=%s", batch_id, type(exc).__name__)
        error_text = (
            "⏱ استغرق تجهيز النتيجة أكثر من الحد المسموح، فأُغلقت المعالجة. تم حفظ الرسالة، وإن اكتملت المعالجة لاحقًا سيظهر أثرها في سجل الاستلام. لا تُعد الإرسال قبل مراجعة السجل."
            if isinstance(exc, asyncio.TimeoutError)
            else "⚠️ تعذر تجهيز النتيجة الآن. تم حفظ الرسالة ويمكن إعادة المحاولة لاحقًا."
        )
        progress_message_id = _slot.get("progress")
        if progress_message_id:
            edited = await _safe_edit_historical_message(
                context.bot,
                chat_id=chat_id,
                message_id=progress_message_id,
                text=error_text,
                reply_markup=None,
            )
        else:
            edited = False
        if not edited:
            await context.bot.send_message(chat_id=chat_id, text=error_text, reply_to_message_id=_slot.get("reply_to"), allow_sending_without_reply=True)
        # A card for every saved recommendation even when finalization failed.
        _reason_ar = ("استغرق تجهيز المحاكاة أكثر من الحد المسموح؛ الاستخراج محفوظ ويمكن إعادة المحاولة لاحقًا."
                      if isinstance(exc, asyncio.TimeoutError)
                      else "تعذّر إكمال تجهيز المحاكاة الآن؛ الاستخراج محفوظ ويمكن إعادة المحاولة لاحقًا.")
        for _card_text in await asyncio.to_thread(_fallback_item_cards, batch_id, _reason_ar):
            await _send_historical_html(context.bot, chat_id=chat_id, text=_card_text,
                                        reply_to_message_id=_slot.get("reply_to"))
    finally:
        _auto_slots(context).pop(slot_key, None)
        if correction_receipt_id is None and context.user_data.get(AUTO_BATCH_KEY) == batch_id:
            context.user_data.pop(AUTO_BATCH_KEY, None)




def _historical_claim_study_display(items) -> str:
    rows = []
    labels = {
        "ORIGINAL_NOT_VERIFIED": "لا أصل موثّق لهذا الادعاء داخل الدراسة.",
        "ORIGINAL_COMPARISON_UNAVAILABLE": "الأصل مرتبط، لكن أدلة المقارنة غير كافية أو غير قابلة للمقارنة.",
        "ORIGINAL_CONFIRMS_TARGET": "تؤيد الأدلة المستقلة من الأصل بلوغ الهدف؛ لا تثبت نسبة عائد معلنة.",
        "ORIGINAL_DOES_NOT_CONFIRM_TARGET": "أدلة الأصل تثبت إغلاقاً قبل الهدف المعلن.",
    }
    for item in items:
        status = (item.get("claim_comparison") or {}).get("status")
        if status in labels:
            rows.append(labels[status])
    if not rows:
        return ""
    lines = ["<b>مقارنة الادعاء بالأصل</b>"] + [f"• {line}" for line in rows[:3]]
    if len(rows) > 3:
        lines.append(f"ادعاءات إضافية في الدراسة: {len(rows) - 3}.")
    return "\n".join(lines)


def _target_study_display(report: dict) -> str:
    if report.get("mode") == "RELATIVE_WITH_STOP":
        lines = ["<b>محاكاة هدف نسبي مع وقف</b>"]
        if report.get("stop_price"):
            lines.append("الوقف المكتوب: <code>" + escape(str(report["stop_price"])) + "</code>")
        if report.get("distance_pct"):
            distance = "\u2066" + str(report["distance_pct"]) + "%\u2069"
            lines.append("المسافة المكتوبة من الدخول: <code>" + escape(distance) + "</code>")
    else:
        lines = ["<b>دراسة الأهداف فقط</b>", "لا وقف مذكور: الخطر غير محدّد. لا تدخل النتيجة في الإصابة الكاملة أو الأداء."]
    if report.get("entry_price"):
        lines.append("الدخول المثبت: <code>" + escape(str(report["entry_price"])) + "</code>")
    if report.get("status") == "ENTRY_NOT_OBSERVED":
        lines.append("لم يُرصد دخول في النافذة المتاحة.")
    elif report.get("status") != "MEASURED":
        lines.append("لا تتوفر أدلة شموع مكتملة تكفي لقياس الأهداف في هذه النافذة.")
    status = {"OBSERVED": "رُصد الهدف بعد الدخول", "ORDER_UNVERIFIABLE": "ترتيب الدخول والهدف غير مثبت",
              "NOT_OBSERVED_IN_WINDOW": "لم يُرصد في النافذة", "INVALID_FOR_VERIFIED_FILL": "لا يصلح لسعر الدخول المثبت",
              "STOP_BEFORE_TARGET": "بلغ الوقف قبل الهدف"}
    for row in report.get("targets") or []:
        label = status.get(row.get("status"), "غير قابل للتحقق")
        price = " <code>" + escape(str(row["price"])) + "</code>" if row.get("price") else ""
        lines.append("• الهدف " + escape(str(row.get("index"))) + price + ": " + label)
    return "\n".join(lines)


def _json_safe_reading(data) -> dict:
    """The engine-checked reading (local or AI) as JSON-safe plain values, for the receipt and the result card."""
    from decimal import Decimal

    def conv(v):
        if isinstance(v, Decimal):
            text = format(v, "f")
            return text.rstrip("0").rstrip(".") if "." in text else text
        if isinstance(v, dict):
            return {str(k): conv(x) for k, x in v.items() if isinstance(k, (str, int))}
        if isinstance(v, (list, tuple)):
            return [conv(x) for x in v]
        if isinstance(v, (str, int, float, bool)) or v is None:
            return v
        return str(v)

    keep = ("asset", "side", "entry", "stop_loss", "targets", "market", "leverage", "unit_fix",
            "entry_levels", "entry_high", "entry_kind", "stop_close")  # weighted levels are plan values, never dropped
    return {k: conv((data or {}).get(k)) for k in keep if (data or {}).get(k) not in (None, "", [])}


READING_STATUS = "READING"  # card label state: read from the post, not verified against the market or the source


def _card_data_with_reading(parsed_data: dict, materialized_data: dict, reading: dict, semantic_status: str) -> dict:
    """What the result card shows. The reading that routing accepted (the AI reading where the AI read the post, the
    checked local reading otherwise) is PRIMARY and is the only source of the trade fields (asset, side, entry, stop,
    targets, leverage): sources are never mixed. Only the non-trade market field may come from the projection. The
    card is marked READING (needs review), never as verified."""
    if not reading:
        return parsed_data
    merged = dict(reading)
    market = (materialized_data or {}).get("market")
    if market and not merged.get("market"):
        merged["market"] = market
    if not merged.get("market") and parsed_data.get("market"):
        # A duplicate notice carries the stored signal's market and no projection; the reading (routing record) has no
        # market key, so without this the card says "unspecified" for a market the first card showed.
        merged["market"] = parsed_data["market"]
    high = (materialized_data or {}).get("entry_high")
    if high and not merged.get("entry_high") and not merged.get("entry_levels") and str((materialized_data or {}).get("entry")) == str(merged.get("entry")):
        merged["entry_high"] = high  # same entry in both sources: the stated range's second price is display-only
    if (materialized_data or {}).get("stop_close") and not merged.get("stop_close"):
        merged["stop_close"] = materialized_data["stop_close"]
    merged["semantic_status"] = READING_STATUS
    return merged


def _mark_market_assumption(parsed_data: dict, semantic_projection: dict) -> dict:
    """The card never shows a market the message did not state as if it were stated. When the market is absent, or came
    from the intake policy default, it is shown with an 'assumed' label (market_source=ASSUMED). Same rule for first
    cards and duplicate notices so both show the same thing."""
    if not isinstance(parsed_data, dict) or not parsed_data:
        return parsed_data
    resolution = (semantic_projection or {}).get("market_resolution") or {}
    source = str(resolution.get("source") or "").upper()
    market = parsed_data.get("market")
    if semantic_projection.get("reading_source") in {"ai", "local_fallback"}:
        market = (semantic_projection.get("canonical") or {}).get("market")
        parsed_data = {**parsed_data, "market": market}
    if source == "INFERRED_FROM_LEVERAGE":
        return {**parsed_data, "market": "FUTURES", "market_source": "INFERRED_LEVERAGE"}
    if source == "EXPLICIT" and resolution.get("note") == "SPOT_WITH_LEVERAGE":
        parsed_data = {**parsed_data, "market_leverage_conflict": True}
    if market and source == "EXPLICIT":
        if str(resolution.get("stated_in") or "").upper() == "IMAGE" and parsed_data.get("market_source") != "IMAGE":
            return {**parsed_data, "market_source": "IMAGE"}  # the card says the market was read from the image
        return parsed_data
    if market and source != "POLICY_DEFAULT" and parsed_data.get("market_source") != "ASSUMED":
        return parsed_data  # stated by the reading itself (the image or text carried it)
    if not market:
        return parsed_data  # nothing was stated and no policy default exists: the card shows "unspecified", never a made-up market
    out = dict(parsed_data)
    out["market_source"] = "ASSUMED"
    return out


def _all_empty(data) -> bool:
    d = data or {}
    return not (d.get("asset") or d.get("side") or d.get("entry") is not None or d.get("stop_loss") is not None or d.get("targets"))


def conditional_analysis_card(caption, analysis) -> str:
    """Review card for conditional technical analysis (phase-10 ARK): what was
    understood, the undefined condition named, no entry/stop invented, no
    activation, no performance, not saved as a recommendation."""
    from html import escape as _esc
    analysis = analysis if isinstance(analysis, dict) else {}
    lines = ["تحليل فني مشروط — بطاقة مراجعة", ""]
    if analysis.get("asset"):
        lines.append(f"الأصل كما قُرئ: {_esc(str(analysis['asset']))}")
    if analysis.get("summary"):
        lines.append(f"ما فُهم: {_esc(str(analysis['summary']))}")
    if caption:
        lines.append(f"التعليق كما كُتب: {_esc(str(caption)[:500])}")
    if analysis.get("condition"):
        lines.append(f"الشرط كما كُتب: {_esc(str(analysis['condition']))}")
    else:
        lines.append("شرط الثبات/التحقق غير معرّف في الرسالة بمستوى سعر أو إطار زمني.")
    lines += [
        "لا دخول مذكور ولا وقف خسارة مذكور، فلا خطة قابلة للتنفيذ أو المحاكاة.",
        "لا تفعيل ولا أداء يُحسب لهذا التحليل، ولم يُحفظ كتوصية.",
    ]
    return "\n".join(lines)


async def _reject_unstaged(message, outcome: str, failure_class=None, text_not_signal: bool = False,
                           *, diagnostic=None, diagnostic_reason="UNSTAGED_OTHER") -> None:
    if outcome == PROVIDER_FAILURE:
        if failure_class in ("AI_PROVIDER_UNAVAILABLE", "AI_PROVIDER_RATE_LIMITED"):
            reason = "خدمة الذكاء الاصطناعي مشغولة مؤقتًا"
        else:
            reason = "خدمة التحليل غير متاحة"
        extra = " نص الرسالة لا يحتوي توصية، لكن لم أتمكن من قراءة الصورة." if text_not_signal else ""
        text = f"⚠️ تعذّر تحليل الرسالة الآن ({reason}).{extra} لم يُحفظ شيء. أعد إرسالها بعد دقائق."
    elif failure_class == "AI_MULTIPLE_SIGNALS":
        text = "ℹ️ هذه الرسالة تحتوي أكثر من توصية. أرسل كل توصية في رسالة منفصلة لأقرأها وتُضاف. لم يُحفظ شيء."
    else:
        text = "ℹ️ هذه الرسالة لا تحتوي توصية تداول قابلة للتحليل. لم يُحفظ شيء."
    if diagnostic is not None:
        await diagnostic.reply(message, text, diagnostic_reason)
    else:
        await message.reply_text(text, reply_parameters=ReplyParameters(
            message_id=message.message_id, allow_sending_without_reply=True,
        ))


_CONTROLLED_ERRORS = (HistoricalSignalValidationError, HistoricalOwnerReviewError, HistoricalEvidenceIngestionError)
_SAFE_MESSAGE = re.compile(r"[A-Za-z0-9_ .,'()-]{1,100}")
_REJECTED_FALLBACK = "تعذّر تنفيذ الطلب. تحقق من المدخلات وحاول مرة أخرى."


def _safe_rejection_text(exc: BaseException) -> str:
    """User-facing text for a rejected historical command.

    Only the exact controlled domain error types may show their own message, and only when it is a short plain
    sentence (no URL, colon, slash, at-sign or newline, which excludes tokens, DSNs and driver text). A bare
    ValueError (parse or driver errors) and every other message get the fixed fallback.
    """
    if type(exc) in _CONTROLLED_ERRORS:
        message = str(exc)
        if _SAFE_MESSAGE.fullmatch(message):
            return message
    return _REJECTED_FALLBACK


def _price_text(v) -> str:
    from decimal import Decimal
    try:
        d = v.get("price") if isinstance(v, dict) else v
        if isinstance(d, (int, float, Decimal)) or (isinstance(d, str) and d.strip()):
            text = format(Decimal(str(d)), "f")
            return text.rstrip("0").rstrip(".") if "." in text else text
    except Exception as exc:
        log.warning("Price text not formatted: error_type=%s", type(exc).__name__)
    return "-"


def checked_reading(data):
    """The reading shown for a message with no channel: the same fixed schema as the ai-service (asset text, side
    LONG/SHORT, finite numbers, targets a list of numbers or {price}); anything else is not shown. Returns a clean dict
    or None."""
    import math
    from decimal import Decimal

    if not isinstance(data, dict):
        return None

    def num(v):
        if isinstance(v, bool) or v is None:
            return None
        try:
            d = Decimal(str(v.get("price") if isinstance(v, dict) else v))
        except Exception:
            return None
        return d if d.is_finite() else None

    out = {}
    asset = data.get("asset")
    if asset not in (None, ""):
        if not isinstance(asset, str) or not re.fullmatch(r"[A-Za-z0-9/_\-]{2,20}", asset.strip()):
            return None
        out["asset"] = asset.strip().upper()
    side = data.get("side")
    if side not in (None, ""):
        side = {"LONG": "LONG", "BUY": "LONG", "شراء": "LONG", "SHORT": "SHORT", "SELL": "SHORT", "بيع": "SHORT"}.get(str(side).strip().upper())
        if side is None:
            return None
        out["side"] = side
    for key in ("entry", "stop_loss"):
        if data.get(key) not in (None, ""):
            d = num(data[key])
            if d is None:
                return None
            out[key] = d
    targets = data.get("targets")
    if targets not in (None, ""):
        if not isinstance(targets, list):
            return None
        clean = []
        for t in targets:
            d = num(t)
            if d is None:
                return None
            clean.append(d)
        out["targets"] = clean
    return out if not _all_empty(out) else None


async def _reply_chart_levels(message, db_session, db_user, reply, forwarded_input, context=None) -> None:
    """Lab-only: show the image levels with plausibility and store an isolated CHART_LEVELS record.
    Never stages, replays or executes. Idempotent per delivered message (reviewer MEDIUM 3): a redelivery
    writes no second record and sends no second card. Any other failure propagates to the caller, which
    rolls back and falls to the plain no-signal verdict."""
    from capitalguard.application.services.chart_plausibility import evaluate_chart_plausibility
    from capitalguard.application.services.chart_levels_card import build_chart_levels_card, build_record_blobs

    levels = reply.get("chart_levels") or {}
    # Reviewer LOW 4: no timestamp => UNVERIFIABLE, never "now" (an old chart must not meet today's price).
    as_of = getattr(forwarded_input, "source_message_timestamp", None)
    plaus = await evaluate_chart_plausibility(levels, as_of, price_service=PriceService())
    levels_blob, plaus_blob = build_record_blobs(levels, plaus)
    if not _write_chart_levels_record(
        db_session,
        chat_id=message.chat_id,
        message_id=message.message_id,
        telegram_user_id=getattr(db_user, "telegram_user_id", None),
        levels_blob=levels_blob,
        plausibility_blob=plaus_blob,
    ):
        return  # already recorded for this delivered message: no second card
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    if context is not None and tsh._is_analyst_user(None, db_user):
        # Analyst: the same draft card as a typed recommendation (review, edit buttons, blockers). Only values the
        # chart printed with a role word are filled; nothing is guessed, and approval stays closed until complete.
        preview = tsh.build_preview_from_chart_levels(levels, plaus, message.message_id, getattr(message, "date", None))
        await tsh.send_creation_preview(message, context, preview,
            reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
        return
    await message.reply_text(
        build_chart_levels_card(levels, plaus),
        reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
    )


def _write_chart_levels_record(db_session, *, chat_id, message_id, telegram_user_id, levels_blob, plausibility_blob) -> bool:
    """False = already recorded (idempotent). The write sits in a SAVEPOINT so a unique conflict rolls back
    only this record, never anything else pending in the handler's transaction."""
    from sqlalchemy.exc import IntegrityError

    from capitalguard.infrastructure.db.models import ChartLevelsRecord

    if db_session.query(ChartLevelsRecord).filter_by(chat_id=chat_id, message_id=message_id).first() is not None:
        return False
    try:
        with db_session.begin_nested():
            db_session.add(ChartLevelsRecord(
                chat_id=chat_id, message_id=message_id, telegram_user_id=telegram_user_id,
                levels_blob=levels_blob, plausibility_blob=plausibility_blob,
            ))
            db_session.flush()
    except IntegrityError:
        return False  # unique (chat_id, message_id) backstop: a concurrent duplicate already recorded it
    return True


def unverified_reading_text(data) -> str:
    """Reply for a signal that has no verifiable channel origin (typed text, a typed photo, a hidden-origin forward).
    It is shown as a reading only: nothing is staged, replayed or executed, so it never goes through the channel card
    (which needs a source and printed an empty card)."""
    d = data or {}
    side = str(d.get("side") or "").upper()
    side_txt = {"LONG": "شراء (LONG)", "SHORT": "بيع (SHORT)"}.get(side, "-")
    targets = d.get("targets") or []
    t_txt = "  ".join(f"{i}) {_price_text(t)}" for i, t in enumerate(targets, 1)) or "-"
    return (
        "📌 قراءة التوصية (رسالة بلا مصدر قناة موثّق)\n"
        f"الأصل: {d.get('asset') or '-'}\n"
        f"الاتجاه: {side_txt}\n"
        f"الدخول: {_price_text(d.get('entry')) if d.get('entry') is not None else '-'}\n"
        f"وقف الخسارة: {_price_text(d.get('stop_loss')) if d.get('stop_loss') is not None else '-'}\n"
        f"الأهداف: {t_txt}\n\n"
        "هذه قراءة فقط: لم تُحفظ كتوصية ولم تُنفّذ. للتحليل والمحاكاة الكاملة أعد توجيه الرسالة من القناة نفسها."
    )


def current_price_entry_review_text(data) -> str:
    """One precise review notice for a chart photo whose caption says 'enter at the current price': the entry number in
    the reading was estimated from the picture, not written by the analyst, so no simulation is run on it (owner
    59212842: an entry without a stated price is never simulated or guessed)."""
    d = checked_reading(data) or {}
    targets = d.get("targets") or []
    t_txt = "  ".join(f"{i}) {_price_text(t)}" for i, t in enumerate(targets, 1)) or "-"
    side = {"LONG": "شراء (LONG)", "SHORT": "بيع (SHORT)"}.get(str(d.get("side") or "").upper(), "-")
    return (
        "⚠️ تحتاج الرسالة مراجعة: الدخول «بالسعر الحالي» بلا سعر مكتوب.\n"
        "الأرقام التالية قُرئت من الشارت (غير مؤكدة):\n"
        f"الأصل: {d.get('asset') or '-'} | الاتجاه: {side}\n"
        f"وقف الخسارة: {_price_text(d.get('stop_loss')) if d.get('stop_loss') is not None else '-'}\n"
        f"الأهداف: {t_txt}\n"
        "لم تُنشأ توصية ولم تُشغّل محاكاة. أعد إرسال الرسالة مع سعر الدخول مكتوباً."
    )


async def market_entry_price(raw_text, post_time, symbols=None, market=None):
    """The market entry for a post whose entry is the current price: the open of the decision candle (first candle at or
    after the post time). The AI reading's market (``market``) is the only candle market
    requested — another market's candle is never silently substituted for it. With no reading market the
    historical order stands unchanged: FUTURES first then SPOT (the replay's series order).
    None when no candle can be found."""
    if post_time is None:
        return None
    stated = (str(market).strip().upper() or None) if market is not None else None
    if stated is not None and stated not in ("FUTURES", "SPOT"):
        return None
    markets = (stated,) if stated else ("FUTURES", "SPOT")
    import asyncio
    from datetime import timedelta
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
    provider = BinanceHistoricalOhlcvProvider()
    for symbol in (symbols or market_entry_mod.candidate_symbols(raw_text)):
        for market in markets:
            try:
                candles, _endpoint, _coverage = await asyncio.to_thread(
                    provider.fetch_with_coverage, asset=symbol, market=market, interval="1m",
                    start=post_time, end=post_time + timedelta(minutes=4), limit=10)
            except Exception as exc:
                log.info("market entry candle not available: market=%s error_type=%s", market, type(exc).__name__)
                continue
            found = market_entry_mod.resolve_market_entry_candle(candles, post_time)
            if found:
                return {"price": format(found[0], "f"), "source": found[1], "asset": symbol, "market": market,
                        "at": post_time.isoformat(), "candle_at": found[2].isoformat()}
    return None


async def market_entry_price_waiting(raw_text, post_time, attempts=4, pause=20, symbols=None, market=None):
    """A fresh post has no decision candle yet (it opens up to a minute after the post). Wait for it, a few bounded tries,
    only when the post is recent; an old post is looked up once. ``market`` (the AI reading's market)
    restricts every try to that candle market; absent, the historical order is unchanged."""
    import asyncio
    from datetime import datetime, timezone
    found = await market_entry_price(raw_text, post_time, symbols=symbols, market=market)
    if found or post_time is None:
        return found
    pt = post_time if post_time.tzinfo else post_time.replace(tzinfo=timezone.utc)
    for _ in range(attempts - 1):
        if (datetime.now(timezone.utc) - pt).total_seconds() > 300:
            break
        await asyncio.sleep(pause)
        found = await market_entry_price(raw_text, post_time, symbols=symbols, market=market)
        if found:
            return found
    return None


async def _accept_confirmed_correction(context, message, db_session, db_user, details, correction_request_id,
                                       *, binding, values):
    from capitalguard.application.services.historical_confirmed_correction import (
        bind_source, confirmed_record, store_confirmation,
    )
    from capitalguard.interfaces.telegram.text_signal_handler import correction_blockers

    blockers = correction_blockers(values) if isinstance(values, dict) else ["لا توجد قراءة مصححة مؤكدة."]
    if blockers:
        await message.reply_text(blockers[0])
        return {"accepted": False}
    try:
        batch, receipt, revision = bind_source(
            db_session, binding=binding, owner_id=db_user.id,
            receiver_chat_id=message.chat_id, source_chat_id=details["source_chat_id"],
            source_message_id=details["source_message_id"], source_time=details["source_timestamp"], nowait=True)
        if not HistoricalForwardingService()._canonical_auto_batch(db_session, batch):
            raise ValueError("Original batch cannot reach the replay gate")
        _, created = store_confirmation(db_session, batch=batch, receipt=receipt, revision=revision,
                                        owner_id=db_user.id, request_id=correction_request_id,
                                        record=confirmed_record(values))
    except ValueError:
        await message.reply_text("تعذّر ربط التصحيح بالأصل الموثّق لهذه الرسالة.")
        return {"accepted": False}
    if created and values.get("edit_batch_id") == batch.id:
        record_forward_edit(db_session, db_user, values)
    batch_id, receipt_id = batch.id, receipt.id

    async def present_correction():
        await _queue_direct_intake_result(context, message, batch_id, correction_request_id=correction_request_id,
                                          correction_receipt_id=receipt_id)

    if not queue_telegram_after_commit(db_session, present_correction):
        await present_correction()
    return {"accepted": True, "duplicate": not created, "batch_id": batch_id, "receipt_id": receipt_id,
            "correction_request_id": correction_request_id}


@uow_transaction
@require_active_user
async def direct_historical_forward_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db_session,
    db_user,
    **kwargs,
):
    """Frictionless default: any genuine private channel forward becomes historical staging."""
    # When this delivery is a corrected-draft confirm, the caller mints the correction
    # request identity; it is carried into the result job's data and echoed in the
    # duplicate acknowledgement so only this request can acknowledge that draft.
    _raw_request_id = kwargs.get("correction_request_id")
    correction_request_id = _raw_request_id if isinstance(_raw_request_id, str) and _raw_request_id else None
    message = update.message
    if not message or not update.effective_chat or update.effective_chat.type != "private":
        return

    details = _origin_details(message)
    if correction_request_id:
        return await _accept_confirmed_correction(
            context, message, db_session, db_user, details, correction_request_id,
            binding=kwargs.get("original_source"), values=kwargs.get("corrected_reading"))
    # Owner surface restriction shown in private with its text and reason.
    try:
        from capitalguard.application.services import owner_controls as _oc
        _role = "admin" if getattr(db_user, "is_admin", False) else (
            "analyst" if str(getattr(getattr(db_user, "user_type", None), "value", getattr(db_user, "user_type", ""))).upper() == "ANALYST" else "trader")
        if not _oc.role_allowed("historical_intake", _role, db_session):
            _ctl = _oc.effective("historical_intake", db_session)
            from capitalguard.interfaces.telegram.private_face import owner_restriction_text
            await message.reply_text(owner_restriction_text(_ctl["label"], _ctl["reason"]))
            return
    except Exception as _oc_exc:
        if type(_oc_exc).__name__ == "OwnerControlUnavailable":
            await message.reply_text("تعذّرت قراءة قيد المالك المحفوظ الآن؛ لم تُعالج الرسالة ولم يُفترض فتح أو تقييد. أعد المحاولة بعد قليل.")
            return
        log.warning("owner surface gate failed error_type=%s", type(_oc_exc).__name__)
    forwarded_input = _forwarded_input(message, user_id=db_user.id, details=details)
    direct_study_batch = _reusable_auto_batch(context)
    history_batch = db_session.get(HistoricalImportBatch, direct_study_batch) if direct_study_batch else None
    history_scope = bool(
        history_batch and history_batch.requested_by_user_id == db_user.id and history_batch.status == "STAGING"
        and history_batch.source_kind == HistoricalForwardingService.SOURCE_KIND
        and (history_batch.metadata_json or {}).get("mode") == "AUTO"
        and (history_batch.metadata_json or {}).get("source_chat_id") == details["source_chat_id"]
        and isinstance(details.get("origin"), MessageOriginChannel)
        and not (forwarded_input.metadata or {}).get("media")
    )
    preauthorized_auto_study = bool(
        not history_scope and isinstance(details.get("origin"), MessageOriginChannel)
        and not (forwarded_input.metadata or {}).get("media") and forwarded_input.raw_text
        and FrictionlessIngestionService().preauthorized_study_source(db_session, message=forwarded_input) is not None
    )
    if HistoricalForwardingService().is_finished_single_redelivery(db_session, forwarded_input):
        # A previous SINGLE transaction already owns this exact receiver update.
        # Do not read, stage, finalize or send a second result through Direct.
        return
    diagnostic = ForwardDiagnostic(
        channel_origin=isinstance(details.get("origin"), MessageOriginChannel),
        immediate=RETRY_STATE.get() is None,
    )
    decision = None
    ai_url = None
    live_rec = None
    if not forwarded_input.raw_text and not ((forwarded_input.metadata or {}).get("media") or {}).get("file_id"):
        # Nothing to read (sticker, poll, voice, a file without a caption): say so once. Never stage an empty receipt,
        # never discover a source for it, and never leave the trader without an answer.
        if verdict_already_sent(db_session):
            return
        mark_retry_done(db_session)
        await diagnostic.reply(message,
            "ℹ️ لا يوجد في هذه الرسالة نص ولا صورة لأقرأها. أعد توجيه التوصية كنص أو كصورة. لم يُحفظ شيء.",
            "EMPTY_FORWARD",
        )
        return
    if single_truth_live() and ((forwarded_input.metadata or {}).get("media") or {}).get("file_id"):
        # Reviewer gate B: the unified reader is text-only for now. Never run the old image path and never stage a
        # caption-only reading: refuse plainly, nothing is saved, and a retry job (if any) ends here.
        if verdict_already_sent(db_session):
            return
        mark_retry_done(db_session)
        await diagnostic.reply(message, "⚠️ قراءة صور التوصيات بنمط القراءة الموحّدة غير جاهزة بعد. لم يُحفظ شيء؛ أرسل نص التوصية فقط.", "IMAGE_UNSUPPORTED_READER")
        return
    if forwarded_input.raw_text:
        ai_url = os.getenv("AI_SERVICE_URL")
        if single_truth_live() and not ai_url:
            # SINGLE_TRUTH set but the reader is not configured: a visible honest state, never a silent parser fallback.
            decision = RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "single_truth", {}, "SINGLE_TRUTH_NOT_CONFIGURED")
        elif single_truth_live() and ai_url:
            # SINGLE TRUTH (HISTORICAL_AI_ROUTING_MODE=SINGLE_TRUTH): the AI reading is the only
            # record. The checker verifies it and re-asks the AI; the local parser does not run at all, so no
            # parser value can be merged or compared. Provider failure = pending (bounded retry queue).
            decision, live_rec = await route_text_single_truth(forwarded_input.raw_text, make_reader_call(db_user.id), db_user.id)
            if live_rec is None and decision.stage:
                live_rec = {"mode": _ST_MODE, "needs_review": True, "reasons": []}
        else:
            # Owner order 50594998: AI is the only reader. The local rules reader never runs; an AI failure is deferred
            # (waiting card + sweeper retry), never answered with a rules reading.
            if not ai_url:
                decision = RoutingDecision(PROVIDER_FAILURE, False, "UNPARSED", "ai_service", {}, "AI_PROVIDER_UNAVAILABLE")
                live_rec = None
            else:
                _study = {"historical_study": True} if history_scope or preauthorized_auto_study else {}
                reading_context = dict(_study)
                if (isinstance(details.get("origin"), MessageOriginChannel) and details.get("source_chat_id") is not None
                        and details.get("source_message_id") is not None and not (forwarded_input.metadata or {}).get("media")):
                    # Context for the existing historical reader, not a change to its verdict or a source grant.
                    reading_context["direct_historical_text"] = True
                _call, _model_info = make_ai_first_call(make_http_ai_call(ai_url, db_user.id, ai_only=True, **reading_context))
                decision, _unread = await route_text_ai_first_verified(
                    NO_LOCAL, forwarded_input.raw_text, _call, retain_missing_stop=bool(reading_context.get("direct_historical_text")), **_study)
                diagnostic.read("text", decision.outcome, decision.failure_class)
                _market_entry = None
                _d = decision.data if isinstance(decision.data, dict) else {}
                from capitalguard.application.services.historical_structured_review import source_review
                _structure_hold = source_review({"final_reading": _d}, forwarded_input.raw_text)["issues"]
                if (decision.stage and details.get("source_chat_id") is not None and not _structure_hold
                        and _d.get("entry") is None and str(_d.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}):
                    # The model decides (register D04, removal plan 59996907): entry at the current price with no number.
                    # No text regex: the reading says MARKET/ZONE, and only then is the post-time candle price fetched.
                    _asset = str(_d.get("asset") or "").upper()
                    # The AI reading's market is the only candle market requested
                    # (owner correction: AI alone interprets; no deterministic
                    # selector re-reads the text). No reading market keeps the
                    # historical FUTURES-then-SPOT order inside the fetch.
                    _reading_market = str(_d.get("market") or "").strip().upper()
                    _found = await (market_entry_price_waiting if not (forwarded_input.metadata or {}).get("media") else market_entry_price)(forwarded_input.raw_text, forwarded_input.source_message_timestamp, symbols=[_asset] if _asset else None, market=_reading_market if _reading_market in {"SPOT", "FUTURES"} else None)
                    if _found and str(_found["asset"]).upper() == _asset:
                        _market_entry = _found
                        if str(_d.get("entry_kind") or "").upper() == "ZONE" and _d.get("entry_high") not in (None, ""):
                            _market_entry["zone_to"] = str(_d["entry_high"])  # the model read the zone's far edge
                        _d["entry"] = _market_entry["price"]
                        from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService
                        _rep = FinancialConsistencyService().check(side=_d.get("side"), entry=_d["entry"], stop_loss=_d.get("stop_loss"), targets=_d.get("targets"))
                        _d["financial_consistency"] = {"is_consistent": _rep.is_consistent, "errors": list(_rep.errors), "warnings": list(_rep.warnings)}
                        if not _rep.is_consistent:
                            _market_entry = None   # the candle price contradicts the plan: never simulated silently
                            _d["entry"] = None
                    elif not (forwarded_input.metadata or {}).get("media"):
                        # Never a bare "no analyzable recommendation": say exactly what is missing. Nothing saved or simulated.
                        if verdict_already_sent(db_session):
                            return
                        mark_retry_done(db_session)
                        await diagnostic.reply(message, "⚠️ الدخول في الرسالة بالسعر الحالي دون رقم، وتعذّر الحصول على سعر شمعة وقت النشر (الشمعة غير متاحة بعد أو الرمز غير معروف في البورصة). لم تُحفظ توصية ولم تُشغّل محاكاة؛ أعد التوجيه بعد دقيقتين.", "TEXT_MARKET_ENTRY_UNAVAILABLE")
                        return
                _text_for_check = market_entry_mod.augmented_text(forwarded_input.raw_text, _market_entry)
                if decision.outcome != TARGET_OBSERVATION:
                    decision, _contract = gate_ai_decision(decision, _text_for_check, NO_LOCAL)
                    live_rec = live_record(decision, _text_for_check, NO_LOCAL, _model_info, _contract) or {"mode": "AI_FIRST", "needs_review": True}
                if _market_entry:
                    live_rec["market_entry"] = _market_entry
                elif decision.stage and _d.get("entry") is None and str(_d.get("entry_kind") or "").upper() in {"MARKET", "ZONE"}:
                    live_rec["needs_review"] = True   # market entry whose candle price was not usable: never simulated silently
                if _unread:
                    live_rec["unread_numbers"] = _unread[:8]
                    from capitalguard.application.services.historical_ai_first_adapter import entry_leg_numbers
                    live_rec["entry_legs"] = sorted(entry_leg_numbers(live_rec, forwarded_input.raw_text))
                    live_rec["needs_review"] = True
        diagnostic.read("text", decision.outcome, decision.failure_class)
        # Owner approval 2026-12-22 19:52 Aden: local interpreters are frozen as reading decision-makers.
        # AI alone interprets/reads/analyzes; on AI failure the post waits (deferral below) or a human
        # corrects with documentation — never a local fallback reading. This supersedes the declared
        # local fallback. Deletion of the local code follows in the AI stage after non-dependence proof.
        if live_rec and not decision.stage and decision.failure_class == "SINGLE_TRUTH_REVIEW":
            # A suspect NOT_SIGNAL is a review notice, not a new recommendation. Nothing is staged, even with empty values.
            mark_retry_done(db_session)
            reasons = review_reasons_ar(live_rec)
            await message.reply_text("⚠️ تحتاج الرسالة مراجعة:\n" + "\n".join("• " + r for r in reasons) + "\nلم تُنشأ توصية ولم تُشغّل محاكاة.", reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
            return
        if decision.stage and not (forwarded_input.metadata or {}).get("media") and _all_empty(decision.data):
            # Never save an extraction with nothing in it: it is "the reader did not read it", not a recommendation.
            if await defer_empty_read(update, db_session):
                return
            if verdict_already_sent(db_session):
                return
            mark_retry_done(db_session)
            await _reject_unstaged(message, NON_SIGNAL, diagnostic=diagnostic,
                                   diagnostic_reason="TEXT_EMPTY_EXTRACTION")
            return
        if not decision.stage and not (forwarded_input.metadata or {}).get("media"):
            if decision.failure_class == "SINGLE_TRUTH_READER_DISABLED":
                # The reader is off by configuration: no retry will change that, so say so plainly and stop.
                if verdict_already_sent(db_session):
                    return
                mark_retry_done(db_session)
                await diagnostic.reply(message, "⚠️ خدمة القراءة الذكية غير مفعّلة حالياً، فلم أستطع قراءة الرسالة. لم يُحفظ شيء.", "TEXT_READER_DISABLED")
                return
            if decision.failure_class == "SINGLE_TRUTH_NOT_CONFIGURED":
                if verdict_already_sent(db_session):
                    return
                mark_retry_done(db_session)
                await diagnostic.reply(message, "⚠️ خدمة القراءة الذكية غير مهيّأة بعد (عنوان الخدمة غير مضبوط). لم يُحفظ شيء.", "TEXT_READER_NOT_CONFIGURED")
                return
            if decision.outcome == PROVIDER_FAILURE and await defer_provider_failure(update, db_session, decision.failure_class):
                return
            if decision.outcome == NON_SIGNAL and decision.failure_class == "AI_MALFORMED_OUTPUT" and await defer_empty_read(update, db_session):
                return
            if decision.failure_class == "AI_NO_SIGNAL_SUSPECT":
                # The text carries a plan's vocabulary and numbers but every reader route refused it:
                # name that honestly for review; never claim the message holds no recommendation.
                if verdict_already_sent(db_session):
                    return
                mark_retry_done(db_session)
                await diagnostic.reply(message, "⚠️ في الرسالة قرائن خطة تداول (اتجاه وأرقام مستويات) لكن قارئ الذكاء لم يستطع قراءتها كخطة مكتملة. لم تُحفظ توصية ولم تُشغّل محاكاة، وتحتاج مراجعة يدوية للصياغة.", "TEXT_NO_SIGNAL_SUSPECT")
                return
            if verdict_already_sent(db_session):
                return
            mark_retry_done(db_session)
            # Only a positive completed analysis verdict in the currently open, private
            # study can retain a minimal receipt. Generic NON_SIGNAL can also mean
            # ambiguous input; it does not establish this classification.
            if (decision.outcome == NON_SIGNAL and decision.failure_class == "AI_NON_TRADE_ANALYSIS"
                    and isinstance(details.get("origin"), MessageOriginChannel)):
                study_id = context.user_data.get(BATCH_KEY) or _reusable_auto_batch(context)
                try:
                    if study_id:
                        receipt = HistoricalForwardingService().stage_clean_analysis(
                            db_session, batch_id=study_id, message=forwarded_input,
                        )
                    elif preauthorized_auto_study:
                        receipt = FrictionlessIngestionService().stage_preauthorized_clean_analysis(db_session, message=forwarded_input)
                    else:
                        receipt = None
                except HistoricalSignalValidationError:
                    receipt = None  # existing identity/cap restriction; retain nothing
                if receipt is not None:
                    await _acknowledge_classified_analysis(db_session, message)
                    return
            await _reject_unstaged(message, decision.outcome, decision.failure_class, diagnostic=diagnostic,
                                   diagnostic_reason="TEXT_READER_REFUSAL")
            return
    image_result = None
    file_id = ((forwarded_input.metadata or {}).get("media") or {}).get("file_id")
    if file_id and (decision is None or not decision.stage):
        # Photo whose text (if any) did not carry the signal: classify the image BEFORE staging.
        image_decision = await route_image(
            lambda: ImageParsingService().parse_image_from_file_id(db_user.id, str(file_id), caption=getattr(forwarded_input, "raw_text", None)),
            chart_levels_allowed=chart_levels_allowed_for(message.chat_id),  # lab review chats only; decision layer
        )
        diagnostic.read("image", image_decision.outcome, image_decision.failure_class)
        if image_decision.outcome == CHART_LEVELS:
            # Same lifecycle as the no-signal verdict path (reviewer MEDIUM 2): a background retry whose shortened
            # verdict already went out ends quietly; otherwise the retry job (if any) is DONE with this reply.
            if verdict_already_sent(db_session):
                return
            try:
                await _reply_chart_levels(message, db_session, db_user, image_decision.image_result, forwarded_input, context)
            except Exception as exc:  # reviewer MEDIUM 1: no failure escapes the handler
                log.warning("chart levels card failed, falling back to the plain verdict: error_type=%s", type(exc).__name__)
                db_session.rollback()
                mark_retry_done(db_session)
                await _reject_unstaged(message, NON_SIGNAL, diagnostic=diagnostic,
                                       diagnostic_reason="IMAGE_CHART_REVIEW_FAILED")
                return
            mark_retry_done(db_session)
            return
        if not image_decision.stage:
            if image_decision.outcome == PROVIDER_FAILURE and await defer_provider_failure(
                update, db_session, image_decision.failure_class, no_signal_routes=image_decision.no_signal_routes
            ):
                return
            if image_decision.outcome == NON_SIGNAL and image_decision.failure_class == "AI_MALFORMED_OUTPUT" and await defer_empty_read(update, db_session):
                return
            if verdict_already_sent(db_session):
                return
            mark_retry_done(db_session)
            _text_analysis = (decision.data or {}).get("analysis") if decision is not None and isinstance(decision.data, dict) else None
            _image_analysis = (image_decision.image_result or {}).get("analysis") if isinstance(image_decision.image_result, dict) else None
            if image_decision.failure_class == "AI_NON_TRADE_ANALYSIS" or (
                    decision is not None and decision.failure_class == "AI_NON_TRADE_ANALYSIS"):
                await diagnostic.reply(
                    message,
                    conditional_analysis_card(forwarded_input.raw_text, _image_analysis or _text_analysis),
                    "CONDITIONAL_ANALYSIS_REVIEW")
                return
            await _reject_unstaged(
                message,
                image_decision.outcome,
                image_decision.failure_class,
                text_not_signal=bool(decision is not None and decision.outcome == NON_SIGNAL),
                diagnostic=diagnostic, diagnostic_reason="IMAGE_READER_REFUSAL",
            )
            return
        image_result = image_decision.image_result
        if decision is not None and not decision.stage:
            # The caption alone was not a signal: its (empty) reading must not stay as the record of this receipt, or the
            # card shows "reader did not complete" beside the values the image gave.
            live_rec = None
            _img0 = image_result.get("data") if isinstance(image_result.get("data"), dict) else {}
            if isinstance(image_result, dict) and str(_img0.get("entry_kind") or "").upper() in {"MARKET", "ZONE"} and _img0.get("entry") in (None, "", 0):
                # The model decides (register D04, removal plan 59996907): the vision reading says the entry is the
                # current price with no number, so the entry is the post-time candle price, never a number read from
                # the picture. No caption regex.
                _img = _img0
                _asset = str(_img.get("asset") or "").upper().replace("/", "").replace("-", "")
                if _asset and not _asset.endswith(("USDT", "USDC")):
                    _asset += "USDT"
                _me = None
                if _asset:
                    # The vision reading's market alone restricts the candle
                    # market; the caption is never re-read by a selector.
                    _reading_market = str(_img.get("market") or "").strip().upper()
                    _me = await market_entry_price(forwarded_input.raw_text, forwarded_input.source_message_timestamp, symbols=[_asset], market=_reading_market if _reading_market in {"SPOT", "FUTURES"} else None)
                if _me:
                    if str(_img0.get("entry_kind") or "").upper() == "ZONE" and _img.get("entry_high") not in (None, ""):
                        _me["zone_to"] = str(_img["entry_high"])
                    image_result = {**image_result, "data": {**_img, "entry": _me["price"], "entry_note": market_entry_mod.card_note(_me)}, "market_entry": _me}
                else:
                    if verdict_already_sent(db_session):
                        return
                    mark_retry_done(db_session)
                    await message.reply_text(current_price_entry_review_text(image_result.get("data")), reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
                    return
    if details.get("source_chat_id") is None:
        # No verifiable channel origin: never stage (staging rejects it and the card came out empty). Show the reading.
        reading = None
        if decision is not None and decision.stage and decision.data:
            reading = checked_reading(decision.data)
        if reading is None and isinstance(image_result, dict):
            reading = checked_reading(image_result.get("data"))
        mark_retry_done(db_session)
        if reading:
            if decision is not None and decision.stage and isinstance(decision.data, dict):
                from capitalguard.interfaces.telegram import text_signal_handler as tsh
                from capitalguard.application.services.historical_ai_first_adapter import blockers
                read_blockers = blockers(live_rec, forwarded_input.raw_text) if live_rec else []
                missing = [key for key in ("asset", "side", "entry", "stop_loss", "targets")
                           if reading.get(key) in (None, "", [])]
                if missing or decision.conflicts or read_blockers:
                    # A typed/hidden-origin input has no verified publication. Edit in private without staging any receipt.
                    data = {**reading, **_json_safe_reading(decision.data)}
                    data["targets"] = [{**target, "close_percent": (target.get("close_percent")
                                        if target.get("pct_observed") is True else None)}
                                       for target in data.get("targets", []) if isinstance(target, dict)]
                    draft = tsh.forward_preview_from_reading("", data, message.message_id, None, None)
                    from capitalguard.application.services.historical_structured_review import source_review
                    draft.update(review_only=True, review_actor=message.from_user.id, review_chat=message.chat_id,
                                 review_structure=source_review(live_rec or {}, forwarded_input.raw_text), review_missing=missing, review_conflicts=list(decision.conflicts or ()) +
                                 [field for code, field in read_blockers if code != "MISSING"],
                                 stop_close=decision.data.get("stop_close"))
                    await _open_forward_editor(message, context, draft)
                    return
            await message.reply_text(unverified_reading_text(reading), reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
        else:
            await _reject_unstaged(message, NON_SIGNAL, diagnostic=diagnostic,
                                   diagnostic_reason="SOURCE_ORIGIN_UNVERIFIED_NO_READING")
        return
    mark_retry_done(db_session)  # same transaction as the staging below: a committed result can never be re-run
    service = FrictionlessIngestionService()
    parsed_payload = None
    current_price = None
    market_data_available = False
    market_snapshot_time = None
    if decision is not None:
        parsed_payload = decision.data or {}
        source_time = forwarded_input.source_message_timestamp
        age_seconds = (
            max(0, int((datetime.now(timezone.utc) - source_time).total_seconds()))
            if source_time
            else None
        )
        if decision.parse_status == "PARSED" and parsed_payload.get("asset") and age_seconds is not None and age_seconds <= 180:
            current_price = await PriceService().get_cached_price(
                str(parsed_payload["asset"]),
                "Futures",
                force_refresh=True,
                allow_coingecko=False,  # persisted market snapshot must be venue-exact
            )
            market_data_available = current_price is not None
            market_snapshot_time = datetime.now(timezone.utc)
    study_auto_open = bool(preauthorized_auto_study and decision is not None and decision.outcome == TARGET_OBSERVATION)
    batch, receipt, created = service.stage_owned_direct_intake(
        db_session, message=forwarded_input, existing_batch_id=None if study_auto_open else _reusable_auto_batch(context),
        parsed_payload=parsed_payload, current_price=current_price,
        market_data_available=market_data_available, market_snapshot_time=market_snapshot_time,
        **({"preauthorized_study": True} if decision is not None and decision.outcome == TARGET_OBSERVATION else {}),
    )
    if not created:
        # Idempotent redelivery of an already-staged AUTO receipt: return the existing
        # receipt/result identity as the explicit acknowledgement. Never a second run and
        # never a second presentation scheduling — re-queueing here showed the same result
        # twice for one receipt (paper-forwarding and PostgreSQL duplicate evidence).
        return {"accepted": True, "duplicate": True,
                "batch_id": batch.id, "receipt_id": receipt.id,
                "correction_request_id": correction_request_id}
    if decision is not None and decision.outcome == TARGET_OBSERVATION:
        from capitalguard.application.services.historical_channel_classification import TARGET_STUDY
        from capitalguard.application.services.historical_target_study_contract import validate_target_study_candidate
        confirmed = validate_target_study_candidate(forwarded_input.raw_text, decision.data)
        if ((not study_auto_open and (not history_scope or batch.id != direct_study_batch)) or receipt.validation_status != "STAGED"
                or receipt.forwarding_user_id != db_user.id or receipt.source_chat_id != details["source_chat_id"]
                or confirmed is None):
            raise HistoricalSignalValidationError("Target observation study scope could not be verified")
        receipt.validation_status = TARGET_STUDY
        receipt.metadata_json = dict(receipt.metadata_json or {}, target_observation_terms=confirmed,
                                     channel_message_classification={
                                         "kind": "PERCENT_TARGET" if any(t["unit"] == "PRICE_MOVE_PCT" for t in confirmed["targets"])
                                         else "NO_STATED_STOP",
                                     })
        db_session.flush()

        async def present_target_study():
            await _queue_direct_intake_result(context, message, batch.id,
                                              correction_request_id=correction_request_id)

        if not queue_telegram_after_commit(db_session, present_target_study):
            await present_target_study()
        if correction_request_id:
            return {"accepted": True, "duplicate": False, "batch_id": batch.id,
                    "receipt_id": receipt.id,
                    "correction_request_id": correction_request_id}
        return
    # Allocation provenance is a receipt-side fact, not a reader decision. Keep it out of generic
    # previews, source eligibility, and both pre-stage market lookups. Never upgrade an unresolved entry.
    if (decision is not None and decision.outcome == AI_PARSED and decision.stage and live_rec
            and live_rec.get("mode") == AI_FIRST and live_rec.get("needs_review") is False
            and not live_rec.get("market_entry") and decision.data.get("entry") is not None
            and (decision.data.get("financial_consistency") or {}).get("is_consistent") is True
            and not forwarded_input.metadata.get("media")
            and isinstance(details.get("origin"), MessageOriginChannel)
            and receipt.validation_status == "STAGED" and receipt.forwarding_user_id == db_user.id
            and receipt.source_chat_id == forwarded_input.source_chat_id
            and receipt.source_message_id is not None and receipt.source_message_id == forwarded_input.source_message_id
            and receipt.raw_text == forwarded_input.raw_text):
        from capitalguard.application.services.historical_structured_review import (
            single_full_target_share_is_stated, source_review,
        )

        targets = decision.data.get("targets") or []
        if single_full_target_share_is_stated(receipt.raw_text, targets):
            reading_with_share = {**decision.data, "targets": [{**targets[0], "pct_observed": True}]}
            if not source_review({"final_reading": reading_with_share}, receipt.raw_text)["issues"]:
                verified_decision = replace(decision, data=reading_with_share)
                verified_record = live_record(verified_decision, receipt.raw_text, NO_LOCAL, _model_info, _contract)
                if verified_record is not None:
                    decision, live_rec = verified_decision, verified_record
    if decision is not None and decision.stage and decision.data and getattr(receipt, "id", None):
        reading = _json_safe_reading(decision.data)
        if reading:
            try:
                md = dict(getattr(receipt, "metadata_json", None) or {})
                md["decision_reading"] = reading
                receipt.metadata_json = md
                db_session.flush()
            except Exception as exc:
                log.warning("Decision reading not stored: error_type=%s", type(exc).__name__)
    st_stored = None
    if live_rec is not None and getattr(receipt, "id", None):
        # The AI reading is the canonical record for every mode, so it is written BEFORE materialization reads it
        # (it used to be written after, so the projection and the replay gate were built without it).
        st_stored = store_record(db_session, receipt.id, live_rec, HistoricalForwardReceipt)
    try:
        await _materialize_historical_content(db_session, db_user, receipt, image_result=image_result)
    except Exception:
        if st_stored == WRITTEN and live_rec.get("mode") != _ST_MODE and not live_rec.get("failure_class"):
            # The early record must not make a failed receipt look finished to the retry sweeper: take it back.
            try:
                md = dict(getattr(receipt, "metadata_json", None) or {})
                md.pop("ai_routing", None)
                receipt.metadata_json = md
                db_session.flush()
            except Exception as exc:
                log.warning("Early AI record rollback failed: error_type=%s", type(exc).__name__)
        raise
    if live_rec is not None:
        # Same transaction as staging. A missing or failed record is itself a review state (fail closed).
        stored = st_stored if st_stored is not None else (store_record(db_session, receipt.id, live_rec, HistoricalForwardReceipt) if getattr(receipt, "id", None) else None)
        if stored != WRITTEN:
            log.warning("Live AI-first record not written: result=%s", stored)
            try:
                md = dict(getattr(receipt, "metadata_json", None) or {})
                md["needs_review"] = True
                receipt.metadata_json = md
                db_session.flush()
            except Exception as exc:
                log.warning("Live AI-first review flag failed: error_type=%s", type(exc).__name__)
    batch_id = batch.id

    _local_fallback = bool((live_rec or {}).get("mode") == "LOCAL_FALLBACK"
                           or getattr(decision, "outcome", None) == "LOCAL_FALLBACK")

    async def present():
        await _queue_direct_intake_result(context, message, batch_id,
                                          correction_request_id=correction_request_id,
                                          local_fallback_announce=_local_fallback)

    if not queue_telegram_after_commit(db_session, present):
        await present()
    if correction_request_id:
        return {"accepted": True, "duplicate": False, "batch_id": batch_id,
                "receipt_id": receipt.id,
                "correction_request_id": correction_request_id}


async def _acknowledge_classified_analysis(db_session, message):
    """This terminal receipt owns a post-commit reply, never the normal replay queue."""
    async def acknowledge():
        await message.reply_text(
            "ℹ️ تحليل بلا أرقام. حُفظ معرّف الرسالة وتصنيفها فقط ضمن الدراسة، دون النص أو المحاكاة.",
            reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True),
        )

    if not queue_telegram_after_commit(db_session, acknowledge):
        await acknowledge()


async def _queue_direct_intake_result(context, message, batch_id, correction_request_id=None, *, correction_receipt_id=None, local_fallback_announce=False):
    if correction_receipt_id is not None:
        # Keep a correction separate from a normal batch or another draft on the same batch.
        name = f"{_auto_job_name(message.chat_id, batch_id)}:correction:{correction_request_id}"
        if context.job_queue.get_jobs_by_name(name):
            return
        slot = _auto_slots(context).setdefault((batch_id, correction_request_id), {})
        slot["reply_to"] = message.message_id
        try:
            context.job_queue.run_once(
                _finalize_auto_batch_job, when=AUTO_DEBOUNCE_SECONDS, name=name,
                data={"batch_id": batch_id, "chat_id": message.chat_id, "correction_request_id": correction_request_id,
                      "correction_receipt_id": correction_receipt_id},
                chat_id=message.chat_id, user_id=message.from_user.id, job_kwargs=MISFIRE_KWARGS,
            )
        except Exception:
            _auto_slots(context).pop((batch_id, correction_request_id), None)
            raise
        try:
            progress = await message.reply_text("📥 جارٍ تجهيز المحاكاة بالقيم المصححة بتأكيدك. عادة خلال دقيقتين ونصف على الأكثر؛ لا تعِد الإرسال، وستُستبدل هذه الرسالة بالنتيجة عند الاكتمال.",
                reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
            slot["progress"] = progress.message_id
        except Exception as exc:
            log.warning("Historical correction progress notice failed: error_type=%s", type(exc).__name__)
        return
    context.user_data[AUTO_BATCH_KEY] = batch_id
    _slots = _auto_slots(context)
    _slot = _slots.setdefault(batch_id, {})
    _slot["last_ts"] = time.monotonic()
    # Declared local fallback is announced on this private receipt notice
    # itself (never on the result card): the user who forwarded the post
    # learns the AI provider failed and a declared local reading was used.
    _fallback_line = ("\n⚠️ تعذّر مزوّد الذكاء فهذه قراءة أولية غير معتمدة — راجع القيم في النتيجة."
                      if local_fallback_announce else "")
    if not _slot.get("progress"):
        _slot["reply_to"] = message.message_id
        try:
            progress_message = await message.reply_text("📥 جارٍ استخراج القيم وتجهيز النتيجة. عادة خلال دقيقتين ونصف على الأكثر؛ لا تعِد الإرسال، وستُستبدل هذه الرسالة بالنتيجة عند الاكتمال." + _fallback_line, reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
            _slot["progress"] = progress_message.message_id
        except Exception as exc:
            log.warning("Historical progress notice failed: error_type=%s", type(exc).__name__)
    elif _fallback_line:
        try:
            await message.reply_text(_fallback_line.strip(), reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
        except Exception as exc:
            log.warning("Historical local fallback notice failed: error_type=%s", type(exc).__name__)

    job_name = _auto_job_name(message.chat_id, batch_id)
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()
    # The job name stays chat:batch (one debounced finalize per batch, never a second
    # presentation); the correction request identity rides in the job data so the
    # confirming caller can tell its own result job from another request's.
    job_data = {"batch_id": batch_id, "chat_id": message.chat_id}
    if correction_request_id:
        job_data["correction_request_id"] = correction_request_id
    context.job_queue.run_once(
        _finalize_auto_batch_job,
        when=AUTO_DEBOUNCE_SECONDS,
        data=job_data,
        name=job_name,
        chat_id=message.chat_id,
        user_id=message.from_user.id if message.from_user else None,
        job_kwargs=MISFIRE_KWARGS,
    )


_WATCH_REFUSAL_AR = {
    "PUBLISH_TIME_MISSING": "لا يوجد وقت نشر موثوق لهذه الرسالة، فلا يمكن مراقبتها (لن نعتمد وقت وصولها).",
}


def _watch_refusal_text(code) -> str:
    """Arabic refusal for a watch result; an unknown internal code is
    logged by the caller and never printed to the user."""
    return _WATCH_REFUSAL_AR.get(str(code or "")) or (
        "تعذر إضافتها للمراقبة الآن. لم يُنشأ شيء؛ أعد المحاولة من البطاقة، "
        "وإن تكرر فتواصل مع إدارة CapitalGuard.")


# Declared limits of the Follow gap fill (v4.1 line 255: creation with a fresh simulation; nothing is hidden):
#  - A card whose run ended within 120 s of the press (FOLLOW_GAP_THRESHOLD_SECONDS) needs no fetch: the marker is the run's coverage end.
#  - The gap is fetched in ONE call of at most 1000 one-minute candles (the provider limit), so a card older than 1000 minutes (~16.7 h)
#    is always PARTIAL: no marker, one partial-tracking event, the confirmation says the minutes were not checked, live tracking starts now.
#  - Tradeoff, declared: the fetch runs while the batch row lock taken by _watch_press is held, for up to FOLLOW_GAP_FETCH_TIMEOUT (30 s).
#    A second press on the same batch waits that long, then answers from the recorded outcome (it never creates a second item).
FOLLOW_GAP_THRESHOLD_SECONDS = 120
FOLLOW_GAP_FETCH_TIMEOUT = 30.0
FOLLOW_SPOT_WALK_BUDGET = 90.0      # seconds: the whole Spot walk of one click (item 1c); inside the FRESH threshold, so a finished walk is never stale


async def _adopt_run_boundary(db_session, item_id: int, run, lifecycle=None, provider=None, now=None):
    """The historical run shown on the card is the single source. Returns (marker, state):
    FRESH (the run ends within ~2 min of now: its coverage end is the marker), OPEN / ENDED (an older card: the minutes between the
    run's coverage end and now are walked with the SAME replay_candles from the run's stored state, so no moment has no owner; the marker
    is now, an ending is written after the commit with source REPLAY and its own event time), PARTIAL (the gap could not be fully
    checked: no marker, a partial-tracking event written by LifecycleService, live tracking starts now and the message says so), NO_RUN (no coverage end).
    Never raises: a failure here must not undo a created item."""
    from datetime import timedelta
    from capitalguard.application.services.lifecycle_service import LifecycleService
    raw = (run or {}).get("coverage_end")
    try:
        end = datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        end = None
    if end is None:
        return None, "NO_RUN"
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    now = (now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    try:
        if (now - end).total_seconds() <= FOLLOW_GAP_THRESHOLD_SECONDS:
            return (end, "FRESH") if LifecycleService.adopt_historical_run_boundary(db_session, item_id, end) else (None, "NO_RUN")
        verdict = await _follow_gap_verdict(db_session, run, end, now, provider)
        if verdict is None:
            return _follow_gap_partial(db_session, item_id, end, "GAP_NOT_COVERED")
        return _apply_gap_verdict(db_session, lifecycle, item_id, verdict, now)
    except Exception as exc:
        log.warning("Follow gap not filled: item=%s error_type=%s", item_id, type(exc).__name__)
        try:
            return _follow_gap_partial(db_session, item_id, end, "GAP_FAILED")
        except Exception:
            return None, "PARTIAL"


def _apply_gap_verdict(db_session, lifecycle, item_id: int, verdict, now):
    """The ONE place a walked gap becomes a marker (= now), target events and an ending. Shared by the older-card gap fill and the Spot flip."""
    from capitalguard.application.services.lifecycle_service import LifecycleService
    if not LifecycleService.adopt_historical_run_boundary(db_session, item_id, now):
        return None, "NO_RUN"
    _gap_targets_after_commit(db_session, lifecycle, item_id, verdict)
    if verdict["status"] == "ENDED" and lifecycle is not None:
        _end_after_commit(db_session, lifecycle, item_id, verdict)
    return now, verdict["status"]


async def spot_flip_verdict(db_session, db_user, trade_id: int, batch_id: int, provider=None, now=None):
    """Owner item 1c: the post did not state the market, the owner says SPOT. Nothing stored for Futures is reused. The Spot series is
    walked from the signal's decision time to now, one UTC day per page (the adaptive G6 planner's own window rule and the provider's own
    critical-day fetch; the minutes joined across the days must have no hole), by the ONE evaluator (replay_candles from an initial state, under the
    series override) inside a rolled-back savepoint: only the verdict is read. No cap on the age and no PARTIAL: a hole
    gives None and the caller writes NOTHING. No Spot run is stored (v4.1 says «جولة جديدة»; departure declared).
    Returns (verdict, walk_end) or None. walk_end is the end of the last evaluated minute, the marker the caller writes (the FRESH rule:
    it must be within FOLLOW_GAP_THRESHOLD_SECONDS of the real now, else the flip is refused so no minute is left unchecked)."""
    import asyncio as _aio
    from datetime import timedelta
    from capitalguard.application.services.adaptive_historical_replay import AdaptiveHistoricalReplayPlanner as Planner
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, series_override
    from capitalguard.application.services.lifecycle_service import LifecycleService
    batch = _find_follow_batch(db_session, db_user.id, batch_id, trade_id) if db_user else None
    row = db_session.get(UserTrade, trade_id)
    run = ((batch.metadata_json or {}).get("watch_deferred") or {}).get("run") if batch is not None else None
    if row is None or not run or not run.get("signal_id") or row.market_assumed is not True:
        return None
    signal = db_session.get(HistoricalSignal, int(run["signal_id"]))
    if signal is None or signal.decision_timestamp is None:
        return None
    now = (now or datetime.now(timezone.utc))
    try:
        R = HistoricalMarketReplayService()
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider = BinanceHistoricalOhlcvProvider()
        deadline = _aio.get_running_loop().time() + FOLLOW_SPOT_WALK_BUDGET       # no click waits longer than this
        source, day, candles, walk_end = Planner.utc(signal.decision_timestamp), Planner.day_start(signal.decision_timestamp), [], None
        while day <= now:
            window = Planner.minute_window_for_day(day=day, signal_source_time=source, now=now)
            day += timedelta(days=1)
            if window is None:
                continue
            budget = min(FOLLOW_GAP_FETCH_TIMEOUT, deadline - _aio.get_running_loop().time())
            if budget <= 0:
                return None
            with series_override("SPOT"):
                page, _ep, cov = await _aio.wait_for(_aio.to_thread(
                    provider.fetch_minute_day, asset=R._provider_symbol(signal), market=R._fetch_market(signal), start=window.start, end=window.end),
                    timeout=budget)
            if not page:
                return None
            candles.extend(page)
            walk_end = window.end
        if walk_end is None or (datetime.now(timezone.utc) - walk_end).total_seconds() > FOLLOW_GAP_THRESHOLD_SECONDS:
            return None
        opens = sorted({c.open_time if c.open_time.tzinfo else c.open_time.replace(tzinfo=timezone.utc) for c in candles})
        # every minute, across the day pages: the first minute within 5 minutes of the post (the adaptive day-0 rule), then no hole, and the
        # last evaluated minute is the one right before the marker
        if (opens[0] - source).total_seconds() > 300 or any(b - a != timedelta(minutes=1) for a, b in zip(opens, opens[1:])) \
                or opens[-1] != walk_end - timedelta(minutes=1):
            return None
        verdict = LifecycleService.evaluate_follow_gap(db_session, int(run["signal_id"]), candles, walk_end, from_publish=True)
        return verdict, walk_end
    except Exception as exc:
        log.warning("Spot flip walk failed: item=%s error_type=%s", trade_id, type(exc).__name__)
        return None


class _GapWalkIncomplete(Exception):
    """Personal retro walk only: the gap could not be completed. `code` says why (WALK_TIMEOUT or WALK_HOLE), so the refusal is not a vague NO_VERDICT."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _gap_minutes_complete(candles, start, end) -> bool:
    """The ONE completeness rule of both gap walks (WATCH and personal): [start, end) holds exactly one open per minute, the first exactly at start."""
    opens = sorted({c.open_time if c.open_time.tzinfo else c.open_time.replace(tzinfo=timezone.utc)
                    for c in candles if start <= (c.open_time if c.open_time.tzinfo else c.open_time.replace(tzinfo=timezone.utc)) < end})
    want = int((end - start).total_seconds() // 60)
    return want >= 1 and len(opens) == want and opens[0] == start


async def _personal_gap_candles(provider, R, signal, end, now):
    """M3 retro: the gap [end, now) in pages of at most 1000 minutes (the provider's own per-call limit), however old the card: NO cap on the age.
    Bounded only by a time budget (FOLLOW_SPOT_WALK_BUDGET, the Spot flip's) and by completeness: every page must hold exactly its minutes
    starting at its own start, else WALK_HOLE; the budget gone gives WALK_TIMEOUT. The WATCH Follow path keeps its single fetch (unchanged)."""
    from datetime import timedelta
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FOLLOW_SPOT_WALK_BUDGET
    page_minutes, out, cursor = 1000, [], end
    max_pages = int((now - end).total_seconds() // 60) // page_minutes + 2     # a page must advance a full page: more pages = a broken walk
    pages = 0
    while cursor < now:
        pages += 1
        if pages > max_pages:
            raise _GapWalkIncomplete("WALK_HOLE")
        stop = min(cursor + timedelta(minutes=page_minutes), now)
        want = int((stop - cursor).total_seconds() // 60)
        budget = min(FOLLOW_GAP_FETCH_TIMEOUT, deadline - loop.time())
        if budget <= 0:
            raise _GapWalkIncomplete("WALK_TIMEOUT")
        try:
            page, _ep, _cov = await asyncio.wait_for(asyncio.to_thread(
                provider.fetch_with_coverage, asset=R._provider_symbol(signal), market=R._fetch_market(signal), interval="1m",
                start=cursor, end=stop, limit=1000), timeout=budget)
        except asyncio.TimeoutError:
            raise _GapWalkIncomplete("WALK_TIMEOUT")
        except Exception as exc:
            raise _GapWalkIncomplete("WALK_UNAVAILABLE") from exc
        if not _gap_minutes_complete(page, cursor, stop):
            raise _GapWalkIncomplete("WALK_HOLE")
        for candle in page:
            opened = candle.open_time if candle.open_time.tzinfo else candle.open_time.replace(tzinfo=timezone.utc)
            if cursor <= opened < stop:
                if opened.second or opened.microsecond:
                    raise _GapWalkIncomplete("WALK_HOLE")
                out.append(candle)
        cursor = stop
    return out


async def _follow_gap_verdict(db_session, run, end, now, provider, run_id=None, personal=False):
    """Fetch the gap minutes [end, now) and give the one evaluator's verdict, or None when the data is not complete.
    personal=True (M3 retro) pages the walk with no age cap and raises _GapWalkIncomplete with a code; WATCH is unchanged."""
    from datetime import timedelta
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    from capitalguard.application.services.lifecycle_service import LifecycleService
    signal = db_session.get(HistoricalSignal, int(run["signal_id"]))
    expected = int((now - end).total_seconds() // 60)
    if signal is None or expected < 1 or (expected > 1000 and not personal):
        return None
    R = HistoricalMarketReplayService()
    if provider is None:
        from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
        provider = BinanceHistoricalOhlcvProvider()
    if personal:
        candles = await _personal_gap_candles(provider, R, signal, end, now)
        return LifecycleService.evaluate_follow_gap(db_session, int(run["signal_id"]), candles, now, run_id=run_id, personal=True)
    candles, _ep, _cov = await asyncio.wait_for(asyncio.to_thread(
        provider.fetch_with_coverage, asset=R._provider_symbol(signal), market=R._fetch_market(signal), interval="1m",
        start=end, end=now, limit=1000), timeout=FOLLOW_GAP_FETCH_TIMEOUT)
    if not _gap_minutes_complete(candles, end, now):
        return None
    return LifecycleService.evaluate_follow_gap(db_session, int(run["signal_id"]), candles, now, run_id=run_id, personal=personal)


def _follow_gap_partial(db_session, item_id: int, end, why: str):
    """Option (c): the gap could not be checked. No marker, one deterministic partial-tracking event (LifecycleService), live tracking from now."""
    from capitalguard.application.services.lifecycle_service import LifecycleService
    LifecycleService.write_follow_gap_partial(db_session, item_id, end, why)
    return None, "PARTIAL"


def _gap_targets_after_commit(db_session, lifecycle, item_id: int, verdict) -> None:
    """P3: every target the gap fill crossed before its end (or all of them when the verdict is OPEN) is its own WATCH_TP{i}_HIT
    event, written by the one target writer after the commit, under REPLAY at the touch's own minute (strictly before the marker)."""
    tps = list(verdict.get("tp_events") or [])
    if verdict.get("status") == "ENDED" and verdict.get("reason") == "TARGET_REACHED" and tps:
        tps = tps[:-1]
    if not tps or lifecycle is None:
        return
    from sqlalchemy import event as _sa_event

    def _fire(_session):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for tp in tps:
            task = loop.create_task(lifecycle.process_watch_target_event(
                item_id, tp["index"], tp.get("price"), event_time=tp["at"], source="REPLAY"))
            _FOLLOW_END_TASKS.add(task)
            task.add_done_callback(_follow_end_done)
    _sa_event.listen(db_session, "after_commit", _fire, once=True)


def _end_after_commit(db_session, lifecycle, item_id: int, verdict) -> None:
    """The ending is written by the one terminal writer, which opens its own session: only after the creating transaction commits."""
    from sqlalchemy import event as _sa_event

    def _fire(_session):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(lifecycle.process_watch_terminal_event(
            item_id, verdict["reason"], verdict.get("price"), event_time=verdict["at"], source="REPLAY"))
        _FOLLOW_END_TASKS.add(task)
        task.add_done_callback(_follow_end_done)
    _sa_event.listen(db_session, "after_commit", _fire, once=True)


_FOLLOW_END_TASKS: set = set()


def _follow_end_done(task) -> None:
    """A failure of the background ending must not vanish: it is logged (error type and item only, no data) and the task is released."""
    _FOLLOW_END_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Follow end task failed: error_type=%s", type(exc).__name__)


def _follow_confirmation_text(item_id: int, marker, state: str = "FRESH", label: str | None = None) -> str:
    base = f"✅ أُضيفت إلى المتابعة (خارج محفظتك){': ' + label if label else ''}."
    if state == "PARTIAL":
        return base + "\n⚠️ بيانات الدقائق بين المحاكاة واللحظة لم تكتمل، فلم تُفحص؛ التتبع الحي يبدأ من الآن."
    if state == "ENDED":
        return base + "\nانتهت المتابعة: لُمس الوقف أو الهدف الأخير بعد آخر نقطة غطتها المحاكاة وقبل ضغطك."
    if marker is None:
        return base + "\n⚠️ تعذر تحديد نهاية تغطية المحاكاة، فلم تُفحص الدقائق بين المحاكاة واللحظة؛ التتبع الحي يبدأ من الآن."
    from capitalguard.interfaces.telegram.private_face import aden_time
    return base + f"\nالتتبع الحي يكمل من {aden_time(marker)} (فُحصت الدقائق حتى الآن بالمحرك نفسه)."


def _follow_deferred_text(item_id: int, label: str | None = None) -> str:
    return (f"✅ أُضيفت إلى المتابعة (خارج محفظتك){': ' + label if label else ''}.\n"
            "بانتظار تأكيدك سوقها من الزر أسفل؛ لم يبدأ التتبع بعد.")


def _find_follow_batch(db_session, user_id: int, batch_id: int, trade_id: int):
    """The ONE place that finds the follow batch of a deferred WATCH item (owner item 1b, option c: the batch id rides in the button's
    callback_data and is NEVER trusted). Returns the locked batch only when it is this user's and its watch_deferred names this trade;
    otherwise None. Swapping this for a column later changes only this function."""
    batch = db_session.execute(
        select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id).with_for_update()
    ).scalar_one_or_none()
    if batch is None or batch.requested_by_user_id != user_id:
        return None
    deferred = (batch.metadata_json or {}).get("watch_deferred")
    if not deferred or deferred.get("trade_id") != trade_id:
        return None
    return batch


def verify_deferred_follow(db_session, db_user, trade_id: int, batch_id: int) -> bool:
    return bool(db_user) and _find_follow_batch(db_session, db_user.id, batch_id, trade_id) is not None


async def confirm_deferred_follow(db_session, db_user, trade_id: int, batch_id: int, lifecycle=None, provider=None, spot_flip=None):
    """After the market of a deferred WATCH item was confirmed: start tracking from the stored run (the same adoption the press used to
    do). The stored marker plus the minutes between the run's coverage end and now (confirmed-market candles; no full re-simulation).
    Returns (marker, state) or None when the batch does not match. Writes watch_result on the batch; nothing is removed from it."""
    batch = _find_follow_batch(db_session, db_user.id, batch_id, trade_id) if db_user else None
    if batch is None:
        return None
    metadata = dict(batch.metadata_json or {})
    if spot_flip is not None:       # item 1c: the verdict walked on Spot from the publish time; the marker is the walk's own end
        marker, state = _apply_gap_verdict(db_session, lifecycle, trade_id, spot_flip[0], spot_flip[1])
    else:
        marker, state = await _adopt_run_boundary(db_session, trade_id, (metadata.get("watch_deferred") or {}).get("run"), lifecycle, provider)
    metadata["watch_result"] = {"trade_id": trade_id, "at": datetime.now(timezone.utc).isoformat(),
                                "boundary": marker.isoformat() if marker else None, "gap": state}
    batch.metadata_json = metadata
    return marker, state


def _complete_sim_result_text(result: dict) -> str:
    from capitalguard.application.services.simulation_completion_service import ENTRY_REJECTED, MARKET_UNPROVEN

    status = str(result.get("status") or "")
    new_events = int(result.get("new_events") or 0)
    if status == "CLOSED":
        return f"✅ اكتملت المحاكاة حتى الإغلاق. أحداث جديدة: {new_events}."
    if status == "ALREADY_CLOSED":
        return "المحاكاة مغلقة أصلًا؛ لا حاجة للإكمال."
    if status == ENTRY_REJECTED:
        return "رُفضت المحاكاة نهائيًا لأن سعر الدخول غير معقول. لم تُفتح صفقة ولم يُسجّل إغلاق تداولي."
    if status == MARKET_UNPROVEN:
        return "لم يُحسم السوق، ولم تُشغّل المحاكاة أو تُسجّل نتيجة."
    if status == "OPEN":
        return f"أُكملت المحاكاة حتى الآن وما زالت مفتوحة. أحداث جديدة: {new_events}."
    return "تعذر إكمال المحاكاة الآن."


async def _complete_sim_press(query, context, db_session, db_user, batch_id: int) -> None:
    """ق-9: the manual completion press. Runs the SAME single-owner path as the hourly sweep
    (SimulationCompletionService.complete_one), under the batch row lock like the WATCH press.
    The press is repeatable by design: while the simulation stays OPEN, a later press completes the new gap
    (complete_one no-ops when there is nothing new, and answers ALREADY_CLOSED once a terminal event exists).
    The latest outcome is recorded on the batch for observability; the batch status never changes.
    Tradeoff, declared: the provider fetch runs inline while the batch lock is held (the same tradeoff the
    WATCH press documents); the provider client's own timeout bounds it."""
    from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
    batch = db_session.execute(
        select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id).with_for_update()
    ).scalar_one_or_none()
    if batch is None or not db_user or batch.requested_by_user_id != db_user.id:
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        return
    metadata = dict(batch.metadata_json or {})
    offer = metadata.get("complete_sim_offer") or {}
    signal_id = offer.get("signal_id")
    if signal_id is None:
        await query.answer("انتهت صلاحية البطاقة، أعد فتحها", show_alert=True)
        return
    now = datetime.now(timezone.utc)
    try:
        result = SimulationCompletionService().complete_one(db_session, signal_id=int(signal_id), now=now)
    except Exception as exc:
        log.warning("q9 manual completion failed for signal %s: %s", signal_id, type(exc).__name__)
        db_session.rollback()
        await query.answer("تعذر إكمال المحاكاة الآن", show_alert=True)
        return
    batch.metadata_json = {**metadata, "complete_sim_result": {**result, "at": now.isoformat()}}
    # A staged result is not an outcome the owner can rely on yet. The existing UoW
    # commits the simulation and the press record together before presenting either.
    text = _complete_sim_result_text(result)

    async def acknowledge():
        await query.answer(text, show_alert=True)

    if not queue_telegram_after_commit(db_session, acknowledge):
        raise RuntimeError("Q9 completion result cannot be presented before commit")


async def _watch_press(query, context, db_session, db_user, batch_id: int) -> None:
    """M3 caller of the WATCH adapter from the historical result card. One press creates at most one WATCH row per batch:
    the batch row is locked, and the outcome is recorded on it so a second press (or a double tap) answers from the record.
    The batch status never changes (WATCH is a separate choice from the preview decision). Plan slots: plan limits are
    stopped by the owner, so none are enforced here."""
    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.interfaces.telegram.helpers import get_service
    batch = db_session.execute(
        select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id).with_for_update()
    ).scalar_one_or_none()
    if batch is None or not db_user or batch.requested_by_user_id != db_user.id:
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        return
    metadata = dict(batch.metadata_json or {})
    done = metadata.get("watch_result")
    if done and done.get("trade_id"):
        await query.answer("سبقت إضافتها للمراقبة.", show_alert=True)
        return
    if (metadata.get("personal_result") or {}).get("trade_id"):      # M3: one choice per card (v4.1 4d-1): already created as a personal trade
        await query.answer("سبق إنشاؤها كصفقة شخصية؛ لا تُضاف للمراقبة.", show_alert=True)
        return
    deferred = metadata.get("watch_deferred")
    if deferred and deferred.get("trade_id"):      # owner item 1b: created, tracking waits for the market; never a second row
        await query.answer("بانتظار تأكيد السوق.", show_alert=True)
        await query.message.reply_text(_follow_deferred_text(int(deferred["trade_id"])),
                                       reply_markup=build_watch_market_confirm_keyboard(int(deferred["trade_id"]), batch_id))
        return
    offer = metadata.get("watch_offer")
    if not offer:
        await query.answer("لا يوجد خيار مراقبة لهذه الرسالة.", show_alert=True)
        return
    published = offer.get("published_at")
    try:
        published_dt = datetime.fromisoformat(str(published)) if published else None
    except ValueError:
        published_dt = None
    now = datetime.now(timezone.utc)
    if eligibility_stale(published_dt, now):            # policy slice A: 12 h eligibility from the publish time; a refusal writes nothing
        await query.answer()
        await query.message.reply_text("⚠️ تجاوزت التوصية أهلية الـ12 ساعة منذ نشرها. لم يُنشأ شيء.")
        return
    if card_validity_expired(metadata, batch, now):     # policy slice A: 30-minute card validity from the issue stamp
        await query.answer()
        await query.message.reply_text("⚠️ انتهت صلاحية البطاقة (30 دقيقة من إصدارها). لم يُنشأ شيء.")
        return
    trade_service = get_service(context, "trade_service", TradeService)
    result = await trade_service.create_watch_from_review_async(
        user_id=str(db_user.telegram_user_id), trade_data=offer["reading"], original_text=offer.get("raw_text"),
        original_published_at=published_dt, channel_info=offer.get("channel"), db_session=db_session,
    )
    await query.answer()
    if result.get("success") and result.get("trade_id"):
        item_id = int(result["trade_id"])
        from capitalguard.domain.unconfirmed_watch import is_unconfirmed_watch
        if is_unconfirmed_watch(db_session.get(UserTrade, item_id)):
            # Owner item 1: the post did not state the market. The item exists but is NOT tracked: no marker, no gap, no events, no price
            # subscription, until the owner confirms the market. The offer (with its run) stays on the batch; this key is separate from
            # watch_result so the duplicate guard above never blocks a second press or the confirmation.
            metadata["watch_deferred"] = {"trade_id": item_id, "at": datetime.now(timezone.utc).isoformat(), "run": offer.get("run")}
            batch.metadata_json = metadata
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(_follow_deferred_text(item_id), reply_markup=build_watch_market_confirm_keyboard(item_id, batch_id))
            return
        marker, gap_state = await _adopt_run_boundary(db_session, item_id, offer.get("run"), getattr(trade_service, "lifecycle_service", None))
        log.info("Follow press: item=%s gap_state=%s marker=%s run_has_end=%s", item_id, gap_state,
                 marker.isoformat() if marker else None, bool((offer.get("run") or {}).get("coverage_end")))
        metadata["watch_result"] = {"trade_id": item_id, "at": datetime.now(timezone.utc).isoformat(),
                                    "boundary": marker.isoformat() if marker else None, "gap": gap_state}
        batch.metadata_json = metadata
        await query.edit_message_reply_markup(reply_markup=None)
        _reading = offer.get("reading") or {}
        _chan = offer.get("channel") or {}
        _label = " ".join(p for p in [str(_reading.get("asset") or ""), ("من «" + str(_chan.get("title")) + "»") if _chan.get("title") else ""] if p) or None
        from telegram import InlineKeyboardButton as _IKB, InlineKeyboardMarkup as _IKM
        _kb = _IKM([[_IKB("تصحيح القيم بسبب موثق", callback_data=f"hist:{batch_id}:EDIT")],
                    [_IKB("محفظتي", callback_data="mgmt:hub")]])
        await query.message.reply_text(_follow_confirmation_text(item_id, marker, gap_state, label=_label), reply_markup=_kb)
        return
    code = str(result.get("code") or "")
    text = _watch_refusal_text(code)
    if code and code not in _WATCH_REFUSAL_AR:
        log.warning("watch refusal with unmapped code=%s", code)
    await query.message.reply_text(f"⚠️ {text}")


# M3 (v4.1 4d-1, lines 254-259): the explicit PERSONAL choice on the result card. One press, one decision of the ONE gate, then the one creation hinge.
REPLAY_UNVERIFIED_AR = "تعذر التحقق من نتيجة المحاكاة أو من شموع الدقيقة حتى وقت الضغط"
_GATE_REASON_AR = {
    "PARSE_INCOMPLETE": "القراءة غير مكتملة", "SOURCE_NOT_TRUSTED": "المصدر غير موثوق", "REPLAY_EVIDENCE_UNVERIFIED": REPLAY_UNVERIFIED_AR,
    "LIFECYCLE_NOT_ACTIVE": "انتهت التوصية (لُمس وقف أو هدف) أو لم تعد مفتوحة", "LIVE_ENTITY_ALREADY_EXISTS": "موجودة مسبقًا",
    "PROTECTION_POLICY_INVALID_OR_MISSING": "سياسة الحماية غير صالحة", "EXPLICIT_CONSENT_REQUIRED": "لم يُعطَ إذن صريح",
    "IDEMPOTENCY_KEY_REQUIRED": "مفتاح التكرار مفقود", "AUDIT_CONTEXT_NOT_READY": "سجل التدقيق غير جاهز",
}
_PERSONAL_LIFECYCLE = {"ACTIVE_POSITION": "ACTIVE", "PENDING_ORDER": "PENDING_ENTRY"}     # the engine's words -> the gate's words


def watch_card_actions(offer: dict) -> list:
    """Buttons for a card with a watch offer: PERSONAL only when the market is stated (never an assumed one).
    Policy (product item authorized by the owner 2026-12-10, no objection in his window): a card whose recommendation
    passed the 12 h eligibility offers NO adoption buttons - a press would be refused anyway (slice A), so the buttons
    are hidden up front. DISMISS always stays. A missing publish time hides nothing, exactly like the watch press."""
    published_raw = offer.get("published_at")
    try:
        published_dt = datetime.fromisoformat(str(published_raw)) if published_raw else None
    except ValueError:
        published_dt = None
    if eligibility_stale(published_dt, datetime.now(timezone.utc)) is not None:
        return ["DISMISS"]
    if (offer.get("reading") or {}).get("market"):
        return ["WATCH", "PERSONAL", "DISMISS"]
    return ["WATCH", "DISMISS"]


ELIGIBILITY_HOURS = 12          # policy slice A (v4.1): both presses adopt only within 12 h of the publish time
CARD_VALIDITY_MINUTES = 30      # … and only while the card itself is fresh


def eligibility_stale(published_at, now) -> str | None:
    """Policy slice A: after ELIGIBILITY_HOURS from the publish time a recommendation is no longer adoptable (both presses refuse).
    A missing publish time is NOT decided here: the personal side has its own refusal for it, the watch side never required one."""
    if published_at is None:
        return None
    if published_at.tzinfo is None:
        published_at = published_at.replace(tzinfo=timezone.utc)
    return "ELIGIBILITY_EXPIRED" if now - published_at > timedelta(hours=ELIGIBILITY_HOURS) else None


def card_issued_at(metadata, batch):
    """The card's issue stamp. Batches from before the stamp fall back to the batch row's creation: the card was issued with it."""
    raw = (metadata or {}).get("card_issued_at")
    try:
        issued = datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        issued = None
    if issued is None:
        issued = getattr(batch, "created_at", None)
    if issued is not None and issued.tzinfo is None:
        issued = issued.replace(tzinfo=timezone.utc)
    return issued


def card_validity_expired(metadata, batch, now) -> bool:
    issued = card_issued_at(metadata, batch)
    return issued is not None and now - issued > timedelta(minutes=CARD_VALIDITY_MINUTES)


def personal_staleness(published_at, now) -> str | None:
    """The 180 s LIVE_STALE age rule is REMOVED (owner ruling, telegram 84812751: the criterion is a recommendation still open with a
    fresh simulation, which the gate and the gap walk decide). Policy slice A adds the 12 h eligibility from the publish time here.
    Only a missing publish time stays a refusal of its own. Returns a refusal code or None."""
    if published_at is None:
        return "PUBLISH_TIME_MISSING"
    return eligibility_stale(published_at, now)


def _fresh_personal_walk_start(db_session, run, published_at, now_min, lifecycle):
    """Recover an empty run only if its first eligible candle could not have closed. Do not set stored coverage."""
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    from capitalguard.domain.coverage import interval_delta
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    try:
        row = db_session.get(HistoricalReplayRun, int(run["replay_run_id"]))
        published = datetime.fromisoformat(str(published_at))
    except (KeyError, TypeError, ValueError):
        return None, None
    if row is None or str(row.signal_id) != str(run.get("signal_id")):
        return None, None
    if row.coverage_status in _NON_ADOPTING_COVERAGE:
        return None, "COVERAGE_" + row.coverage_status
    if not (lifecycle == "PENDING_ENTRY" and row.status == "COMPLETED" and row.interval == "1m" and row.coverage_status == "PARTIAL_WINDOW"
            and row.coverage_ratio == 0 and row.actual_start is None and row.actual_end is None):
        return None, "COVERAGE_INCOMPLETE"
    # SQLite returns naive UTC; Telegram's timestamp and the persisted run must agree.
    start = row.window_start.replace(tzinfo=timezone.utc) if row.window_start.tzinfo is None else row.window_start.astimezone(timezone.utc)
    stop = row.window_end.replace(tzinfo=timezone.utc) if row.window_end.tzinfo is None else row.window_end
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    if start != published or stop <= start or row.events:
        return None, "COVERAGE_INCOMPLETE"
    step = interval_delta(row.interval)
    first_open = start.replace(second=0, microsecond=0)
    if first_open < start:
        first_open += step  # no candle whose OHLC includes prices from before publication
    if HistoricalMarketReplayService.candle_is_closed(first_open, step, stop):
        return None, "COVERAGE_INCOMPLETE"  # a candle should have been present in the stored run
    if not HistoricalMarketReplayService.candle_is_closed(first_open, step, now_min):
        return None, "NO_CLOSED_MINUTE"
    return first_open, None


async def personal_gate_facts(db_session, offer: dict, now, provider=None, close_percents=None):
    """Walk completed minutes to the press cutoff with the existing evaluator. Use stored coverage when present;
    for a verified empty fresh run, start at the first minute open at or after publication. Nothing is written."""
    from capitalguard.application.services.lifecycle_service import LifecycleService
    run = offer.get("run") or {}
    raw = run.get("coverage_end")
    try:
        end = datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        end = None
    lifecycle = _PERSONAL_LIFECYCLE.get(str(run.get("lifecycle_status") or "").upper(), str(run.get("lifecycle_status") or "").upper())
    plan = None
    walk_code = None
    ended = None
    now_min = now.replace(second=0, microsecond=0)
    if end is None and not raw:
        end, walk_code = _fresh_personal_walk_start(db_session, run, offer.get("published_at"), now_min, lifecycle)
    verified = end is not None and run.get("replay_run_id") is not None and run.get("signal_id") is not None
    if verified:
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        verdict = None
        try:
            if now_min <= end:
                verdict = {"status": "OPEN", "tp_events": [], "activated": None}
            else:
                verdict = await _follow_gap_verdict(db_session, run, end, now_min, provider, run_id=run.get("replay_run_id"), personal=True)
            plan = LifecycleService.personal_retro_plan(db_session, int(run["signal_id"]), int(run["replay_run_id"]), end, verdict,
                                                        [Decimal(str(c)) for c in (close_percents or [])])
        except _GapWalkIncomplete as exc:
            verdict, walk_code = None, exc.code
        except Exception:
            verdict = None
        if verdict is None:
            verified = False               # a gap that could not be fully checked is not verified evidence
        elif plan is not None and plan.get("reject") in ("ENDED", "WOULD_CLOSE"):
            if plan.get("reject") == "ENDED":
                lifecycle = "CLOSED"           # the walk found the stop or the last target
            ended = _ended_detail(plan, verdict)
    return {"replay_evidence_verified": verified, "lifecycle_status": lifecycle, "plan": plan, "now_min": now_min, "walk_code": walk_code, "ended": ended}


def _ended_detail(plan, verdict):
    """The settlement facts a retry press needs (owner ruling 85437728, reviewer demands): the end price and time (the stop, or the
    last target for a WOULD_CLOSE), EVERY target the full simulation found — the stored run's and the gap's, so an interrupted first
    press never loses a proven target — and, for ENDED, the simulated entry (a row whose entry was never written is settled at it,
    never cancelled, when the simulation did enter). A WOULD_CLOSE never carries the entry: a row nothing was written to is cancelled."""
    tps = plan.get("tps") or []
    if plan.get("reject") == "ENDED":
        if not (isinstance(verdict, dict) and verdict.get("status") == "ENDED" and verdict.get("price") is not None):
            return None
        price, at = verdict["price"], verdict.get("at")
    else:
        if not tps or tps[-1].get("price") is None:
            return None
        price, at = tps[-1]["price"], tps[-1].get("at")
    entry = plan.get("entry") if plan.get("reject") == "ENDED" else None
    return {"price": str(price), "at": at.isoformat() if at else None,
            "tps": [{"index": int(tp["index"]), "price": str(tp.get("price")),
                     "at": tp["at"].isoformat() if tp.get("at") else None} for tp in tps],
            "entry": ({"price": str(entry.get("price")) if entry.get("price") is not None else None,
                       "at": entry["at"].isoformat() if entry.get("at") else None} if entry else None)}


_PLAN_REFUSAL_AR = {
    "ENDED": "انتهت التوصية (لُمس وقف أو هدف).", "STOP_BEFORE_ENTRY": "لُمس الوقف قبل الدخول.",
    "WOULD_CLOSE": "الأهداف المضروبة تُغلق الصفقة.", "NO_VERDICT": "تعذر إكمال المحاكاة الطازجة.",
    "COVERAGE_GAPPED": "توجد فجوة في بيانات المحاكاة الأصلية", "COVERAGE_UNAVAILABLE": "بيانات المحاكاة الأصلية غير متاحة",
    "COVERAGE_INCOMPLETE": "تغطية المحاكاة الأصلية غير مكتملة",
    "NO_CLOSED_MINUTE": "لم تُغلق شمعة دقيقة مكتملة بعد نشر التوصية",
    "WALK_UNAVAILABLE": "تعذر جلب بيانات شموع الدقيقة حتى وقت الضغط",
    "WALK_TIMEOUT": "لم يكتمل مشي الفجوة في الوقت المحدد.", "WALK_HOLE": "ثقب في بيانات الفجوة؛ لا يمكن إكمال المحاكاة.",
}


async def _apply_personal_retro(db_session, lifecycle, item_id: int, plan: dict, now_min) -> str:
    """M3 retro: the entry and the targets the fresh simulation found are written by the ONE personal writer (LifecycleService) at their own candle
    times under REPLAY, silently; the replay marker (= the end of the gap walk) is set LAST, so the retry of a half-done sequence is safe (unique keys).
    Returns the row's state: ACTIVATED (entered) or PENDING_ACTIVATION (not entered yet; it takes the marker too)."""
    from capitalguard.application.services.lifecycle_service import LifecycleService
    state = "PENDING_ACTIVATION"
    entry = plan.get("entry")
    if entry is not None and lifecycle is None:
        raise RuntimeError("The personal writer (LifecycleService) is required to write a replayed entry.")
    if entry is not None:
        await lifecycle.process_user_trade_activation_event(item_id, event_time=entry["at"], source="REPLAY", price=entry.get("price"))
        db_session.expire_all()
        row = db_session.get(UserTrade, item_id)        # a retry finds the entry already written: the state, not the return value, decides
        if row is not None and row.status == UserTradeStatusEnum.ACTIVATED:
            state = "ACTIVATED"
            for tp in plan.get("tps") or []:
                await lifecycle.process_user_trade_tp_hit_event(item_id, int(tp["index"]), tp["price"], event_time=tp["at"], source="REPLAY")
    db_session.expire_all()
    LifecycleService.adopt_historical_run_boundary(db_session, item_id, now_min, allow_personal=True)
    db_session.commit()      # the marker is committed on its own, after the events
    return state


async def _reject_personal_press(query, metadata, batch, trade_service, retry_item, reject, why, now, ended=None) -> None:
    """Answers a refused personal press. On a RETRY (the first press created the row) with a FINAL verdict (the walk ended it, the
    targets would close it, or the stop preceded the entry) the row is SETTLED by the ONE writer (owner ruling 85437728: an entry the
    simulation found but the interrupted sequence never wrote is written first, the written targets count as realized PnL, the rest
    closes at the price the walk ended at, under an explicit RETRO_SETTLED event); a row the simulation NEVER entered and nothing was
    written to is cancelled outright (RETRO_CANCELLED). Anything inconclusive (no verdict, a walk hole or timeout): the row keeps
    RETRO_PENDING for a later press. Without a retry nothing was created, and it says so."""
    if retry_item is not None and reject in ("ENDED", "WOULD_CLOSE", "STOP_BEFORE_ENTRY"):
        lifecycle = getattr(trade_service, "lifecycle_service", None)
        price = Decimal(str(ended["price"])) if ended and ended.get("price") else None
        at = datetime.fromisoformat(str(ended["at"])) if ended and ended.get("at") else None
        tps = [{"index": int(tp["index"]), "price": Decimal(str(tp["price"])),
                "at": datetime.fromisoformat(str(tp["at"])) if tp.get("at") else None} for tp in (ended.get("tps") or [])] if ended else None
        entry = None
        if ended and ended.get("entry") and ended["entry"].get("at"):
            entry = {"price": Decimal(str(ended["entry"]["price"])) if ended["entry"].get("price") else None,
                     "at": datetime.fromisoformat(str(ended["entry"]["at"]))}
        outcome = await lifecycle.settle_retro_user_trade(retry_item, price, at, reject, tps=tps, entry=entry) if lifecycle is not None else None
        if outcome == "CLOSED":
            metadata["personal_result"] = {"trade_id": retry_item, "at": now.isoformat(), "status": "SETTLED", "reject": reject}
            batch.metadata_json = metadata
            await query.message.reply_text(f"⚠️ {why} سُوّيت الصفقة المُنشأة سابقاً عند سعر الإنهاء باحتساب الأهداف المحققة؛ لم يُترك شيء معلّقاً.")
        elif outcome == "CANCELLED":
            metadata["personal_result"] = {"trade_id": retry_item, "at": now.isoformat(), "status": "CANCELLED", "reject": reject}
            batch.metadata_json = metadata
            await query.message.reply_text(f"⚠️ {why} أُلغيت الصفقة الشخصية المُنشأة سابقاً ولم تدخلها المحاكاة ولم يُكتب لها شيء؛ لم يُترك شيء معلّقاً.")
        else:
            await query.message.reply_text(f"⚠️ {why} تعذّرت تسوية الصفقة المُنشأة سابقاً؛ الصف بحاجة لمراجعة.")
    elif retry_item is not None:
        await query.message.reply_text(f"⚠️ {why} الصفقة المُنشأة سابقاً ما تزال بانتظار اكتمال التتبع؛ اضغط «صفقة شخصية» مرة ثانية.")
    else:
        await query.message.reply_text(f"⚠️ {why} لم يُنشأ شيء.")


async def _personal_press(query, context, db_session, db_user, batch_id: int) -> None:
    """Creates a personal pending trade from the result card, only through ContinuumHandoffGate and create_trade_from_forwarding_async
    (status PENDING_ACTIVATION, never ACTIVATED). One decision per batch: the batch row is locked and the outcome recorded on it, so a second press
    answers from the record, and a card already followed (WATCH) or deferred never gets a second item. Nothing is created without this press."""
    from capitalguard.application.services.continuum_handoff_gate import ContinuumHandoffFacts, ContinuumHandoffGate
    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.domain.protection_policy import ProtectionPolicy
    from capitalguard.domain.signal_candidate import CandidateError, from_reading
    from capitalguard.interfaces.telegram.helpers import get_service
    batch = db_session.execute(
        select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id).with_for_update()
    ).scalar_one_or_none()
    if batch is None or not db_user or batch.requested_by_user_id != db_user.id:
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        return
    metadata = dict(batch.metadata_json or {})
    _prev = metadata.get("personal_result") or {}
    retry_item = int(_prev["trade_id"]) if _prev.get("trade_id") and _prev.get("status") == "RETRO_PENDING" else None
    if _prev.get("trade_id") and retry_item is None:
        if _prev.get("status") == "SETTLED":
            await query.answer("سُوّيت صفقتها عند سعر الإنهاء باحتساب الأهداف المحققة.", show_alert=True)
        elif _prev.get("status") == "CANCELLED":
            await query.answer("أُلغيت صفقتها الشخصية: المحاكاة أظهرت انتهاء التوصية.", show_alert=True)
        else:
            await query.answer("سبق إنشاؤها كصفقة شخصية.", show_alert=True)
        return
    if (metadata.get("watch_result") or {}).get("trade_id") or (metadata.get("watch_deferred") or {}).get("trade_id"):
        await query.answer("سبقت إضافتها للمراقبة؛ لا تُنشأ مرة ثانية.", show_alert=True)
        return
    offer = metadata.get("watch_offer")
    if not offer or not (offer.get("reading") or {}).get("market"):
        await query.answer("لا يوجد خيار شخصي لهذه الرسالة.", show_alert=True)
        return
    try:
        published_dt = datetime.fromisoformat(str(offer.get("published_at"))) if offer.get("published_at") else None
    except ValueError:
        published_dt = None
    now = datetime.now(timezone.utc)
    if retry_item is None:      # policy slice A: the 12 h eligibility and the 30-minute card validity govern the FIRST press; a retry settles a row the owner already chose inside those windows
        stale = personal_staleness(published_dt, now)
        if stale:
            await query.answer()
            if stale == "ELIGIBILITY_EXPIRED":
                text = "تجاوزت التوصية أهلية الـ12 ساعة منذ نشرها."
            elif stale == "LIVE_STALE":
                text = "انتهت صلاحيتها كإشارة حية؛ يمكنك مراقبتها فقط."
            else:
                text = "وقت النشر مجهول؛ لا تُنشأ صفقة شخصية."
            await query.message.reply_text(f"⚠️ {text} لم يُنشأ شيء.")
            return
        if card_validity_expired(metadata, batch, now):
            await query.answer()
            await query.message.reply_text("⚠️ انتهت صلاحية البطاقة (30 دقيقة من إصدارها). لم يُنشأ شيء.")
            return
    try:
        candidate = from_reading(offer["reading"], original_published_at=published_dt, channel_info=offer.get("channel"), source_kind="FORWARD", source_text=offer.get("raw_text"))
    except CandidateError:
        await query.answer()
        await query.message.reply_text("⚠️ القراءة غير مكتملة. لم يُنشأ شيء.")
        return
    if candidate.market_assumed:
        await query.answer()
        await query.message.reply_text("⚠️ السوق غير مذكور في النص؛ لا تُنشأ صفقة شخصية. لم يُنشأ شيء.")
        return
    inputs = await personal_gate_facts(db_session, offer, now, close_percents=[t.close_percent for t in candidate.targets])
    facts = ContinuumHandoffFacts(
        parse_complete=True,
        source_trusted=True,                     # the batch is the owner's own (checked above)
        replay_evidence_verified=inputs["replay_evidence_verified"],
        lifecycle_status=inputs["lifecycle_status"],
        duplicate_exists=False,                  # the hinge's dedup ledger answers; a duplicate result creates nothing
        protection_policy=ProtectionPolicy(mode="NONE", active=False, side=("LONG" if str(candidate.side).upper() in ("LONG", "BUY") else "SHORT")),
        consent_given=True,                      # this press is the explicit, undefaulted choice
        idempotency_key=f"tg-personal-{batch_id}",
        audit_ready=True,
    )
    decision = ContinuumHandoffGate().evaluate(facts)
    trade_service = get_service(context, "trade_service", TradeService)
    await query.answer()
    if not decision.approved:
        why = _PLAN_REFUSAL_AR[inputs["walk_code"]] if inputs.get("walk_code") else "؛ ".join(_GATE_REASON_AR.get(code, code) for code in decision.reason_codes)
        if retry_item is not None:      # the row exists: a final verdict cancels it, an inconclusive check keeps it pending
            await _reject_personal_press(query, metadata, batch, trade_service, retry_item, (inputs.get("plan") or {}).get("reject"), why, now, ended=inputs.get("ended"))
        else:
            await query.message.reply_text(f"⚠️ لم تُنشأ صفقة شخصية: {why}.")
        return
    trade_data = {
        "asset": candidate.asset, "side": candidate.side, "entry": candidate.entry, "stop_loss": candidate.stop_loss,
        "targets": [{"price": t.price, "close_percent": t.close_percent} for t in candidate.targets],
        "market": candidate.market, "market_source": "STATED",
    }
    plan = inputs.get("plan") or {}
    if plan.get("reject"):       # stop before the entry, would close the trade, no verdict: refused before anything is created
        await _reject_personal_press(query, metadata, batch, trade_service, retry_item, plan["reject"],
                                     _PLAN_REFUSAL_AR.get(plan["reject"], "لم تُنشأ صفقة شخصية"), now, ended=inputs.get("ended"))
        return
    if retry_item is not None:       # the row exists (created by the first press); only its retroactive writes are retried (unique keys make that safe)
        result = {"success": True, "trade_id": retry_item}
    else:
        result = await trade_service.create_trade_from_forwarding_async(
            user_id=str(db_user.telegram_user_id), trade_data=trade_data, original_text=offer.get("raw_text"), db_session=db_session,
            status_to_set="PENDING_ACTIVATION", original_published_at=published_dt, channel_info=offer.get("channel"), source_type="FORWARD",
        )
    if result.get("success") and result.get("trade_id"):
        item_id = int(result["trade_id"])
        try:
            state = await _apply_personal_retro(db_session, getattr(trade_service, "lifecycle_service", None), item_id, plan, inputs["now_min"])
        except Exception as exc:
            log.warning("Personal retro writes not completed: item=%s error_type=%s", item_id, type(exc).__name__)
            metadata["personal_result"] = {"trade_id": item_id, "at": now.isoformat(), "status": "RETRO_PENDING"}
            batch.metadata_json = metadata
            await query.message.reply_text("⚠️ أُنشئت الصفقة لكن لم يكتمل تتبعها الرجعي. اضغط «صفقة شخصية» مرة ثانية لإكماله.")
            return
        metadata["personal_result"] = {"trade_id": item_id, "at": now.isoformat(), "status": state, "marker": inputs["now_min"].isoformat()}
        batch.metadata_json = metadata
        await query.edit_message_reply_markup(reply_markup=None)
        personal_ref = display_ref_or_unavailable(
            qualified_display_ref(result.get("display_ref"))
            or qualified_display_ref(result.get("public_ref"))
        )
        await query.message.reply_text(
            f"✅ أُنشئت صفقة شخصية ومفعّلة بأثر رجعي. المرجع: {personal_ref}" if state == "ACTIVATED"
            else f"✅ أُنشئت صفقة شخصية بانتظار الدخول. المرجع: {personal_ref}")
        return
    if result.get("duplicate"):
        await query.message.reply_text("⚠️ هذه الإشارة متابَعة مسبقًا. لم يُنشأ شيء.")
        return
    await query.message.reply_text("⚠️ تعذر إنشاء الصفقة الشخصية. لم يُنشأ شيء.")


def _plain(value):
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value if value is None or isinstance(value, (bool, int, float, str)) else str(value)


def record_forward_edit(db_session, db_user, preview: dict) -> bool:
    """v4.1 4d-4: an edit keeps the previous values and logs who/what/when before the simulation re-runs. Append-only list in the batch
    metadata (no table; a failed simulation has no trade yet, so UserTradeEvent.event_data cannot hold it: departure declared in the PR).
    Nothing is deleted. Returns False (and logs) when it could not be written; the caller still re-runs."""
    try:
        batch_id = preview.get("edit_batch_id")
        batch = db_session.get(HistoricalImportBatch, int(batch_id)) if batch_id is not None else None
        if batch is None or not db_user or batch.requested_by_user_id != db_user.id:
            return False
        fields = ("asset", "side", "entry", "stop_loss", "targets", "market", "entry_kind", "leverage", "notes")
        after = _plain({k: preview.get(k) for k in fields})
        md = dict(batch.metadata_json or {})
        log_rows = list(md.get("edit_log") or [])
        prior = _plain(preview.get("prior_values") or {})
        if log_rows:
            prior = log_rows[-1].get("after") or prior     # the previous edit's values are this edit's "before"
        entry = {"at": datetime.now(timezone.utc).isoformat(), "by_user_id": db_user.id, "before": prior, "after": after,
                 "outcome_before": {"batch_status": str(getattr(batch, "status", None)) if getattr(batch, "status", None) is not None else None}}   # v4.1 4e-7: the result before this edit
        reason = str(preview.get("edit_reason") or "").strip()
        if reason:                       # optional free text: never required, never stops the edit
            entry["reason"] = reason[:500]
        log_rows.append(entry)
        md["edit_log"] = log_rows
        batch.metadata_json = md
        db_session.flush()
        preview.pop("edit_reason", None)   # the reason belongs to THIS edit only: the next edit of the same session starts without one
        return True
    except Exception as exc:
        log.warning("forward edit log failed: error_type=%s", type(exc).__name__)
        return False


async def _open_forward_editor(message, context, preview, actor_id=None) -> None:
    """One display route for a legacy edit offer or the private, non-actionable review preview.
    actor_id is the pressing user when reopening from a bot card (never the bot author)."""
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    await tsh.show_forward_draft(message, context, preview, **({'actor_id': actor_id} if actor_id else {}))


async def _edit_press(query, context, db_session, db_user, batch_id: int) -> None:
    """Failed simulation -> the editable draft card from the stored reading (existing text_signal_handler builder and card). The
    edit buttons and «إعادة المحاكاة» there run the historical path again with the edited values."""
    from capitalguard.interfaces.telegram import text_signal_handler as tsh
    batch = db_session.get(HistoricalImportBatch, batch_id)
    offer = dict((batch.metadata_json or {}).get("edit_offer") or {}) if batch is not None else {}
    if batch is None or not db_user or batch.requested_by_user_id != db_user.id or not offer:
        await query.answer("لا يوجد تعديل متاح لهذه الرسالة.", show_alert=True)
        return
    review_only = offer.get("review_only") is True
    receipt = db_session.get(HistoricalForwardReceipt, offer["receipt_id"]) if offer.get("receipt_id") else None
    if review_only:
        if (getattr(query.message, "chat", None) is None or query.message.chat.type != "private"
                or receipt is None or receipt.batch_id != batch_id or receipt.forwarding_user_id != db_user.id
                or receipt.receiver_chat_id != query.message.chat_id or batch.status == "DISMISSED"):
            await query.answer("لا يوجد تعديل متاح لهذه الرسالة.", show_alert=True)
            return
    try:
        published = datetime.fromisoformat(str(offer["published_at"]))
    except (KeyError, ValueError):
        if not review_only:
            await query.answer("لا يوجد وقت نشر أصلي لهذه الرسالة.", show_alert=True)
            return
        published = None
    await query.answer()
    # Stage 8/9 manual-card wiring: the button opens the unified manual
    # card screen first (kind, read/missing, separate denominator), then
    # the existing editor — one path, no parallel correction flow.
    try:
        from capitalguard.application.services.manual_card import manual_card_descriptor
        _descriptor = manual_card_descriptor(
            metadata=(receipt.metadata_json or {}) if receipt else {},
            canonical=offer.get("reading") or {},
            missing_fields=offer.get("missing_fields") or None,
            conflicting_fields=offer.get("conflicting_fields") or None,
            owner_id=db_user.id, receipt_id=offer.get("receipt_id"),
            source={"channel_title": (offer.get("channel") or {}).get("title"),
                    "published_at": offer.get("published_at")})
        await query.message.reply_text(_descriptor["screen_ar"], parse_mode="HTML")
    except Exception as _mc_exc:
        log.warning("Manual card screen failed error_type=%s", type(_mc_exc).__name__)
    preview = tsh.forward_preview_from_reading(offer.get("raw_text") or "", offer.get("reading") or {}, query.message.message_id, published, offer.get("channel"))
    if review_only:
        preview.update(review_only=True, review_actor=query.from_user.id, review_chat=query.message.chat_id,
                       review_structure=offer.get("structured_review") or {}, review_missing=offer.get("missing_fields") or [],
                       review_conflicts=offer.get("conflicting_fields") or [],
                       review_field_evidence=offer.get("field_evidence") or {},
                       review_market_resolution=offer.get("market_resolution") or {},
                       stop_close=(offer.get("reading") or {}).get("stop_close"))
    else:
        preview["edit_batch_id"] = batch_id
        preview["prior_values"] = _plain(offer.get("reading") or {})
    preview["source_message_id"] = offer.get("source_message_id") or (offer.get("channel") or {}).get("message_id")
    # Private correction preview only: carry the declared reading source so a
    # local fallback is announced there, never on the result card.
    _projection = ((getattr(receipt, "metadata_json", None) or {}).get("semantic_projection") or {}) if receipt else {}
    if _projection.get("reading_source"):
        preview["reading_source"] = _projection["reading_source"]
    if (receipt and receipt.batch_id == batch_id and receipt.forwarding_user_id == db_user.id
            and receipt.receiver_chat_id == query.message.chat_id):
        from capitalguard.application.services.historical_confirmed_correction import source_binding
        preview["original_source"] = source_binding(receipt)
    await _open_forward_editor(query.message, context, preview,
                               actor_id=getattr(getattr(query, 'from_user', None), 'id', None))
    if not review_only:
        await tsh.send_edit_reason_prompt(query.message, preview)


@uow_transaction
@require_active_user
async def historical_preview_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    query = update.callback_query
    if not query or not db_user or not query.data:
        return
    try:
        _, batch_text, action = query.data.split(":", 2)
        batch_id = int(batch_text)
        if action == "WATCH":
            await _watch_press(query, context, db_session, db_user, batch_id)
            return
        if action == "PERSONAL":
            await _personal_press(query, context, db_session, db_user, batch_id)
            return
        if action == "EDIT":
            await _edit_press(query, context, db_session, db_user, batch_id)
            return
        if action == "COMPLETE_SIM":
            await _complete_sim_press(query, context, db_session, db_user, batch_id)
            return
        batch = HistoricalForwardingService().apply_preview_decision(
            db_session,
            batch_id=batch_id,
            requested_by_user_id=db_user.id,
            action=action,
        )
        await query.answer()
        messages = {
            "IMPORT_HISTORICAL": "✅ تم إرسال الدفعة إلى طابور مراجعة المالك. لا تزال الأدلة والمحاكاة التاريخية خطوتين منفصلتين.",
            "TRACK_ONLY": "✅ تم حفظ الدفعة كتتبع فقط. لم تُنشأ توصية أو صفقة أو محاكاة تاريخية.",
            "DISMISS": "✅ تم تجاهل الدفعة. لم تُنشأ توصية أو صفقة أو دليل تاريخي.",
        }
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            f"{messages[action]}\nمرجع الدفعة: {display_ref_or_unavailable(getattr(batch, 'batch_ref', None))}"
            f"\nالحالة: {arabic_status_label(getattr(batch, 'status', None))}"
        )
    except (ValueError, HistoricalSignalValidationError) as exc:
        await query.answer("تعذر تطبيق القرار", show_alert=True)
        rejection = _safe_rejection_text(exc)
        if not any("\u0600" <= ch <= "\u06ff" for ch in rejection):
            rejection = _REJECTED_FALLBACK
        await query.message.reply_text(f"⚠️ رُفض القرار التاريخي: {rejection}")


def _allowed(db_user, update) -> bool:
    return bool(_is_admin_private_user(update) or (db_user and db_user.user_type == UserType.ANALYST))


def _resolve_batch_id_arg(db_session, value: str) -> int | None:
    """Batch argument as displayed: the stored ``batch_ref`` (e.g. HIMP-…)
    or the numeric id older usage accepted.  Ownership/admin checks in the
    callers are unchanged; this only resolves the identifier."""
    text = (value or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,9}", text) and int(text) < 2**31:
        return int(text)
    if not text or len(text) > 48 or any(ch.isspace() for ch in text):
        return None
    return db_session.query(HistoricalImportBatch.id).filter(
        HistoricalImportBatch.batch_ref == text
    ).scalar()


def _parse_channel_arg(context: ContextTypes.DEFAULT_TYPE) -> str | None:
    args = list(context.args or [])
    return args[0].strip() if args else None


def _resolve_catalog(db_session, value: str):
    value = value.strip()
    catalog = None
    if len(value) <= 20 and value.lstrip("-").isdecimal():
        catalog = db_session.query(ChannelCatalog).filter(
            ChannelCatalog.telegram_channel_id == int(value)
        ).one_or_none()
    if catalog is None:
        catalog = db_session.query(ChannelCatalog).filter(
            (ChannelCatalog.channel_code == value) | (ChannelCatalog.public_ref == value)
        ).one_or_none()
    return catalog


def _catalog_label(catalog: ChannelCatalog) -> str:
    code = catalog.channel_code or catalog.public_ref or "(no code)"
    title = catalog.title or "Untitled channel"
    return f"{code} | {title} | telegram_channel_id={catalog.telegram_channel_id}"


@uow_transaction
@require_active_user
async def historical_channels_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Show readable channel titles without exposing internal routing identifiers."""
    if not update.message or not db_user:
        if update.message:
            await update.message.reply_text("🚫 يلزم حساب نشط لعرض مصادر التدقيق التاريخي.")
        return

    catalogs = db_session.execute(
        select(ChannelCatalog)
        .where(ChannelCatalog.is_active.is_(True))
        .order_by(ChannelCatalog.channel_code, ChannelCatalog.id)
    ).scalars().all()
    shadows = db_session.execute(
        select(HistoricalShadowChannel)
        .order_by(HistoricalShadowChannel.last_seen_at.desc(), HistoricalShadowChannel.id.desc())
    ).scalars().all()
    if not catalogs and not shadows:
        _batch_id = context.user_data.get(BATCH_KEY) or context.user_data.get(AUTO_BATCH_KEY)
        _batch_state = "لا دفعة تاريخية نشطة لك الآن."
        if _batch_id:
            _batch = db_session.get(HistoricalImportBatch, _batch_id)
            if _batch is not None and _batch.requested_by_user_id == db_user.id:
                _batch_state = "لديك دفعة تاريخية قائمة؛ حالتها في /historical_forward_status."
        await update.message.reply_text(
            "📭 لا توجد قنوات تدقيق تاريخي معروضة بعد.\n"
            "الخطوة التالية: أعد توجيه رسالة القناة الأصلية هنا كما هي، فيُكتشف مصدرها ويُدقَّق تاريخياً دون تسجيل مسبق.\n"
            f"حالة دفعتك: {_batch_state}")
        return

    lines = ["📚 مصادر التدقيق التاريخي"]
    lines.extend(f"{index}. {catalog.title or 'قناة بلا اسم'} | مصدر معتمد"
                 for index, catalog in enumerate(catalogs, start=1))
    listed_ids = {catalog.telegram_channel_id for catalog in catalogs}
    shadows = [shadow for shadow in shadows if shadow.telegram_channel_id not in listed_ids]
    statuses = {"UNCLAIMED": "مكتشفة، لم تُنسب بعد", "CLAIMED": "مكتشفة، أُسندت"}
    lines.extend(f"{len(catalogs) + index}. {shadow.title or 'قناة بلا اسم'} | "
                 f"{statuses.get(shadow.claim_status, 'مكتشفة، الحالة غير متاحة')}"
                 for index, shadow in enumerate(shadows, start=1))
    lines.append("\nأعد توجيه رسالة القناة الأصلية للتدقيق. وتبقى مراجعة الدفعات متاحة عند الحاجة.")
    await update.message.reply_text("\n".join(lines))


async def historical_forward_status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Read the current or requested batch without creating accounts or changing state."""
    if not update.message:
        return
    actor = update.effective_user
    if actor is None or getattr(update.effective_chat, "type", None) != "private":
        await update.message.reply_text("⚠️ الدفعة التاريخية غير متاحة في هذه المحادثة.")
        return
    args = context.args or []
    batch_arg = None
    if args:
        if len(args) != 1:
            await update.message.reply_text("الاستخدام: /historical_forward_status [مرجع الدفعة]")
            return
        batch_arg = args[0]
        batch_id = None
    else:
        batch_id = context.user_data.get(BATCH_KEY) or context.user_data.get(AUTO_BATCH_KEY)
    if batch_arg is not None:
        # Local shape guard only (no resolution, no query): an overlong or
        # malformed argument gets the Arabic usage without opening a session.
        _arg_text = batch_arg.strip()
        if not _arg_text or len(_arg_text) > 48 or any(ch.isspace() for ch in _arg_text):
            await update.message.reply_text("الاستخدام: /historical_forward_status [مرجع الدفعة]")
            return
    with independent_read_session() as session:
        # Account first: an unknown/inactive account never reaches batch-ref
        # resolution (no batch_ref query is spent on it).
        db_user = UserRepository(session).find_by_telegram_id(actor.id)
        if db_user is None or not db_user.is_active:
            text, parse_mode = "🚫 يلزم حساب نشط قائم لفحص الحالة التاريخية.", None
        elif batch_arg is not None and (
            batch_id := _resolve_batch_id_arg(session, batch_arg)) is None:
            # Nonexistent and unowned batches answer identically: the reply
            # must not reveal whether the batch exists. Usage stays with the
            # local shape guard above (malformed/overlong, before session).
            text, parse_mode = "⚠️ الدفعة التاريخية غير متاحة في هذه المحادثة.", None
        elif not batch_id:
            text = ("ℹ️ لا توجد دفعة إعادة توجيه تاريخية نشطة.\n"
                    "أعد توجيه أي رسالة قناة هنا لبدء الاستلام التاريخي التلقائي.")
            parse_mode = None
        else:
            batch = session.get(HistoricalImportBatch, batch_id)
            if batch is None or (batch.requested_by_user_id != db_user.id and not _is_admin_private_user(update)):
                text, parse_mode = "⚠️ الدفعة التاريخية غير متاحة في هذه المحادثة.", None
            else:
                text, parse_mode = _batch_review_view(session, batch).text, "HTML"
    await update.message.reply_text(text, parse_mode=parse_mode)


@uow_transaction
@require_active_user
async def historical_forward_start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if not update.message or not _allowed(db_user, update):
        if update.message:
            await update.message.reply_text("🚫 إعادة التوجيه التاريخية مقصورة على المحللين والمسؤولين.")
        return ConversationHandler.END
    channel_arg = _parse_channel_arg(context)
    if not channel_arg:
        await update.message.reply_text("الاستخدام: /historical_forward_start <رمز القناة أو معرّفها في تيليجرام>")
        return ConversationHandler.END
    catalog = _resolve_catalog(db_session, channel_arg)
    if not catalog:
        await update.message.reply_text(
            "❌ القناة غير مسجلة في قائمة المصادر المعتمدة.\n"
            "استخدم /historical_channels لعرض مصادر التدقيق التاريخي."
        )
        return ConversationHandler.END
    service = HistoricalForwardingService()
    batch = service.start_batch(
        db_session,
        channel_catalog_id=catalog.id,
        requested_by_user_id=db_user.id,
        expected_source_chat_id=catalog.telegram_channel_id,
        mode="BATCH",
    )
    _declare_staging_session(context, batch.id)
    channel_ref = display_ref_or_unavailable(
        qualified_owner_code(catalog.channel_code, "CH") or qualified_display_ref(catalog.public_ref)
    )
    await update.message.reply_text(
        "✅ فُتحت جلسة تجهيز تاريخية معلنة (staging) لهذه القناة. أعد توجيه رسائل المصدر الآن؛ "
        "ستدخل هذه الجلسة وحدها حتى تنهيها أو تلغيها، وبعدها تعود إعادة التوجيه إلى الاستلام المباشر.\n"
        "استخدم /historical_forward_status لفحص الدفعة الحالية.\n"
        "استخدم /historical_forward_finish لإنشاء معاينة، أو "
        "/historical_forward_cancel لتجاهل التجهيز.\n"
        f"مرجع القناة: {channel_ref}"
    )
    return STAGING


@uow_transaction
@require_active_user
async def historical_forward_one_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    if not update.message or not _allowed(db_user, update):
        if update.message:
            await update.message.reply_text("🚫 إعادة التوجيه التاريخية مقصورة على المحللين والمسؤولين.")
        return ConversationHandler.END
    channel_arg = _parse_channel_arg(context)
    if not channel_arg:
        await update.message.reply_text("الاستخدام: /historical_forward_one <رمز القناة أو معرّفها في تيليجرام>")
        return ConversationHandler.END
    catalog = _resolve_catalog(db_session, channel_arg)
    if not catalog:
        await update.message.reply_text(
            "❌ القناة غير مسجلة في قائمة المصادر المعتمدة.\n"
            "استخدم /historical_channels لعرض مصادر التدقيق التاريخي."
        )
        return ConversationHandler.END
    batch = HistoricalForwardingService().start_batch(
        db_session,
        channel_catalog_id=catalog.id,
        requested_by_user_id=db_user.id,
        expected_source_chat_id=catalog.telegram_channel_id,
        mode="SINGLE",
        max_records=1,
    )
    _declare_staging_session(context, batch.id)
    await update.message.reply_text(
        "✅ فُتحت جلسة تجهيز تاريخية معلنة (staging) لرسالة واحدة. أعد توجيه رسالة مصدر واحدة فقط؛ "
        "بعدها تعود إعادة التوجيه إلى الاستلام المباشر."
    )
    return STAGING


@uow_transaction
@require_active_user
async def historical_forward_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    batch_id = context.user_data.get(BATCH_KEY)
    message = update.message
    if not message:
        return STAGING
    if not batch_id or not _allowed(db_user, update):
        if _allowed(db_user, update):
            await message.reply_text(
                "⚠️ لم تُرفق هذه الرسالة بدفعة تاريخية نشطة. "
                "استخدم /historical_forward_start أولاً."
            )
        return STAGING

    receipt = HistoricalForwardingService().stage_message(
        db_session,
        batch_id=batch_id,
        message=_forwarded_input(message, user_id=db_user.id, details=_origin_details(message), direct=False),
    )
    await _materialize_historical_content(db_session, db_user, receipt)
    batch = db_session.get(HistoricalImportBatch, batch_id)
    expected_source_chat_id = (batch.metadata_json or {}).get("expected_source_chat_id") if batch else None
    if receipt.validation_status == "REJECTED_CHANNEL":
        reply = (
            "📥 رُفضت الرسالة: القناة غير مطابقة\n"
            "مصدر الرسالة المعاد توجيهها لا يطابق القناة المعتمدة المختارة. "
            "استخدم /historical_channels وأعد البدء بالرمز المطابق."
        )
    elif receipt.validation_status == "REJECTED_ORIGIN":
        reply = (
            "📥 رُفضت الرسالة: المنشأ غير قابل للتحقق\n"
            "لم يعرض تيليجرام منشأ قناة قابلاً للتحقق. أعد توجيه الرسالة الأصلية لا نسخة منها."
        )
    elif receipt.validation_status == "REJECTED_PLAN_LIMIT":
        plan_limit = (receipt.metadata_json or {}).get("plan_limit") or {}
        from capitalguard.interfaces.telegram.private_face import plan_limit_text
        reply = plan_limit_text(
            f"إعادة التوجيه التاريخية اليومي ({plan_limit.get('used')}/{plan_limit.get('limit')})",
            plan_limit.get('resets_at'),
            alternative="انتظر تصفير العدد، أو تابع توصياتك الحالية من /open؛ لم يُحفظ شيء من هذه الرسالة.")
    else:
        reply = f"📥 حالة الاستلام: {arabic_status_label(receipt.validation_status)}"
    trace = _intake_trace_suffix(getattr(batch, "batch_ref", None), html=False)
    single = bool(batch and (batch.metadata_json or {}).get("mode") == "SINGLE")
    summary = None
    if single:
        preview = HistoricalForwardingService().preview_batch(db_session, batch_id=batch_id)
        summary = (f"المعاينة جاهزة: مقبولة {preview.accepted_records}، مرفوضة {preview.rejected_records}. "
                   "لم تُنشأ توصية حية.")

    async def present():
        if single:
            _clear_staging_session(context)
        await message.reply_text(reply + trace + (f"\n\n{summary}" if summary else ""))

    if not queue_telegram_after_commit(db_session, present):
        await present()
    return ConversationHandler.END if single else STAGING


def _private_directed_finish(fn):
    @wraps(fn)
    async def guarded(update, context, *args, **kwargs):
        if getattr(update.effective_chat, "type", None) != "private":
            if update.message:
                await update.message.reply_text("🚫 إنهاء الدفعة التاريخية متاح في محادثة خاصة فقط.")
            return ConversationHandler.END
        return await fn(update, context, *args, **kwargs)

    return guarded


@_private_directed_finish
@uow_transaction
@require_active_user
async def historical_forward_finish_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    batch_id = context.user_data.get(BATCH_KEY)
    if not update.message or not batch_id:
        if update.message:
            await update.message.reply_text(
                "ℹ️ لا توجد دفعة تاريخية نشطة. استخدم /historical_forward_start <رمز القناة أو معرّفها في تيليجرام> أولاً."
            )
        return ConversationHandler.END
    batch = db_session.get(HistoricalImportBatch, batch_id)
    if not batch or batch.requested_by_user_id != db_user.id:
        await update.message.reply_text("⚠️ الدفعة التاريخية غير متاحة في هذه المحادثة.")
        return ConversationHandler.END
    HistoricalForwardingService().preview_batch(db_session, batch_id=batch_id)
    view = _batch_review_view(db_session, batch)

    async def present():
        _clear_staging_session(context)
        await update.message.reply_text(view.text, parse_mode="HTML")

    if not queue_telegram_after_commit(db_session, present):
        await present()
    return ConversationHandler.END


@uow_transaction
@require_active_user
async def historical_forward_review_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Approve or reject a dry-run batch; approval never creates live entities."""
    if not update.message:
        return
    if not _is_admin_private_user(update):
        await update.message.reply_text("🚫 مراجعة الدفعة التاريخية مقصورة على الإدارة.")
        return
    if len(context.args or []) < 2:
        await update.message.reply_text("الاستخدام: /historical_forward_review <مرجع الدفعة> <approve|reject> [ملاحظة]")
        return
    try:
        batch_id = _resolve_batch_id_arg(db_session, context.args[0])
        if batch_id is None:
            raise HistoricalOwnerReviewError("batch not found")
        decision = context.args[1].strip().lower()
        if decision not in {"approve", "reject"}:
            raise HistoricalOwnerReviewError("decision must be approve or reject")
        note = " ".join(context.args[2:]).strip() or None
        batch = HistoricalOwnerReviewService().review_batch(
            db_session,
            batch_id=batch_id,
            reviewer_user_id=db_user.id,
            approved=decision == "approve",
            note=note,
        )
        await update.message.reply_text(
            "✅ سُجّلت مراجعة الدفعة التاريخية\n"
            f"مرجع الدفعة: {display_ref_or_unavailable(getattr(batch, 'batch_ref', None))}\n"
            f"الحالة: {arabic_status_label(getattr(batch, 'status', None))}\n"
            "يبقى إدخال الأدلة خطوة مضبوطة منفصلة."
        )
    except (ValueError, HistoricalOwnerReviewError) as exc:
        _rejection = _safe_rejection_text(exc)
        if not any("\u0600" <= ch <= "\u06ff" for ch in _rejection):
            _rejection = _REJECTED_FALLBACK
        await update.message.reply_text(f"⚠️ رُفض الطلب: {_rejection}")


@uow_transaction
@require_active_user
async def historical_forward_ingest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE, db_session, db_user, **kwargs):
    """Ingest reviewed receipts as immutable evidence; never creates live entities."""
    if not update.message:
        return
    if not _is_admin_private_user(update):
        await update.message.reply_text("🚫 إدخال الأدلة مقصور على الإدارة.")
        return
    if not context.args:
        await update.message.reply_text("الاستخدام: /historical_forward_ingest <مرجع الدفعة>")
        return
    try:
        batch_id = _resolve_batch_id_arg(db_session, context.args[0])
        if batch_id is None:
            raise HistoricalEvidenceIngestionError("batch not found")
        ingested, skipped, deferred = HistoricalEvidenceIngestionService().ingest_reviewed_batch(
            db_session,
            batch_id=batch_id,
            reviewer_user_id=db_user.id,
        )
        _batch_row = db_session.get(HistoricalImportBatch, batch_id)
        await update.message.reply_text(
            "✅ اكتمل إدخال الأدلة التاريخية\n"
            f"مرجع الدفعة: {display_ref_or_unavailable(getattr(_batch_row, 'batch_ref', None))}\n"
            f"أُدخل: {ingested}\n"
            f"تُخطّي: {skipped}\n"
            f"أُجّل: {deferred}\n"
            "لم تُنشأ توصية حية أو مركز متداول."
        )
    except (ValueError, HistoricalEvidenceIngestionError) as exc:
        _rejection = _safe_rejection_text(exc)
        if not any("\u0600" <= ch <= "\u06ff" for ch in _rejection):
            _rejection = _REJECTED_FALLBACK
        await update.message.reply_text(f"⚠️ رُفض الطلب: {_rejection}")


async def historical_forward_cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_staging_session(context)
    if update.message:
        await update.message.reply_text("🛑 أُلغي تجهيز إعادة التوجيه التاريخية. لم تُدخل أي أدلة.")
    return ConversationHandler.END


def _end_named_conversation(update, context, name: str) -> bool:
    """Remove one named group-0 conversation state for this chat/user.

    PTB runs one handler per group, so a navigation press taken by one
    armed dialogue never reaches another armed dialogue in the same group;
    the first dialogue ends the other explicitly instead of leaving it
    armed behind the navigation. Same registry lookup pattern as
    conversation_handlers._creation_conversation_state. Returns True if a
    live state was removed; any lookup problem is logged by type only and
    reported as False, never raised into the navigation.
    """
    try:
        app = getattr(context, "application", None)
        chat, user = update.effective_chat, update.effective_user
        if app is None or chat is None or user is None:
            return False
        for handler in app.handlers.get(0, []):
            if isinstance(handler, ConversationHandler) and handler.name == name:
                key = (chat.id, user.id)
                was_active = handler._conversations.pop(key, None) is not None
                job = handler.timeout_jobs.pop(key, None)
                if job is not None:
                    job.schedule_removal()
                return was_active
    except Exception as exc:
        log.warning("ending %s conversation failed (%s)", name, type(exc).__name__)
    return False


def end_staging_conversation(update, context) -> bool:
    """End the declared staging session from another dialogue's nav exit.

    Linking is registered before staging in group 0, so when both waits
    are armed a navigation press is taken by linking alone and staging
    would stay armed behind it (reviewer 2026-12-29 14:46 Aden). Same
    session cleanup as explicit cancel; the batch itself and any auto
    (Direct) batch are untouched.
    """
    _clear_staging_session(context)
    return _end_named_conversation(update, context, "historical_forwarding_intake")


async def nav_exit_staging(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main-menu navigation ends the declared staging session, then navigates.

    STAGING matched only its commands, so a navigation press navigated
    (commands.py, same group) while the declared session stayed armed
    behind it: a forward sent later, meant as Direct intake, would be
    staged into the old batch instead. Same session cleanup as explicit
    cancel, without the cancellation reply; the batch itself is untouched,
    exactly as on cancel, and an auto (Direct) batch is never cleared here.
    STAGING is registered before creation/log/management in group 0, so
    this handler takes the press alone: every other named dialogue armed
    at the same time (link wait, creation, log, partial/user-trade
    close) ends too instead of staying armed behind the navigation.
    """
    _clear_staging_session(context)
    end_other_nav_dialogues(
        update, context, exclude="historical_forwarding_intake")
    await dispatch_main_menu_nav(update, context)
    return ConversationHandler.END


def register_historical_forwarding_handlers(application: Application):
    register_ai_retry_sweeper(application)
    from capitalguard.interfaces.telegram.historical_receipt_retry import register_receipt_retry_sweeper
    register_receipt_retry_sweeper(application)  # dark unless HISTORICAL_AI_RECEIPT_RETRY_ENABLED=1
    from capitalguard.interfaces.telegram.simulation_completion_sweeper import register_simulation_completion_sweeper
    register_simulation_completion_sweeper(application)  # ق-9: hourly, always on (no dark flag per the phase)
    from capitalguard.interfaces.telegram.portfolio_builder import register_portfolio_builder_handlers
    register_portfolio_builder_handlers(application)  # بنّاء المحفظة الشخصية (خطة v5)
    conversation = ConversationHandler(
        entry_points=[
            CommandHandler("historical_forward_start", historical_forward_start_cmd),
            CommandHandler("historical_forward_one", historical_forward_one_cmd),
        ],
        states={
            STAGING: [
                MessageHandler(filters.Text(list(MAIN_MENU_NAV_TEXTS)) & ~filters.FORWARDED, nav_exit_staging),
                # Forwards are NOT captured here: the single entry handler
                # below routes them by declared-session state, so staging
                # can never silently take a Direct forward.
                CommandHandler("historical_forward_status", historical_forward_status_cmd),
                CommandHandler("historical_forward_finish", historical_forward_finish_cmd),
                CommandHandler("historical_forward_cancel", historical_forward_cancel_cmd),
            ]
        },
        fallbacks=[CommandHandler("historical_forward_cancel", historical_forward_cancel_cmd)],
        name="historical_forwarding_intake",
        per_user=True,
        per_chat=True,
        per_message=False,
        persistent=False,
        conversation_timeout=1800,
    )
    application.add_handler(conversation, group=0)
    application.add_handler(
        MessageHandler(
            filters.FORWARDED & ~filters.COMMAND & filters.ChatType.PRIVATE,
            consumes_update(historical_forward_entry_handler),
        ),
        group=0,
    )
    application.add_handler(CommandHandler("historical_channels", historical_channels_cmd), group=0)
    application.add_handler(CommandHandler("historical_forward_status", historical_forward_status_cmd), group=0)
    application.add_handler(CommandHandler("historical_forward_review", historical_forward_review_cmd), group=0)
    application.add_handler(CommandHandler("historical_forward_ingest", historical_forward_ingest_cmd), group=0)
    application.add_handler(CallbackQueryHandler(historical_preview_decision_callback, pattern=rf"^{PREVIEW_ACTION_PREFIX}:"), group=0)
