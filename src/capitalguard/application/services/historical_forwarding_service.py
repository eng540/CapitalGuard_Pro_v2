from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
from typing import Any, Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from capitalguard.infrastructure.db.models import (
    ChannelCatalog,
    HistoricalShadowChannel,
    HistoricalFinancialCandidate,
    HistoricalForwardReceipt,
    HistoricalCanonicalMessage,
    HistoricalImportBatch,
    HistoricalMessageRevision,
    HistoricalRecommendationDraft,
    HistoricalReplayRun,
    HistoricalSignalMaterialization,
)

from .historical_channel_classification import (
    ANALYSIS_WITHOUT_NUMBERS, CLASSIFIED_ONLY, TARGET_STUDY, classify_message, summarize_observed_receipts,
)
from .historical_evidence_ingestion_service import (
    HistoricalEvidenceIngestionError,
    HistoricalEvidenceIngestionService,
)
from .historical_market_replay_service import HistoricalMarketReplayService
from .historical_message_foundation_service import HistoricalMessageFoundationService
from .historical_outcome_reconciliation_service import TimelineEventInput
from .historical_replay_gate_service import HistoricalReplayGateService
from .historical_signal_materialization_service import (
    HistoricalSignalMaterializationBlocked,
    HistoricalSignalMaterializationService,
)
from .historical_signal_service import HistoricalSignalService, HistoricalSignalValidationError, HistoricalValidationReason

logger = logging.getLogger(__name__)



_GATE_LOG = logging.getLogger(__name__)


def _safe_validation_reason(exc: BaseException) -> str:
    """Static message of our own validation error only; every other exception logs nothing but its type."""
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError

    if isinstance(exc, HistoricalSignalValidationError):
        return str(exc)[:200]
    if isinstance(exc, ValueError) and str(exc).startswith(("Historical bounds", "Historical coverage", "Unsupported historical interval", "max_pages")):
        return str(exc)[:200]  # only our own static bounds/interval messages, so a failed replay is diagnosable
    return "-"


def _known_failure_reason(exc: BaseException) -> str | None:
    """The card's failure code for a replay exception: a known, closed-set code only, never raw text.

    The producer (replay_candles) names its cause on ``exc.reason`` (a
    ``HistoricalValidationReason``, whose values include the two SANITY_*
    causes). Only that closed set passes, so the card can name the specific
    Arabic cause; an unknown code — including an unknown SANITY_* prefix in
    ``reason`` or in the exception text — stays None and the card shows its
    honest generic line instead of interpreting an unknown cause.
    """
    reason = getattr(exc, "reason", None)
    value = getattr(reason, "value", reason)
    if isinstance(value, str) and value in {r.value for r in HistoricalValidationReason}:
        return value
    return None


def _safe_error_detail(exc: BaseException) -> str:
    """Where a replay error was raised (module:function:line of the innermost frame) and its message with quoted text and
    long digit runs masked. For diagnosing a code error without logging prices, ids or provider bodies."""
    import re
    import traceback

    try:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        where = f"{frame.filename.rsplit('/', 1)[-1]}:{frame.name}:{frame.lineno}"
    except (IndexError, AttributeError):
        where = "-"
    # Whitelist: only short plain lowercase words survive. Anything with digits, capitals, hyphens or quotes is masked.
    words = [w if re.fullmatch(r"[a-z]{1,16}", w) else "#" for w in re.split(r"\s+", str(exc).strip())[:24]]
    text = " ".join(words)[:160]
    try:
        app = [f for f in traceback.extract_tb(exc.__traceback__) if "capitalguard" in f.filename.replace("\\", "/")]
        app_where = f"{app[-1].filename.rsplit('/', 1)[-1]}:{app[-1].name}:{app[-1].lineno}" if app else "-"
    except (IndexError, AttributeError):
        app_where = "-"
    return f"{type(exc).__name__}@{where} app={app_where} msg={text or '-'}"

@dataclass(frozen=True)
class ForwardedMessageInput:
    receiver_chat_id: int
    receiver_message_id: int
    forwarding_user_id: int | None
    source_chat_id: int | None
    source_message_id: int | None
    source_origin_type: str
    source_message_timestamp: datetime | None
    raw_text: str | None
    source_message_revision: int = 0
    source_edit_date: datetime | None = None
    source_reply_to_message_id: int | None = None
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class ForwardingPreview:
    batch_id: int
    total_records: int
    accepted_records: int
    rejected_records: int
    duplicate_records: int
    hidden_origin_records: int
    manifest: dict[str, Any]
    trace_ref: str | None = None
    channel_message_cohort: dict | None = None


class _StaticCandleProvider:
    """Adapter used after the network fetch has completed outside G6 writes."""

    def __init__(self, candles, endpoint: str | None):
        self.candles = list(candles)
        self.endpoint = endpoint

    def fetch(self, **kwargs):
        return list(self.candles), self.endpoint


def _plain_number(value):
    """A stored decimal string without padding zeros ("150.00000000" -> "150"); anything else is returned unchanged."""
    if value in (None, ""):
        return value
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return value
    if not number.is_finite():
        return value
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text



def duplicate_reprocess_plan(canonical_targets, fresh_reading) -> dict | None:
    """Phase-10 (ح): a re-received duplicate whose stored reading has defective
    shares (absent/zero/unobserved/conflicting) is reprocessed from the fresh
    AI reading when that reading carries complete observed shares bound to
    the same target prices. The original record is never mutated or deleted,
    the duplicate stays outside the measurement denominator, and the lineage
    is declared. Returns {targets, entry_levels, lineage} or None."""
    if not isinstance(fresh_reading, dict):
        return None
    canonical = [t for t in (canonical_targets or []) if isinstance(t, dict)]
    fresh = [t for t in (fresh_reading.get("targets") or []) if isinstance(t, dict)]
    if not canonical or len(canonical) != len(fresh) or len(fresh) < 2:
        return None
    def _dec(v):
        try:
            return Decimal(str(v).replace(",", ""))
        except Exception:
            return None
    if any(_dec(c.get("price")) is None or _dec(c.get("price")) != _dec(f.get("price"))
           for c, f in zip(canonical, fresh)):
        return None
    def _complete(rows, *, observed_required):
        shares = [_dec(r.get("close_percent", r.get("pct"))) for r in rows]
        if any(v is None or v <= 0 or v > 100 for v in shares):
            return None
        if observed_required and any(r.get("pct_observed") is not True and r.get("share_source") != "STATED"
                                     for r in rows):
            return None
        total = sum(shares)
        return shares if Decimal("99.9") <= total <= Decimal("100") else None
    if _complete(canonical, observed_required=False) is not None and all(
            c.get("pct_observed") is True or c.get("share_source") == "STATED" for c in canonical):
        return None  # stored shares already complete and observed: plain reuse
    fresh_shares = _complete(fresh, observed_required=True)
    if fresh_shares is None:
        return None
    targets = [{"price": str(_dec(f.get("price"))), "close_percent": float(share),
                "pct_observed": True, "share_source": "STATED", "index": i}
               for i, (f, share) in enumerate(zip(fresh, fresh_shares), 1)]
    levels = [lv for lv in (fresh_reading.get("entry_levels") or []) if isinstance(lv, dict)]
    entry_levels = levels if len(levels) >= 2 else None
    return {"targets": targets, "entry_levels": entry_levels,
            "lineage": {"reason": "DUPLICATE_REPROCESS_DEFECTIVE_SHARES",
                        "shares_pct": [str(x) for x in fresh_shares],
                        "reader_version": fresh_reading.get("reader_version"),
                        "denominator": 0}}


class HistoricalForwardingService:
    """Stages user-forwarded Telegram messages for historical review only."""

    SOURCE_KIND = "TELEGRAM_FORWARD"
    AUTO_PROGRESS_POLICY = "HISTORICAL_AUTO_PROGRESS_V1"
    VALID_ORIGIN_TYPES = {"CHANNEL", "MESSAGE_ORIGIN_CHANNEL"}

    @staticmethod
    def _log_receipt_decision(receipt: HistoricalForwardReceipt, *, item: Mapping[str, Any], decision: str) -> None:
        """Emit one privacy-safe, joinable decision record for operational diagnosis."""
        logger.info(
            "Historical forwarding decision "
            "batch_id=%s receipt_id=%s receiver_chat_id=%s receiver_message_id=%s "
            "source_chat_id=%s source_message_id=%s source_revision=%s content_hash=%s "
            "validation_status=%s decision=%s status=%s materialization_status=%s "
            "replay_status=%s coverage_status=%s previous_receipt_id=%s "
            "canonical_message_id=%s replay_run_id=%s",
            receipt.batch_id,
            receipt.id,
            receipt.receiver_chat_id,
            receipt.receiver_message_id,
            receipt.source_chat_id,
            receipt.source_message_id,
            receipt.source_message_revision,
            receipt.content_hash,
            receipt.validation_status,
            decision,
            item.get("status"),
            item.get("materialization_status"),
            item.get("replay_status"),
            item.get("coverage_status"),
            item.get("previous_receipt_id"),
            item.get("canonical_message_id"),
            item.get("run_id") or item.get("replay_run_id"),
        )

    def __init__(
        self,
        signal_service: HistoricalSignalService | None = None,
        message_foundation_service: HistoricalMessageFoundationService | None = None,
        evidence_ingestion_service: HistoricalEvidenceIngestionService | None = None,
        materialization_service: HistoricalSignalMaterializationService | None = None,
        replay_service: HistoricalMarketReplayService | None = None,
        replay_gate_service: HistoricalReplayGateService | None = None,
    ):
        self.signal_service = signal_service or HistoricalSignalService()
        self.message_foundation_service = message_foundation_service or HistoricalMessageFoundationService()
        self.evidence_ingestion_service = evidence_ingestion_service or HistoricalEvidenceIngestionService(self.signal_service)
        self.materialization_service = materialization_service or HistoricalSignalMaterializationService()
        self.replay_service = replay_service or HistoricalMarketReplayService(self.signal_service)
        self.replay_gate_service = replay_gate_service or HistoricalReplayGateService()

    @staticmethod
    def _normalize_chat_id(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _utc(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @staticmethod
    def canonical_order_key(message: Any) -> tuple[int, datetime, int, int]:
        """Return deterministic source ordering for receipts and manifest records."""
        source_chat_id = HistoricalForwardingService._normalize_chat_id(
            message.get("source_chat_id") if isinstance(message, Mapping) else getattr(message, "source_chat_id", None)
        )
        source_timestamp = (
            message.get("source_message_timestamp")
            if isinstance(message, Mapping)
            else getattr(message, "source_message_timestamp", None)
        )
        source_message_id = HistoricalForwardingService._normalize_chat_id(
            message.get("source_message_id") if isinstance(message, Mapping) else getattr(message, "source_message_id", None)
        )
        revision = (
            message.get("source_message_revision", 0)
            if isinstance(message, Mapping)
            else getattr(message, "source_message_revision", 0)
        )
        if source_timestamp is None and isinstance(message, Mapping):
            source_timestamp = message.get("message_timestamp")
        if source_timestamp is None:
            source_timestamp = datetime.min.replace(tzinfo=timezone.utc)
        elif source_timestamp.tzinfo is None:
            source_timestamp = source_timestamp.replace(tzinfo=timezone.utc)
        else:
            source_timestamp = source_timestamp.astimezone(timezone.utc)
        try:
            revision_value = max(0, int(revision or 0))
        except (TypeError, ValueError):
            revision_value = 0
        return (
            source_chat_id if source_chat_id is not None else -(2**63),
            source_timestamp,
            source_message_id if source_message_id is not None else -1,
            revision_value,
        )

    @classmethod
    def ordered_receipts(cls, receipts: Iterable[HistoricalForwardReceipt]) -> list[HistoricalForwardReceipt]:
        """Order receipts by source facts, never by receiver arrival order."""
        return sorted(list(receipts), key=cls.canonical_order_key)

    @classmethod
    def _timeline_annotations(cls, receipts: Iterable[HistoricalForwardReceipt]) -> dict[int, dict[str, Any]]:
        """Annotate reply relationships without guessing unrelated messages together."""
        ordered = cls.ordered_receipts(receipts)
        source_ids = {
            receipt.source_message_id
            for receipt in ordered
            if receipt.source_message_id is not None
        }
        annotations: dict[int, dict[str, Any]] = {}
        for receipt in ordered:
            parent_id = receipt.source_reply_to_message_id
            if parent_id is not None and parent_id in source_ids:
                annotations[receipt.id] = {
                    "timeline_role": "CHILD_UPDATE",
                    "timeline_parent_message_id": parent_id,
                    "timeline_link_status": "EXPLICIT_REPLY",
                }
            elif parent_id is not None:
                annotations[receipt.id] = {
                    "timeline_role": "UNRESOLVED_CHILD",
                    "timeline_parent_message_id": parent_id,
                    "timeline_link_status": "PENDING_REVIEW",
                }
            else:
                annotations[receipt.id] = {
                    "timeline_role": "ROOT_CANDIDATE",
                    "timeline_parent_message_id": None,
                    "timeline_link_status": "UNLINKED",
                }
        return annotations

    @staticmethod
    def _source_content_hash(raw_text: str | None, metadata: dict[str, Any]) -> str:
        """Hash the raw semantic input, including media identity when present."""
        import hashlib
        import json

        media = metadata.get("media") or {}
        payload = {
            "raw_text": raw_text or "",
            "media": {
                "file_id": media.get("file_id"),
                "media_unique_id": media.get("media_unique_id"),
                "media_type": media.get("media_type"),
            },
        }
        normalized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @staticmethod
    def _duplicate_resolution(
        session: Session,
        *,
        source_chat_id: int,
        source_message_id: int,
        requesting_user_id: int | None = None,
        content_hash: str | None = None,
        fresh_reading: dict | None = None,
    ) -> dict[str, Any] | None:
        """Resolve duplicate identity by Telegram source chat + message ID.

        Identity is the (chat, message id) pair only: a new Telegram message with identical text is a new historical
        observation, and content similarity never makes two messages one. The ONE use of content is edit detection:
        when `content_hash` is given and no stored revision of this message carries it, the post was edited after it was
        registered, so this text is a new observation (None is returned), never a duplicate that would show the old
        reading as current. `requesting_user_id` only limits the stored-reading fallback to that user's own earlier receipt; it never
        changes identity.
        """
        canonical = session.execute(
            select(HistoricalCanonicalMessage).where(
                HistoricalCanonicalMessage.source_kind == "TELEGRAM",
                HistoricalCanonicalMessage.source_chat_id == source_chat_id,
                HistoricalCanonicalMessage.external_message_id == source_message_id,
            )
        ).scalar_one_or_none()
        if canonical is None:
            return None
        if content_hash is not None and session.execute(
            select(HistoricalMessageRevision.id).where(
                HistoricalMessageRevision.message_id == canonical.id,
                HistoricalMessageRevision.content_hash == content_hash,
            ).limit(1)
        ).first() is None:
            # The post was EDITED after it was registered: this text is a revision no earlier receipt carried, so it is
            # a new observation read from its own text, never a duplicate that would show the old reading as current.
            return None

        replay = session.execute(
            select(HistoricalReplayRun)
            .join(
                HistoricalSignalMaterialization,
                HistoricalReplayRun.materialization_id == HistoricalSignalMaterialization.id,
            )
            .join(
                HistoricalMessageRevision,
                HistoricalSignalMaterialization.revision_id == HistoricalMessageRevision.id,
            )
            .where(
                HistoricalMessageRevision.message_id == canonical.id,
                HistoricalSignalMaterialization.materialization_kind != "USER_CORRECTED_RECOMMENDATION",
            )
            .order_by(HistoricalReplayRun.id.desc())  # newest run; completed_at is NULL on FAILED runs and sorts first in Postgres DESC
        ).scalars().first()

        previous_receipt = session.execute(
            select(HistoricalForwardReceipt)
            .join(
                HistoricalMessageRevision,
                HistoricalMessageRevision.receipt_id == HistoricalForwardReceipt.id,
            )
            .where(HistoricalMessageRevision.message_id == canonical.id)
            .order_by(HistoricalForwardReceipt.id.desc())
        ).scalars().first()

        registered = session.execute(
            select(HistoricalMessageRevision.id)
            .where(HistoricalMessageRevision.message_id == canonical.id, HistoricalMessageRevision.evidence_id.is_not(None))
            .limit(1)
        ).first()
        if registered is None and replay is None:
            # The earlier observation never became evidence (no signal, no replay): there is nothing registered to
            # reuse, so this forward is a new observation of the message and is processed from its own full reading.
            return None

        replay_payload = None
        canonical_signal_payload = None
        signal = None
        if replay is not None:
            result = dict(replay.result_json or {})
            replay_payload = {
                "replay_status": str(replay.status),
                "event_count": result.get("event_count", len(result.get("events") or [])),
                "last_event": (result.get("events") or [{}])[-1].get("type") if result.get("events") else None,
                "lifecycle_status": result.get("lifecycle_status"),
                "resolution_quality": result.get("resolution_quality"),
                "termination_reason": result.get("termination_reason"),
                "exit_timestamp": result.get("exit_timestamp"),
                "coverage_status": replay.coverage_status,
                "coverage_ratio": float(replay.coverage_ratio) if replay.coverage_ratio is not None else None,
                "failure_reason": replay.failure_reason,
                "run_id": replay.id,
                "run_ref": replay.run_ref,
            }

        run_reading: dict[str, Any] = {}
        run_receipt_user = None
        effective_receipt_id = None
        if replay is not None:
            materialization = session.get(HistoricalSignalMaterialization, replay.materialization_id)
            signal = getattr(materialization, "signal", None) if materialization is not None else None
            if materialization is not None:
                # Evidence tied to this run itself: the receipt whose reading
                # the materialization was actually built from, recorded as
                # effective_receipt_id in its provenance. The shared revision
                # may still point at an earlier receipt of the same canonical
                # message (fresh re-forward, ENA 691); returning that stale
                # reading would re-attribute this run's result. Older
                # materializations without the recorded identity fall back
                # to the revision's own receipt. A later edited version's
                # reading must never re-attribute this run's result.
                revision = session.get(HistoricalMessageRevision, materialization.revision_id)
                _recorded = (getattr(materialization, "provenance_json", None) or {}).get("effective_receipt_id")
                if isinstance(_recorded, int) and _recorded > 0:
                    effective_receipt_id = _recorded
                elif revision is not None and revision.receipt_id:
                    effective_receipt_id = revision.receipt_id
                run_receipt = (session.get(HistoricalForwardReceipt, effective_receipt_id)
                               if effective_receipt_id else None)
                if run_receipt is not None:
                    run_receipt_user = run_receipt.forwarding_user_id
                    run_reading = dict(((run_receipt.metadata_json or {}).get("semantic_projection") or {}).get("canonical") or {})
                    if not run_reading:
                        # The effective receipt's own stored AI reading is the
                        # run's reading even when no semantic projection was
                        # persisted on it.
                        from capitalguard.application.services.historical_single_truth import (
                            projection_from_record as _proj_from_record,
                            single_truth_record as _st_record)
                        _record = _st_record(session, run_receipt.id, HistoricalForwardReceipt)
                        if _record is not None:
                            run_reading = dict(_proj_from_record(_record, {}, None).get("canonical") or {})
            if signal is not None:
                canonical_signal_payload = {
                    "asset": signal.asset,
                    "side": signal.side,
                    "entry": str(signal.entry) if signal.entry is not None else None,
                    "stop_loss": str(signal.stop_loss) if signal.stop_loss is not None else None,
                    "targets": signal.targets or [],
                    "market": signal.market,
                    "public_ref": signal.public_ref,
                }

        # The stored reading is a fallback for a first card that never became a signal, and only the same user's own
        # earlier receipt is used (its market assumption and policy fields belong to that user's request).
        own_receipt = None
        own_receipt_for_range = None
        if requesting_user_id is not None:
            own_receipt_for_range = session.execute(
                select(HistoricalForwardReceipt)
                .join(HistoricalMessageRevision, HistoricalMessageRevision.receipt_id == HistoricalForwardReceipt.id)
                .where(HistoricalMessageRevision.message_id == canonical.id, HistoricalForwardReceipt.forwarding_user_id == requesting_user_id)
                .order_by(HistoricalForwardReceipt.id.desc())
            ).scalars().first()

        if canonical_signal_payload is None:
            own_receipt = own_receipt_for_range
        elif run_reading and requesting_user_id is not None and run_receipt_user == requesting_user_id:
            # Display only: the signal stores the first entry price; the second price of a stated range and the
            # stop's close nature live in the reading this run was built from, when it is the same user's own.
            # Added only when that reading's entry and stop are the signal's own.
            first = run_reading
            high = first.get("entry_high")
            try:
                if (Decimal(str(first.get("entry"))) == Decimal(str(canonical_signal_payload.get("entry")))
                        and Decimal(str(first.get("stop_loss"))) == Decimal(str(canonical_signal_payload.get("stop_loss")))):
                    if high not in (None, ""):
                        canonical_signal_payload["entry_high"] = str(high)
                    # The signal row stores the stop price only; its close nature
                    # (e.g. daily close) lives in the same user's first reading.
                    if first.get("stop_close"):
                        canonical_signal_payload["stop_close"] = str(first["stop_close"])
            except (InvalidOperation, ValueError, TypeError):
                logging.getLogger(__name__).warning("duplicate entry range skipped: stored prices not numeric")
        if canonical_signal_payload is not None:
            # CG-A13: the materialization provenance is the proven record of the plan as written
            # (zone bound + stop nature); it fills the card when the reading is unavailable.
            _prov = getattr(locals().get("materialization"), "provenance_json", None) or {}
            if _prov.get("entry_high") not in (None, "") and not canonical_signal_payload.get("entry_high"):
                canonical_signal_payload["entry_high"] = str(_prov["entry_high"])
            if _prov.get("stop_close") and not canonical_signal_payload.get("stop_close"):
                canonical_signal_payload["stop_close"] = str(_prov["stop_close"])
        if replay_payload is not None and signal is not None:
            # The duplicate card shows the prior record's result complete: the
            # market the simulation ran on and its measured numbers. Neither is
            # persisted on the run (assumed_market was transient in replay_g6,
            # measurement is computed from events), so rebuild both from the
            # stored events exactly as the fresh path does; no re-simulation.
            result = dict(replay.result_json or {})
            assumed = result.get("assumed_market")
            if not assumed and not signal.market:
                # Older runs did not persist the series. The only admissible
                # evidence is the market resolved in the reading this run was
                # built from; today's policy, direction, or a later edited
                # version must never re-attribute an old result. No evidence
                # tied to the run means the market stays unspecified.
                assumed = run_reading.get("market") or None
            replay_payload["assumed_market"] = assumed
            replay_payload["effective_receipt_id"] = effective_receipt_id
            replay_payload["market_fallback"] = bool(result.get("market_fallback"))
            _dup_market_source = ((getattr(materialization, "provenance_json", None) or {})
                                  .get("market_source"))
            measured: dict[str, Any] = ({"market_source": _dup_market_source}
                                        if _dup_market_source else {})
            if _dup_market_source:
                replay_payload["market_source"] = _dup_market_source
            _plan = duplicate_reprocess_plan(signal.targets, fresh_reading)
            _signal_for_measure = signal
            if _plan is not None:
                # Reprocess from the fresh reading's shares; original signal
                # row untouched, duplicate remains outside the denominator.
                from types import SimpleNamespace as _NS
                _signal_for_measure = _NS(entry=signal.entry, stop_loss=signal.stop_loss,
                                          side=signal.side, targets=_plan["targets"],
                                          market=signal.market,
                                          decision_timestamp=signal.decision_timestamp)
                canonical_signal_payload["targets"] = _plan["targets"]
                if _plan.get("entry_levels"):
                    canonical_signal_payload["entry_levels"] = _plan["entry_levels"]
                    canonical_signal_payload.pop("entry_high", None)
                replay_payload["reprocess_lineage"] = _plan["lineage"]
            HistoricalForwardingService._attach_measurement(
                measured, _signal_for_measure, result.get("events") or [],
                {"run": replay, "assumed_market": assumed, "market_fallback": replay_payload["market_fallback"]},
                str(replay.status), HistoricalForwardingService._utc(signal.decision_timestamp),
            )
            if measured.get("measurement"):
                replay_payload["measurement"] = measured["measurement"]
        if canonical_signal_payload is not None:
            for key in ("entry", "stop_loss"):
                canonical_signal_payload[key] = _plain_number(canonical_signal_payload.get(key))
        return {
            "canonical_message_id": canonical.id,
            "effective_receipt_id": effective_receipt_id,
            "previous_receipt_id": previous_receipt.id if previous_receipt else None,
            "previous_revision_id": None,
            "replay": replay_payload,
            "canonical_signal": canonical_signal_payload,
            # When the first extraction needed completion or had conflicting values, no signal exists yet:
            # the stored reading from the first receipt is the only record of the values, so the duplicate card shows it.
            "previous_semantic_projection": dict((own_receipt.metadata_json or {}).get("semantic_projection") or {}) if own_receipt is not None else {},
            "previous_decision_reading": dict((own_receipt.metadata_json or {}).get("decision_reading") or {}) if own_receipt is not None else {},
            "status": "ALREADY_REGISTERED",
            "reprocess_lineage": (replay_payload or {}).get("reprocess_lineage"),
        }

    @staticmethod
    def _validate_positive(value: int, field: str) -> None:
        if not isinstance(value, int) or value <= 0:
            raise HistoricalSignalValidationError(f"{field} must be a positive integer")

    def start_batch(
        self,
        session: Session,
        *,
        channel_catalog_id: int,
        requested_by_user_id: int,
        expected_source_chat_id: int,
        mode: str = "BATCH",
        max_records: int = 500,
    ) -> HistoricalImportBatch:
        self._validate_positive(channel_catalog_id, "channel_catalog_id")
        self._validate_positive(requested_by_user_id, "requested_by_user_id")
        expected_source_chat_id = self._normalize_chat_id(expected_source_chat_id)
        if expected_source_chat_id in (None, 0):
            raise HistoricalSignalValidationError("expected_source_chat_id must be a non-zero integer")
        if mode not in {"SINGLE", "BATCH"}:
            raise HistoricalSignalValidationError("Unsupported forwarding mode")
        if not 1 <= max_records <= 5000:
            raise HistoricalSignalValidationError("max_records must be between 1 and 5000")
        batch = self.signal_service.create_import_batch(
            session,
            source_kind=self.SOURCE_KIND,
            manifest=[],
            channel_catalog_id=channel_catalog_id,
            requested_by_user_id=requested_by_user_id,
            metadata={
                "mode": mode,
                "expected_source_chat_id": expected_source_chat_id,
                "max_records": max_records,
                "intake_status": "STAGING",
            },
        )
        batch.status = "STAGING"
        session.flush()
        return batch

    def _shadow_plan_cap(self, session: Session, receipt: HistoricalForwardReceipt):
        """Plans and caps PR 2/3: decide the daily forward cap for a STAGED receipt. With PLAN_LIMITS_ENFORCED false
        (default) this only logs what it WOULD do. It never raises and fails OPEN: a failure returns None and must
        not touch staging. The caller refuses only when the flag is on and the decision is not allowed."""
        try:
            from capitalguard.application.services.entitlement_service import EntitlementService

            is_admin = EntitlementService.is_plan_admin(session, receipt.forwarding_user_id)
            EntitlementService.lock_user_meters(session, receipt.forwarding_user_id)
            with session.begin_nested():
                decision = EntitlementService().historical_forward_decision(
                    session, receipt.forwarding_user_id, is_admin=is_admin)
            if not decision.allowed:
                logger.warning(
                    "plan cap SHADOW would refuse: user_id=%s used=%s limit=%s resets_at=%s receipt_id=%s",
                    receipt.forwarding_user_id, decision.used, decision.limit, decision.resets_at.isoformat(), receipt.id)
            return decision
        except Exception as exc:
            logger.warning("plan cap shadow check skipped: error_type=%s", type(exc).__name__)
            return None

    def is_finished_single_redelivery(self, session, message: ForwardedMessageInput) -> bool:
        """Recognize an already handled private receiver message, not a source re-forward."""
        if not message.forwarding_user_id:
            return False
        batch = session.execute(select(HistoricalImportBatch).join(
            HistoricalForwardReceipt, HistoricalForwardReceipt.batch_id == HistoricalImportBatch.id,
        ).where(
            HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
            HistoricalImportBatch.source_kind == self.SOURCE_KIND,
            HistoricalForwardReceipt.forwarding_user_id == message.forwarding_user_id,
            HistoricalForwardReceipt.receiver_chat_id == message.receiver_chat_id,
            HistoricalForwardReceipt.receiver_message_id == message.receiver_message_id,
        )).scalar_one_or_none()
        if batch is None or (batch.metadata_json or {}).get("mode") != "SINGLE" or batch.status == "STAGING":
            return False
        return self._existing_stage_receipt(
            session, batch=batch, message=message, source_chat_id=self._normalize_chat_id(message.source_chat_id),
            revision=max(0, int(message.source_message_revision or 0)),
            content_hash=self._source_content_hash(message.raw_text, dict(message.metadata or {})),
            origin_type=str(message.source_origin_type or "UNKNOWN").upper(),
        ) is not None

    def _existing_stage_receipt(self, session, *, batch, message, source_chat_id, revision, content_hash, origin_type):
        """Read only this actor's candidates; an opaque collision never returns another receipt."""
        owner = HistoricalForwardReceipt.forwarding_user_id == message.forwarding_user_id
        receiver = session.execute(select(HistoricalForwardReceipt).where(
            owner,
            HistoricalForwardReceipt.receiver_chat_id == message.receiver_chat_id,
            HistoricalForwardReceipt.receiver_message_id == message.receiver_message_id,
        )).scalar_one_or_none()
        if receiver is not None:
            if (receiver.batch_id != batch.id or receiver.content_hash != content_hash
                    or receiver.source_chat_id != source_chat_id
                    or receiver.source_message_id != message.source_message_id
                    or receiver.source_message_revision != revision
                    or receiver.source_origin_type != origin_type
                    or receiver.source_reply_to_message_id != message.source_reply_to_message_id
                    or self._utc(receiver.source_message_timestamp) != self._utc(message.source_message_timestamp)
                    or self._utc(receiver.source_edit_date) != self._utc(message.source_edit_date)):
                raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified")
            return receiver
        if source_chat_id is None or message.source_message_id is None:
            return None
        # Receiver identity has precedence over source deduplication. Check only
        # index occupancy, never select another actor's row or owner. If occupied,
        # the named constraint path is the same fixed failure as an opaque race.
        slot = aliased(HistoricalForwardReceipt)
        receiver_occupied = select(slot.id).where(
            slot.receiver_chat_id == message.receiver_chat_id,
            slot.receiver_message_id == message.receiver_message_id,
        ).exists()
        source = session.execute(select(HistoricalForwardReceipt).where(
            ~receiver_occupied, owner, HistoricalForwardReceipt.batch_id == batch.id,
            HistoricalForwardReceipt.source_chat_id == source_chat_id,
            HistoricalForwardReceipt.source_message_id == message.source_message_id,
            HistoricalForwardReceipt.source_message_revision == revision,
        )).scalar_one_or_none()
        if source is not None and (source.content_hash != content_hash or source.source_origin_type != origin_type
                                   or source.source_reply_to_message_id != message.source_reply_to_message_id
                                   or self._utc(source.source_message_timestamp) != self._utc(message.source_message_timestamp)
                                   or self._utc(source.source_edit_date) != self._utc(message.source_edit_date)):
            raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified")
        return source

    def stage_clean_analysis(
        self,
        session: Session,
        *,
        batch_id: int,
        message: ForwardedMessageInput,
    ) -> HistoricalForwardReceipt | None:
        """Store only confirmed numeric-free text analysis in an existing owned study.

        Call only after a clean non-signal routing decision. The original remains
        transient; no source discovery, parsing artifact, signal or replay is created.
        """
        if classify_message(message.raw_text, has_media=bool((message.metadata or {}).get("media")))["kind"] != ANALYSIS_WITHOUT_NUMBERS:
            return None
        batch = session.execute(select(HistoricalImportBatch).where(
            HistoricalImportBatch.id == batch_id,
            HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
            HistoricalImportBatch.source_kind == self.SOURCE_KIND,
            HistoricalImportBatch.status == "STAGING",
        )).scalar_one_or_none() if message.forwarding_user_id else None
        if batch is None:
            return None
        stored = batch.metadata_json or {}
        expected_channel = self._normalize_chat_id(stored.get("expected_source_chat_id"))
        channel = self._normalize_chat_id(message.source_chat_id)
        source_time = self._utc(message.source_message_timestamp)
        if (not expected_channel or channel != expected_channel or message.source_origin_type != "CHANNEL"
                or not isinstance(message.source_message_id, int) or isinstance(message.source_message_id, bool)
                or message.source_message_id <= 0 or source_time is None or source_time > datetime.now(timezone.utc)):
            return None
        # Only existing necessary identity fields and enum. The hash is the empty
        # input's structural sentinel required by the existing receipt schema.
        sanitized = replace(message, raw_text=None, metadata=None, source_reply_to_message_id=None)
        return self.stage_message(session, batch_id=batch.id, message=sanitized, _clean_analysis=True)

    def stage_message(
        self,
        session: Session,
        *,
        batch_id: int,
        message: ForwardedMessageInput,
        _clean_analysis: bool = False,
    ) -> HistoricalForwardReceipt:
        batch = session.execute(select(HistoricalImportBatch).where(
            HistoricalImportBatch.id == batch_id,
            HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
        )).scalar_one_or_none() if message.forwarding_user_id else None
        if batch is None:
            raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified")
        if batch.status != "STAGING":
            raise HistoricalSignalValidationError("Forwarding batch is not open for staging")
        self._validate_positive(message.receiver_chat_id, "receiver_chat_id")
        self._validate_positive(message.receiver_message_id, "receiver_message_id")
        metadata = dict(message.metadata or {})
        metadata.pop("channel_message_classification", None)  # server-derived only
        metadata.pop("target_observation_terms", None)
        metadata.pop("target_study_result", None)
        expected_source_chat_id = self._normalize_chat_id(
            (batch.metadata_json or {}).get("expected_source_chat_id")
        )
        source_chat_id = self._normalize_chat_id(message.source_chat_id)
        max_records = int((batch.metadata_json or {}).get("max_records") or 500)

        source_timestamp = self._utc(message.source_message_timestamp)
        edit_date = self._utc(message.source_edit_date)
        source_revision = max(0, int(message.source_message_revision or 0))
        content_hash = self._source_content_hash(message.raw_text, metadata)
        origin_type = str(message.source_origin_type or "UNKNOWN").upper()
        lookup = dict(batch=batch, message=message, source_chat_id=source_chat_id,
                      revision=source_revision, content_hash=content_hash, origin_type=origin_type)
        existing = self._existing_stage_receipt(session, **lookup)
        if existing is not None:
            self._log_receipt_decision(existing, item={}, decision="STAGE_IDEMPOTENT")
            return existing
        rejection_reason = None
        validation_status = "STAGED"
        if len([item for item in session.execute(
            select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
        ).scalars().all()]) >= max_records:
            raise HistoricalSignalValidationError("Forwarding batch max_records exceeded")
        if origin_type not in self.VALID_ORIGIN_TYPES or source_chat_id is None or message.source_message_id is None:
            validation_status = "REJECTED_ORIGIN"
            rejection_reason = "Missing or hidden channel origin"
        elif expected_source_chat_id is None or source_chat_id != expected_source_chat_id:
            validation_status = "REJECTED_CHANNEL"
            rejection_reason = "Forwarded source channel is not allow-listed"
        elif source_timestamp is None:
            validation_status = "REJECTED_TIMESTAMP"
            rejection_reason = "Source message timestamp is required"
        elif source_timestamp > datetime.now(timezone.utc):
            validation_status = "REJECTED_TIMESTAMP"
            rejection_reason = "Source message timestamp is in the future"

        duplicate_resolution = None
        if not _clean_analysis and validation_status == "STAGED" and source_chat_id is not None and message.source_message_id is not None:
            duplicate_resolution = self._duplicate_resolution(
                session,
                source_chat_id=source_chat_id,
                source_message_id=int(message.source_message_id),
                requesting_user_id=message.forwarding_user_id,
                content_hash=content_hash,
            )
            if duplicate_resolution is not None:
                validation_status = "DUPLICATE"
                rejection_reason = "SOURCE_MESSAGE_ALREADY_REGISTERED"
                metadata["duplicate_resolution"] = duplicate_resolution

        if _clean_analysis:
            if message.raw_text is not None or message.metadata is not None or message.source_reply_to_message_id is not None:
                raise HistoricalSignalValidationError("Classification-only receipt must omit source content")
            if validation_status != "STAGED":
                raise HistoricalSignalValidationError("Classification receipt identity could not be verified")
            validation_status = CLASSIFIED_ONLY
            metadata = {"channel_message_classification": {"kind": ANALYSIS_WITHOUT_NUMBERS}}

        receipt = HistoricalForwardReceipt(
            batch_id=batch_id,
            forwarding_user_id=message.forwarding_user_id,
            receiver_chat_id=message.receiver_chat_id,
            receiver_message_id=message.receiver_message_id,
            source_chat_id=source_chat_id,
            source_message_id=message.source_message_id,
            source_message_revision=source_revision,
            source_origin_type=origin_type,
            source_message_timestamp=source_timestamp,
            source_edit_date=edit_date,
            source_reply_to_message_id=message.source_reply_to_message_id,
            raw_text=message.raw_text,
            content_hash=content_hash,
            validation_status=validation_status,
            rejection_reason=rejection_reason,
            metadata_json=metadata,
        )
        try:
            with session.begin_nested():
                session.add(receipt)
                session.flush()
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if constraint not in {"uq_hist_forward_receiver_message", "uq_hist_forward_source_revision"}:
                raise
            recovered = self._existing_stage_receipt(session, **lookup)
            if recovered is None:
                raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified") from None
            self._log_receipt_decision(recovered, item={}, decision="STAGE_IDEMPOTENT")
            return recovered
        if receipt.validation_status == "STAGED":
            cap = self._shadow_plan_cap(session, receipt)
            from capitalguard.config import settings as _flag_settings
            if cap is not None and not cap.allowed and bool(getattr(_flag_settings, "PLAN_LIMITS_ENFORCED", False)):
                # Enforcement (flag on): the receipt stops being STAGED, so the meter (STAGED receipts) never counts it.
                receipt.validation_status = "REJECTED_PLAN_LIMIT"
                receipt.rejection_reason = f"DAILY_FORWARD_LIMIT used={cap.used} limit={cap.limit}"
                receipt.metadata_json = {**(receipt.metadata_json or {}), "plan_limit": {
                    "used": cap.used, "limit": cap.limit, "resets_at": cap.resets_at.isoformat()}}
                session.flush()
            else:
                self.message_foundation_service.record_receipt(session, receipt=receipt)
        decision = (
            "DUPLICATE"
            if receipt.validation_status == "DUPLICATE"
            else "NEW"
            if receipt.validation_status == "STAGED"
            else "CLASSIFIED_ONLY"
            if receipt.validation_status == CLASSIFIED_ONLY
            else "BLOCKED"
        )
        self._log_receipt_decision(receipt, item={}, decision=decision)
        return receipt

    def preview_batch(self, session: Session, *, batch_id: int) -> ForwardingPreview:
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None:
            raise HistoricalSignalValidationError("Forwarding batch does not exist")
        if batch.status not in {"STAGING", "DRY_RUN"}:
            raise HistoricalSignalValidationError("Only a staged batch can be previewed")
        receipts = list(session.execute(
            select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
        ).scalars().all())
        accepted = [receipt for receipt in receipts if receipt.validation_status == "STAGED"]
        rejected = [receipt for receipt in receipts if receipt.validation_status.startswith("REJECTED")]
        hidden = [receipt for receipt in receipts if receipt.validation_status == "REJECTED_ORIGIN"]
        duplicates = [receipt for receipt in receipts if receipt.validation_status == "DUPLICATE"]
        manifest_receipts = self.ordered_receipts([*accepted, *duplicates])
        timeline_annotations = self._timeline_annotations(manifest_receipts)
        manifest = {
            "source_kind": self.SOURCE_KIND,
            "ordering": "source_chat_id,source_message_timestamp,source_message_id,source_message_revision",
            "records": [
                {
                    "telegram_channel_id": receipt.source_chat_id,
                    "telegram_message_id": receipt.source_message_id,
                    "message_revision": receipt.source_message_revision,
                    "message_timestamp": receipt.source_message_timestamp.isoformat() if receipt.source_message_timestamp else None,
                    "raw_text": receipt.raw_text,
                    "source_uri": f"telegram-forward://{receipt.receiver_chat_id}/{receipt.receiver_message_id}",
                    "metadata": {
                        **(receipt.metadata_json or {}),
                        "receiver_chat_id": receipt.receiver_chat_id,
                        "receiver_message_id": receipt.receiver_message_id,
                        "source_origin_type": receipt.source_origin_type,
                        "source_edit_date": receipt.source_edit_date.isoformat() if receipt.source_edit_date else None,
                        "source_message_timestamp": receipt.source_message_timestamp.isoformat() if receipt.source_message_timestamp else None,
                        "source_reply_to_message_id": receipt.source_reply_to_message_id,
                        "forwarding_receipt_id": receipt.id,
                        "validation_status": receipt.validation_status,
                        "duplicate_resolution": (receipt.metadata_json or {}).get("duplicate_resolution"),
                        **timeline_annotations.get(receipt.id, {}),
                    },
                }
                for receipt in manifest_receipts
            ],
        }
        batch.total_records = len(receipts)
        batch.accepted_records = len(accepted)
        batch.rejected_records = len(rejected)
        batch.status = "DRY_RUN"
        batch.metadata_json = {**(batch.metadata_json or {}), "intake_status": "DRY_RUN"}
        session.flush()
        return ForwardingPreview(
            batch_id=batch_id,
            total_records=len(receipts),
            accepted_records=len(accepted),
            rejected_records=len(rejected),
            duplicate_records=len(duplicates),
            hidden_origin_records=len(hidden),
            manifest=manifest,
            trace_ref=batch.batch_ref,
            channel_message_cohort=summarize_observed_receipts(
                receipts, source_chat_id=self._normalize_chat_id((batch.metadata_json or {}).get("expected_source_chat_id")),
                owner_id=batch.requested_by_user_id,
            ) if batch.source_kind == self.SOURCE_KIND else None,
        )

    def apply_preview_decision(
        self,
        session: Session,
        *,
        batch_id: int,
        requested_by_user_id: int,
        action: str,
    ) -> HistoricalImportBatch:
        """Apply a human decision to a dry-run historical batch without creating live entities."""
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None:
            raise HistoricalSignalValidationError("Forwarding batch does not exist")
        if batch.status != "DRY_RUN":
            raise HistoricalSignalValidationError("Historical preview is no longer awaiting a decision")
        if not requested_by_user_id or batch.requested_by_user_id != requested_by_user_id:
            raise HistoricalSignalValidationError("Only the batch requester can choose a historical preview action")

        normalized = action.strip().upper()
        metadata = dict(batch.metadata_json or {})
        review_modes = ((metadata.get("parser_preview") or {}).get("review_actions_by_mode") or {}).values()
        allowed_sets = [set(str(item).upper() for item in actions) for actions in review_modes]
        allowed_actions = set.intersection(*allowed_sets) if allowed_sets else {"DISMISS"}
        if normalized not in allowed_actions:
            raise HistoricalSignalValidationError("Historical preview action is not allowed for this batch")

        now = datetime.now(timezone.utc).isoformat()
        metadata["preview_decision"] = {
            "action": normalized,
            "requested_by_user_id": requested_by_user_id,
            "decided_at": now,
        }
        if normalized == "IMPORT_HISTORICAL":
            if batch.accepted_records <= 0:
                raise HistoricalSignalValidationError("Cannot request historical review without accepted records")
            batch.status = "REVIEW_REQUIRED"
            metadata["intake_status"] = "REVIEW_REQUIRED"
        elif normalized == "TRACK_ONLY":
            batch.status = "TRACK_ONLY"
            metadata["intake_status"] = "TRACK_ONLY"
        elif normalized == "DISMISS":
            batch.status = "DISMISSED"
            metadata["intake_status"] = "DISMISSED"
        else:
            raise HistoricalSignalValidationError("Unsupported historical preview action")
        batch.metadata_json = metadata
        session.flush()
        return batch

    @staticmethod
    def _interval_seconds(interval: str) -> int:
        units = {"m": 60, "h": 3600, "d": 86400}
        try:
            return int(interval[:-1]) * units[interval[-1]]
        except (KeyError, TypeError, ValueError):
            raise HistoricalSignalValidationError("Unsupported replay interval")

    @staticmethod
    def _persistable_items(items: list) -> list:
        """The stored batch summary is reused as final once its receipts are ingested. A transient zones state (no
        completed candle yet, data unavailable, budget spent) must not become that final record: it is shown on the
        card of this pass but not stored, so a stored record never claims a verdict the data did not support."""
        out = []
        for it in items:
            z = it.get("zones") if isinstance(it, dict) else None
            if isinstance(z, dict) and z.get("status") in ("UNAVAILABLE", "NO_DATA"):
                it = {k: v for k, v in it.items() if k != "zones"}
            if it.get("status") != TARGET_STUDY:
                out.append({k: v for k, v in it.items() if k not in ("channel_message_classification", "claim_comparison")})
        return out

    ZONES_FETCH_BUDGET = 3  # provider fetches for the zone overlay per auto-progress batch

    def _attach_zones(self, item: dict, receipt, signal, replay, provider, end, budget: int, *, stop_close=None) -> int:
        """Zone-as-one-order overlay for a ranged post (owner 62228736, register D27: one order at the first touched
        edge, result from the edge price only; display + measurement overlay; the simulator is unchanged).
        Reads only the receipt's own reading for the range. Reuses the replay's own candles when it kept them, else one
        bounded fetch (budgeted per batch). Never raises. Returns the remaining fetch budget."""
        try:
            from .entry_zone_overlay import compare_entry_scenarios, compute_overlay, entry_high_from_metadata
            high = entry_high_from_metadata(getattr(receipt, "metadata_json", None), signal.entry, signal.stop_loss)
            if high is None:
                return budget
            # Weighted Entry 1 / Entry 2 legs in the source are a ladder, not
            # a zone, even when the reading carried them as entry+entry_high:
            # the zone overlay must not replace the weighted plan (defect ب).
            # Local evidence only blocks the overlay; it supplies no value.
            from .historical_structured_review import _entry_leg_evidence
            _legs = _entry_leg_evidence(getattr(receipt, "raw_text", "") or "")
            if len(_legs) >= 2 and all(leg.get("weight_pct") for leg in _legs):
                return budget
            run = replay.get("run") if isinstance(replay, dict) else None
            kept = replay.get("measurement_candles") if isinstance(replay, dict) else None
            prov = provider
            # Series: the signal's own market is never switched (inferred-from-leverage FUTURES included). Only when the
            # signal has none, take the series the replay itself actually used (it redoes a run on SPOT when FUTURES
            # cannot serve the symbol, e.g. PEPE trades as 1000PEPEUSDT there), so zones and replay share one series.
            used_series = None
            if not getattr(signal, "market", None) and isinstance(replay, dict):
                used_series = str(replay.get("assumed_market") or "").upper() or None
            window_end = getattr(run, "exit_timestamp", None) or end
            kw = dict(asset=self.replay_service._provider_symbol(signal), market=self.replay_service._fetch_market(signal),
                      side=str(signal.side or ""), entry=signal.entry, entry_high=high, stop_loss=signal.stop_loss,
                      targets=[t for t in (signal.targets or []) if isinstance(t, dict)],
                      decision_time=self._utc(signal.decision_timestamp), end_time=self._utc(window_end))
            if used_series in ("FUTURES", "SPOT"):
                kw["market"] = used_series
            z = compute_overlay(prov, candles=kept, model="EDGE_ORDER", stop_close=stop_close, **kw) if kept else {"status": "NEEDS_FETCH"}
            if isinstance(z, dict) and z.get("status") == "NEEDS_FETCH":
                if budget <= 0:
                    item["zones"] = {"status": "UNAVAILABLE", "reason": "BUDGET"}
                    return budget
                budget -= 1
                if prov is None:
                    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
                    from .entry_zone_overlay import MAX_PAGES
                    prov = BinanceHistoricalOhlcvProvider(max_pages=MAX_PAGES)
                z = compute_overlay(prov, model="EDGE_ORDER", stop_close=stop_close, **kw)
            if z:
                item["zones"] = z
                if isinstance(z, dict) and z.get("status") == "OK":
                    z["market_used"] = kw.get("market")
                    if run is not None and item.get("coverage_status"):
                        z["scenario_comparison"] = compare_entry_scenarios(
                            side=kw["side"], entry=kw["entry"], entry_high=kw["entry_high"], stop_loss=kw["stop_loss"],
                            targets=kw["targets"], candles=kept or [], decision_time=kw["decision_time"],
                            evidence_end=min(self._utc(end), datetime.now(timezone.utc)),
                            interval=getattr(run, "interval", None) or item.get("interval") or "",
                            market=kw.get("market"), asset=kw["asset"], coverage=item["coverage_status"],
                            stop_close=bool(stop_close),
                        )
        except Exception as exc:  # noqa: BLE001 - never breaks the replay item; only the type is logged
            logging.getLogger(__name__).warning("entry zones skipped: error_type=%s", type(exc).__name__)
        return budget

    @staticmethod
    def _reprocess_plan_matches(signal, materialization, fresh_reading) -> bool:
        """True only when the fresh reading's simulation plan is the plan the
        pre-existing materialization was simulated on: same side, entry, stop,
        weighted entry levels and stop-close condition. Anything unprovable
        is a mismatch, so old events are never inherited by a different plan."""
        if not isinstance(fresh_reading, dict):
            return False
        def _dec(value):
            try:
                return Decimal(str(value).replace(",", ""))
            except Exception:
                return None
        if str(fresh_reading.get("side") or "").upper() != str(getattr(signal, "side", "") or "").upper():
            return False
        if _dec(fresh_reading.get("entry")) is None or _dec(fresh_reading.get("entry")) != _dec(signal.entry):
            return False
        if _dec(fresh_reading.get("stop_loss")) is None or _dec(fresh_reading.get("stop_loss")) != _dec(signal.stop_loss):
            return False
        provenance = getattr(materialization, "provenance_json", None) or {}
        def _levels(rows):
            out = []
            for row in rows or []:
                if not isinstance(row, dict):
                    return None
                price, weight = _dec(row.get("price")), _dec(row.get("weight_pct"))
                if price is None or weight is None:
                    return None
                out.append((price, weight))
            return out
        fresh_levels = _levels(fresh_reading.get("entry_levels"))
        stored_levels = _levels(provenance.get("entry_levels"))
        if fresh_levels is None or stored_levels is None or fresh_levels != stored_levels:
            return False
        fresh_close = str(fresh_reading.get("stop_close") or "").strip().lower() or None
        stored_close = str(provenance.get("stop_close") or "").strip().lower() or None
        return fresh_close == stored_close

    @staticmethod
    def _attach_measurement(item: dict, signal, events, replay: dict, status: str, start) -> None:
        """Engine-computed measurement for the card; or a static reason code when there is nothing to measure."""
        from decimal import Decimal
        from .replay_measurement import Levels, measure

        rj = getattr(replay.get("run"), "result_json", None)
        rj = rj if isinstance(rj, dict) else {}
        for flag in ("activation_risk", "entry_ambiguity"):   # old-card warnings, carried so the measurement card still shows them
            if rj.get(flag) or replay.get(flag):
                item[flag] = True
        if replay.get("termination_reason") and not item.get("termination_reason"):
            item["termination_reason"] = replay.get("termination_reason")
        try:
            # Mirror the engine's own target filter exactly (skip priceless and duplicate-price targets) so TPn indexes match.
            raw_targets = [t for t in (signal.targets or []) if isinstance(t, dict)]
            targets, seen = [], set()
            for t in raw_targets:
                if t.get("price") is None or Decimal(str(t["price"])) in seen:
                    continue
                seen.add(Decimal(str(t["price"]))); targets.append(t)
            dropped = len(targets) != len(raw_targets)
            levels = [Decimal(str(t["price"])) for t in targets]
            # Invalid stated splits go to the engine as-is so they are marked SHARES_INVALID,
            # never collapsed into SHARES_UNKNOWN (reviewer hold). Only a missing split is unknown.
            # A malformed share becomes NaN (the engine refuses it as SHARES_INVALID) instead of
            # raising here and omitting the result entirely: zero, missing and malformed stay distinct.
            def _share(t: dict):
                if t.get("close_percent") is None or t.get("pct_assumed") is True:
                    return None  # unknown (or legacy assumed): never zero, never official
                if t.get("close_percent") in (0, 0.0, "0", "0.0", "0.00") and t.get("pct_observed") is not True:
                    # Legacy stored default: an unobserved zero is absence, not a
                    # stated conflicting share (phase-10: correct written shares
                    # showed "conflicting, residual 100%" from stored zeros).
                    return None
                try:
                    return Decimal(str(t.get("close_percent"))) / 100
                except Exception:  # noqa: BLE001 - malformed share -> NaN -> SHARES_INVALID downstream
                    return Decimal("NaN")
            _shares = [_share(t) for t in targets]
            pcts = _shares if targets and any(v is not None for v in _shares) else None
            shares_conflicting = any(t.get("share_source") == "CONFLICTING" for t in targets)
            if events and signal.entry is not None and signal.stop_loss is not None and signal.side and levels:
                # PR A: carry the actual source/series provenance into the contract: the signal's own
                # stated market (WRITTEN), else the series the replay actually used (ASSUMED, with a
                # fallback note when the Futures series was unavailable), else explicit missing provenance.
                _market = getattr(signal, "market", None)
                if _market:
                    _source = str(item.get("market_source") or "").upper()
                    _mb = {"USER_CONFIRMED": "USER_CONFIRMED",
                           "INFERRED_FROM_LEVERAGE": "INFERRED_FROM_LEVERAGE"}.get(_source, "WRITTEN")
                    _m = str(_market)
                elif replay.get("assumed_market"):
                    _m, _mb = str(replay["assumed_market"]), "ASSUMED"
                else:
                    _m, _mb = None, None
                item["measurement"] = measure(
                    Levels(str(signal.side), Decimal(str(signal.entry)), Decimal(str(signal.stop_loss)), tuple(levels), tuple(pcts) if pcts else None,
                           market=_m, market_basis=_mb, shares_conflicting=shares_conflicting),
                    events, replay.get("measurement_candles"), window_start=start)
                if replay.get("market_fallback") and isinstance(item["measurement"].get("result_contract"), dict):
                    item["measurement"]["result_contract"]["notes"].append("SERIES_FALLBACK_SPOT")
                if dropped:
                    item["measurement"]["targets_renumbered"] = True
                return
        except Exception as exc:  # noqa: BLE001 - a measurement problem must not break the replay item; only the type is logged
            logging.getLogger(__name__).warning("measurement failed: error_type=%s", type(exc).__name__)
        reason = str(replay.get("failure_reason") or "")
        if status == "FAILED":
            item["measurement_unavailable"] = "PROVIDER_ERROR"
        elif status == "REPLAY_PARTIAL" and "no evidence" in reason:
            item["measurement_unavailable"] = "NO_COMPLETED_CANDLE"
        elif status == "REPLAY_PARTIAL":
            item["measurement_unavailable"] = "PARTIAL_COVERAGE"

    @staticmethod
    def _auto_replay_interval(start: datetime, end: datetime) -> str:
        """P0-1 (owner directive 57282759-90): the resolution never depends on the post's age. Daily candles only find the
        days that matter; the event itself is resolved on 1-minute candles starting at the exact publication time
        (adaptive path), so an event time is the touch time (+-1 minute), not a coarse candle open."""
        return "1m"

    @staticmethod
    def _lifecycle_status(signal, events) -> str:
        event_types = [str(getattr(event, "event_type", "")) for event in events]
        if "AMBIGUOUS" in event_types:
            return "CLOSED_UNVERIFIABLE"
        if "SL" in event_types:
            return "CLOSED_STOP"
        if "CLOSE" in event_types:
            return "CLOSED_UNVERIFIABLE"
        target_count = len(signal.targets or [])
        hit_targets = {item for item in event_types if item.startswith("TP") and item[2:].isascii() and item[2:].isdigit()}
        if target_count and len(hit_targets) >= target_count:
            return "CLOSED_TARGETS"
        if "ACTIVATED" in event_types:
            return "ACTIVE_POSITION"
        return "PENDING_ORDER"

    @staticmethod
    def _item_from_db(session: Session, receipt: HistoricalForwardReceipt) -> dict[str, Any]:
        """A summary item rebuilt from stored rows: the newest replay run of the receipt's materialization, if any."""
        item: dict[str, Any] = {"receipt_id": receipt.id, "status": "REPLAY_PENDING", "recovered_from_db": True}
        revision = session.execute(
            select(HistoricalMessageRevision)
            .where(HistoricalMessageRevision.receipt_id == receipt.id)
            .order_by(HistoricalMessageRevision.revision_number.desc())
        ).scalars().first()
        materialization = None
        if revision is not None:
            materialization = session.execute(
                select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.revision_id == revision.id,
                    HistoricalSignalMaterialization.materialization_kind != "USER_CORRECTED_RECOMMENDATION")
            ).scalars().first()
        if materialization is None:
            # A fresh re-forward materialized from its own reading while the
            # shared revision still points at the earlier receipt: the run
            # belongs to this receipt by its recorded effective identity.
            materialization = session.execute(
                select(HistoricalSignalMaterialization).where(
                    HistoricalSignalMaterialization.provenance_json["effective_receipt_id"].as_integer() == receipt.id,
                    HistoricalSignalMaterialization.materialization_kind != "USER_CORRECTED_RECOMMENDATION")
            ).scalars().first()
        if materialization is None:
            # Nothing was ever materialized for this receipt. It is shown with its reason; it is not queued for review.
            item.update({"status": "NOT_MATERIALIZED", "replay_status": "NOT_MATERIALIZED",
                         "materialization_status": "NONE", "reason": "NO_MATERIALIZATION_RECORD"})
            return item
        item.update({"materialization_status": "MATERIALIZED", "signal_id": getattr(materialization, "signal_id", None),
                     "effective_receipt_id": (getattr(materialization, "provenance_json", None) or {}).get("effective_receipt_id")})
        run = session.execute(
            select(HistoricalReplayRun)
            .where(HistoricalReplayRun.materialization_id == materialization.id)
            .order_by(HistoricalReplayRun.id.desc())
        ).scalars().first()
        if run is None:
            item.update({"status": "REPLAY_NOT_RUN", "replay_status": "REPLAY_PENDING", "reason": "NO_REPLAY_RUN_RECORDED"})
            return item
        result = dict(run.result_json or {})
        events = result.get("events") or []
        status = str(run.status)
        if status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
            item_status = "REPLAYED"
        elif status == "REPLAY_PARTIAL":
            item_status = "REPLAY_PARTIAL"
        elif status in {"FAILED", "REPLAY_FAILED"}:
            item_status = "REPLAY_FAILED"
        else:
            # Running, queued or any status this code does not know is pending, never reported as a failure.
            item_status = "REPLAY_PENDING"
            status = "REPLAY_PENDING"
        item.update({
            "status": item_status,
            "replay_status": status,
            "event_count": result.get("event_count", len(events)),
            "last_event": events[-1].get("type") if events else None,
            "lifecycle_status": result.get("lifecycle_status"),
            "termination_reason": result.get("termination_reason"),
            "entry_expired": bool(result.get("entry_expired")),
            "coverage_status": run.coverage_status,
            "replay_run_id": run.id,
            "decision_time_source": (getattr(materialization, "provenance_json", None) or {}).get("decision_time_source"),
            "decision_timestamp": HistoricalForwardingService._utc(materialization.signal.decision_timestamp).isoformat() if getattr(materialization, "signal", None) is not None else None,
        })
        return item

    def _canonical_auto_batch(self, session: Session, batch: HistoricalImportBatch) -> bool:
        """Allow historical replay from genuine forwards without claiming trust.

        ``canonical`` remains the stronger provenance tier, but it is not a
        prerequisite for an informational historical simulation. Every forward
        still needs immutable Telegram source identity and source timestamp.
        """
        metadata = batch.metadata_json or {}
        receipt_statuses = session.execute(select(HistoricalForwardReceipt.validation_status).where(HistoricalForwardReceipt.batch_id == batch.id)).scalars().all()
        if receipt_statuses and all(status == "DUPLICATE" for status in receipt_statuses):
            return True
        if metadata.get("mode") != "AUTO" or batch.source_kind != self.SOURCE_KIND:
            return False
        expected_source = self._normalize_chat_id(metadata.get("source_chat_id"))
        if expected_source is None:
            return False
        has_forward_provenance = session.scalar(
            select(HistoricalForwardReceipt.id).where(
                HistoricalForwardReceipt.batch_id == batch.id,
                HistoricalForwardReceipt.source_chat_id == expected_source,
                HistoricalForwardReceipt.source_message_id.is_not(None),
                HistoricalForwardReceipt.source_message_timestamp.is_not(None),
            ).limit(1)
        ) is not None
        if not has_forward_provenance:
            return False
        catalog = session.get(ChannelCatalog, batch.channel_catalog_id) if batch.channel_catalog_id else None
        if catalog is not None and catalog.telegram_channel_id != expected_source:
            return False
        shadow_id = metadata.get("shadow_channel_id")
        if shadow_id is not None:
            shadow = session.get(HistoricalShadowChannel, int(shadow_id))
            if shadow is None or shadow.telegram_channel_id != expected_source:
                return False
        return True

    def _measure_target_study_receipt(self, session, *, batch, receipt, end, limit, provider):
        from .historical_target_study_contract import target_terms, validate_target_study_candidate
        from .historical_target_observations import measure_targets_without_stop, prove_stopped_relative_basis
        default = {"mode": "TARGET_ONLY", "risk": None, "included_in_full_hit": False, "targets": []}
        terms = validate_target_study_candidate(receipt.raw_text, (receipt.metadata_json or {}).get("target_observation_terms"))
        if terms and terms.get("stop_state") == "STATED":
            default = {"mode": "RELATIVE_WITH_STOP", "stop_price": terms["stop_loss"], "targets": []}
        start = self._utc(receipt.source_message_timestamp)
        as_of = datetime.now(timezone.utc)
        to = min(end, as_of)
        if terms is None or start is None or to - start < timedelta(minutes=1):
            return {**default, "status": "UNVERIFIABLE", "reason": "TERMS_OR_WINDOW_UNVERIFIED"}
        # Same closed OHLCV provider/window contract. For a bounded one-page
        # evidence-only study, never fetch a wider/coarser approximate range.
        limit = min(limit, 1000)
        if to - start > timedelta(minutes=limit):
            return {**default, "status": "UNVERIFIABLE", "reason": "OUTSIDE_BOUNDED_WINDOW"}
        try:
            if provider is None:
                from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
                provider = BinanceHistoricalOhlcvProvider(max_pages=1)
            bars, endpoint, coverage = provider.fetch_with_coverage(
                asset=terms["asset"], market=terms["market"], interval="1m", start=start, end=to, limit=limit,
            )
            coverage_label = getattr(getattr(coverage, "status", None), "value", None)
            if terms.get("stop_state") == "STATED":
                basis = prove_stopped_relative_basis(terms=terms, candles=bars, decision_time=start, replay_end=to,
                                                     evidence_as_of=as_of, interval="1m", coverage=coverage_label)
                if basis is None:
                    return {**default, "status": "UNVERIFIABLE", "reason": "ENTRY_STOP_TARGET_ORDER_UNVERIFIED"}
                return self._run_verified_relative_study(session, batch=batch, receipt=receipt, terms=terms, basis=basis,
                                                         bars=bars, coverage=coverage, endpoint=endpoint, start=start, end=to, limit=limit)
            return measure_targets_without_stop(
                asset=terms["asset"], market=terms["market"], side=terms["side"], planned_entry=terms["entry"],
                targets=target_terms(terms), decision_time=start, replay_end=to, evidence_as_of=as_of,
                interval="1m", coverage=coverage_label, candles=bars,
            )
        except Exception:
            return {**default, "status": "UNVERIFIABLE", "reason": "MARKET_EVIDENCE_UNAVAILABLE"}

    @staticmethod
    def _accept_automatic_historical_draft(draft, *, policy: str) -> None:
        """Record a verified historical policy decision, never a user review or live activation."""
        draft.status = "ACCEPTED"
        draft.reviewed_at = datetime.now(timezone.utc)
        draft.review_note = f"Accepted by {policy}; this is a system policy action, not owner review."
        draft.override_json = {
            "policy": policy, "actor_type": "SYSTEM_POLICY", "human_reviewer": False, "live_activation": False,
        }

    def _run_verified_relative_study(self, session, *, batch, receipt, terms, basis, bars, coverage, endpoint, start, end, limit):
        """Commit the existing G4/G5/G6 sequence atomically using one fetched set of candles."""
        from .historical_adjudication_service import HistoricalAdjudicationService

        class ReuseClosedEvidence:
            def fetch_with_coverage(self, **request):
                if (str(request.get("asset", "")).upper() != terms["asset"]
                        or str(request.get("market", "")).upper() != terms["market"]
                        or request.get("interval") != "1m" or request.get("start") != start or request.get("end") != end):
                    raise HistoricalSignalValidationError("Relative replay requested different market evidence")
                return bars, endpoint, coverage

        with session.begin_nested():
            revision = self.message_foundation_service.record_receipt(session, receipt=receipt)
            candidate_draft = HistoricalAdjudicationService().adjudicate(session, revision_id=revision.id)
            if (candidate_draft.status not in {"DRAFT", "REVIEW_REQUIRED"} or candidate_draft.related_draft_id is not None
                    or candidate_draft.reviewed_by_user_id is not None
                    or self.materialization_service._flatten_candidate_ids(candidate_draft.evidence_chain_json)):
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:RELATIVE_EXISTING_REVIEW")
            self._accept_automatic_historical_draft(candidate_draft, policy="HISTORICAL_RELATIVE_STUDY_V1")
            receipt.validation_status = "STAGED"
            evidence = self.evidence_ingestion_service.ingest_automatic_forward_receipt(
                session, batch_id=batch.id, receipt=receipt, policy_version="HISTORICAL_RELATIVE_STUDY_V1",
            )
            if evidence is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:RELATIVE_EVIDENCE_REQUIRED")
            revision.evidence_id = evidence.id
            signal = self.materialization_service.materialize(session, draft_id=candidate_draft.id, verified_relative_basis=basis)
            materialization = session.scalar(select(HistoricalSignalMaterialization).where(
                HistoricalSignalMaterialization.draft_id == candidate_draft.id,
            ))
            if materialization is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:RELATIVE_DRAFT_NOT_MATERIALIZED")
            replay = self.replay_service.replay_g6(session, signal_id=signal.id, materialization_id=materialization.id,
                                                   start=start, replay_end=end, interval="1m", limit=limit,
                                                   provider=ReuseClosedEvidence())
            if replay.get("status") in ("FAILED", "REPLAY_FAILED"):
                raise HistoricalSignalValidationError("Relative replay could not use its existing candle evidence")
            events = list(replay.get("events") or [])
            target = next((e for e in events if e.event_type == "TP1" and e.replay_status == "VERIFIED"), None)
            stop = next((e for e in events if e.event_type == "SL" and e.replay_status == "VERIFIED"), None)
            ambiguous = any(e.event_type == "AMBIGUOUS" or e.replay_status != "VERIFIED" for e in events)
            report = {
                "mode": "RELATIVE_WITH_STOP", "status": "MEASURED", "stop_price": terms["stop_loss"],
                "entry_price": basis["entry_price"], "distance_pct": basis["distance_pct"],
                "targets": [{"index": 1, "price": basis["effective_target"], "status":
                             "ORDER_UNVERIFIABLE" if ambiguous else "OBSERVED" if target is not None else
                             "STOP_BEFORE_TARGET" if stop is not None else "NOT_OBSERVED_IN_WINDOW"}],
                "replay_status": replay.get("status"),
            }
        return report

    def run_confirmed_correction(self, session, *, batch_id, receipt_id, chat_id, request_id,
                                 replay_end=None, provider=None):
        """Same G5/G6 engines, but scoped to a single private, already-approved G4 record.

        The original batch's preview, classifier, recommendation and metrics do not acquire the user's edits.
        """
        from .historical_confirmed_correction import bind_source, find_correction, source_binding
        from .historical_single_truth import single_truth_record, projection_from_record

        receipt = session.scalar(select(HistoricalForwardReceipt).where(
            HistoricalForwardReceipt.id == receipt_id).with_for_update())
        if receipt is None or receipt.batch_id != batch_id:
            raise HistoricalSignalValidationError("Correction receipt no longer available")
        batch, receipt, revision = bind_source(
            session, binding=source_binding(receipt), owner_id=receipt.forwarding_user_id,
            receiver_chat_id=chat_id, source_chat_id=receipt.source_chat_id,
            source_message_id=receipt.source_message_id, source_time=receipt.source_message_timestamp)
        draft = find_correction(session, revision_id=revision.id, request_id=request_id, lock=True)
        reading = single_truth_record(session, receipt.id, HistoricalForwardReceipt, correction_draft=draft) if draft else None
        if not reading or not self._canonical_auto_batch(session, batch):
            raise HistoricalSignalValidationError("Correction provenance no longer available")
        projection = projection_from_record(reading, {}, None)
        if (draft.evidence_chain_json or {}).get("replay_item") is not None:
            return receipt, reading, projection, draft.evidence_chain_json["replay_item"]
        evidence = self.evidence_ingestion_service.ingest_automatic_forward_receipt(
            session, batch_id=batch.id, receipt=receipt, policy_version=self.AUTO_PROGRESS_POLICY)
        if evidence is None or revision.evidence_id != evidence.id or evidence.raw_text != receipt.raw_text:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CORRECTION_EVIDENCE_REQUIRED")
        signal = self.materialization_service.materialize(session, draft_id=draft.id)
        bridge = session.scalar(select(HistoricalSignalMaterialization).where(
            HistoricalSignalMaterialization.draft_id == draft.id))
        start = self._utc(signal.decision_timestamp)
        end = self._utc(replay_end) or datetime.now(timezone.utc)
        interval = self._auto_replay_interval(start, end)
        if interval == "1d":
            interval = "1m"
        item = {"receipt_id": receipt.id, "correction_request_id": request_id, "market_source": "USER_CONFIRMED",
                "materialization_status": "MATERIALIZED", "signal_id": signal.id, "source_timestamp": start.isoformat()}
        with session.begin_nested():
            replay = self.replay_service.replay_g6(session, signal_id=signal.id, materialization_id=bridge.id,
                                                  start=start, replay_end=end, interval=interval, provider=provider)
            run = replay.get("run")
            events = replay.get("events") or []
            status = replay.get("status") or "FAILED"
            item.update(status="REPLAYED" if status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"} else status,
                        replay_status=status, replay_run_id=getattr(run, "id", None), event_count=len(events),
                        last_event=getattr(events[-1], "event_type", None) if events else None,
                        interval=interval, coverage_status=getattr(run, "coverage_status", None),
                        lifecycle_status=self._lifecycle_status(signal, events))
            self._attach_measurement(item, signal, events, replay, status, start)
        draft.evidence_chain_json = {**draft.evidence_chain_json, "replay_item": self._persistable_items([item])[0]}
        session.flush()
        return receipt, reading, projection, item

    def auto_progress_canonical_batch(
        self,
        session: Session,
        *,
        batch_id: int,
        replay_end: datetime | None = None,
        limit: int = 1500,
        provider=None,
    ) -> dict[str, Any]:
        """Advance eligible historical items only; never creates live trading state."""
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None:
            raise HistoricalSignalValidationError("Forwarding batch does not exist")
        previous = ((batch.metadata_json or {}).get("auto_progression") or {}).get("items") or []
        previous_by_receipt = {int(item["receipt_id"]): item for item in previous if item.get("receipt_id") is not None}
        if not self._canonical_auto_batch(session, batch):
            return {
                "status": "BLOCKED",
                "reason": "AUTO_PROGRESS_REQUIRES_TELEGRAM_FORWARD_PROVENANCE",
                "progressed": 0,
                "review_required": int(batch.accepted_records or 0),
                "failed": 0,
                "partial": 0,
                "items": list(previous),
            }
        if not 1 <= limit <= 1500:
            raise HistoricalSignalValidationError("Replay limit must be between 1 and 1500")

        end = self._utc(replay_end) or datetime.now(timezone.utc)
        existing_summary = (batch.metadata_json or {}).get("auto_progression")
        receipts = session.execute(
            select(HistoricalForwardReceipt)
            .where(HistoricalForwardReceipt.batch_id == batch_id)
            .order_by(HistoricalForwardReceipt.id)
        ).scalars().all()
        cohort_source = None
        if batch.source_kind == self.SOURCE_KIND:
            cohort_source = self._normalize_chat_id((batch.metadata_json or {}).get("source_chat_id"))
        observed = {
            r.id: r for r in receipts
            if cohort_source is not None and batch.requested_by_user_id is not None
            and r.source_chat_id == cohort_source and r.forwarding_user_id == batch.requested_by_user_id
            and r.source_origin_type == "CHANNEL" and r.source_message_id is not None and r.source_message_timestamp is not None
        }

        def classification_summary():
            return summarize_observed_receipts(receipts, source_chat_id=cohort_source, owner_id=batch.requested_by_user_id)

        def attach_receipt_classification(item):
            receipt = observed.get(item.get("receipt_id"))
            label = (receipt.metadata_json or {}).get("channel_message_classification") if receipt is not None else None
            if not isinstance(label, dict):
                return item
            out = dict(item, channel_message_classification=label)
            if label.get("kind") == "SUCCESS_CLAIM":
                from .historical_claim_comparison import compare_claim_to_reviewed_original
                try:
                    with session.begin_nested():
                        comparison = compare_claim_to_reviewed_original(
                            session, receipt=receipt, owner_id=batch.requested_by_user_id, source_chat_id=cohort_source,
                        )
                except Exception:
                    comparison = {"status": "ORIGINAL_COMPARISON_UNAVAILABLE"}
                if comparison is not None:
                    out["claim_comparison"] = comparison
            return out

        staged_exists = any(receipt.validation_status == "STAGED" for receipt in receipts)
        duplicate_exists = any(receipt.validation_status == "DUPLICATE" for receipt in receipts)
        pending_target_study = any(r.validation_status == TARGET_STUDY and r.id in observed for r in receipts)
        if not staged_exists and not duplicate_exists and not pending_target_study and existing_summary:
            return {
                "status": existing_summary.get("status", "COMPLETED_UNVERIFIABLE"),
                "progressed": existing_summary.get("progressed", 0),
                "review_required": existing_summary.get("review_required", 0),
                "failed": existing_summary.get("failed", 0),
                "partial": existing_summary.get("partial", 0),
                "items": [attach_receipt_classification(item) for item in existing_summary.get("items", [])] + [
                    attach_receipt_classification({"receipt_id": receipt.id, "status": TARGET_STUDY,
                                                   "target_study": receipt.metadata_json["target_study_result"]["result"]})
                    for receipt in observed.values() if receipt.validation_status == "INGESTED"
                    and ((receipt.metadata_json or {}).get("target_study_result") or {}).get("result", {}).get("mode") == "RELATIVE_WITH_STOP"
                ],
                "channel_message_cohort": classification_summary(),
            }
        items: list[dict[str, Any]] = []
        zones_budget = self.ZONES_FETCH_BUDGET
        progressed = 0
        review_required = 0
        failed = 0
        partial = 0
        replay_statuses: list[str] = []

        duplicate_count = 0
        for receipt in receipts:
            stored_report = ((receipt.metadata_json or {}).get("target_study_result") or {}).get("result")
            if (receipt.validation_status == "INGESTED" and receipt.id in observed and isinstance(stored_report, dict)
                    and stored_report.get("mode") == "RELATIVE_WITH_STOP"):
                items.append({"receipt_id": receipt.id, "status": TARGET_STUDY, "target_study": stored_report})
                continue
            if receipt.validation_status == TARGET_STUDY and receipt.id in observed:
                # Target-only is read-only; a source-explicit stopped percentage
                # can use the same strict G5/G6 path only after deterministic proof.
                answer = (receipt.metadata_json or {}).get("target_study_result")
                window = min(end, datetime.now(timezone.utc)).replace(second=0, microsecond=0).isoformat()
                if isinstance(answer, dict) and answer.get("window_minute") == window:
                    report = answer["result"]
                elif zones_budget <= 0:
                    manual = (receipt.metadata_json or {}).get("target_observation_terms") or {}
                    report = ({"mode": "RELATIVE_WITH_STOP", "stop_price": manual.get("stop_loss"), "targets": []}
                              if manual.get("stop_state") == "STATED" else
                              {"mode": "TARGET_ONLY", "risk": None, "included_in_full_hit": False, "targets": []})
                    report.update(status="UNVERIFIABLE", reason="HISTORICAL_EVIDENCE_BUDGET")
                else:
                    zones_budget -= 1
                    report = self._measure_target_study_receipt(session, batch=batch, receipt=receipt, end=end, limit=limit, provider=provider)
                    if report.get("mode") == "RELATIVE_WITH_STOP" and receipt.validation_status == "INGESTED":
                        progressed += 1
                        replay_statuses.append(report.get("replay_status") or "COMPLETED_UNVERIFIABLE")
                    if report.get("status") in {"MEASURED", "ENTRY_NOT_OBSERVED"}:
                        receipt.metadata_json = dict(receipt.metadata_json or {}, target_study_result={"window_minute": window, "result": report})
                items.append({"receipt_id": receipt.id, "status": TARGET_STUDY, "target_study": report})
                continue
            if receipt.validation_status == "DUPLICATE":
                duplicate_count += 1
                resolution = (receipt.metadata_json or {}).get("duplicate_resolution") or {}
                if receipt.source_chat_id is not None and receipt.source_message_id is not None:
                    _md = receipt.metadata_json or {}
                    _fresh = (_md.get("decision_reading")
                              or ((_md.get("ai_routing") or {}).get("final_reading")) or None)
                    refreshed = self._duplicate_resolution(
                        session, source_chat_id=int(receipt.source_chat_id),
                        source_message_id=int(receipt.source_message_id),
                        requesting_user_id=receipt.forwarding_user_id,
                        fresh_reading=_fresh if isinstance(_fresh, dict) else None,
                    )
                    if refreshed is not None:
                        resolution = refreshed
                        receipt.metadata_json = {**(receipt.metadata_json or {}), "duplicate_resolution": resolution,
                                                 **({"reprocess_lineage": resolution["reprocess_lineage"]}
                                                    if resolution.get("reprocess_lineage") else {})}
                        session.flush()
                replay = resolution.get("replay") or {}
                replay_status = str(replay.get("replay_status") or "")
                previous_receipt_id = resolution.get("previous_receipt_id")
                # Duplicate identity is resolved before G6. The replay service is now
                # the single Decision Authority: it may REUSE a valid current run or
                # create a new non-destructive run for any stale/failed/partial case.
                if previous_receipt_id:
                    try:
                        healed = self.replay_service.retry_g6(session, receipt_id=int(previous_receipt_id), provider=provider)
                        healed_run = healed.get("run")
                        if healed_run is not None:
                            result = dict(healed_run.result_json or {})
                            events = result.get("events") or []
                            replay = {**replay, "replay_status": str(healed_run.status), "event_count": result.get("event_count", len(events)), "last_event": events[-1].get("type") if events else None, "lifecycle_status": result.get("lifecycle_status"), "resolution_quality": result.get("resolution_quality"), "termination_reason": result.get("termination_reason"), "exit_timestamp": result.get("exit_timestamp"), "coverage_status": healed_run.coverage_status, "run_id": healed_run.id, "run_ref": healed_run.run_ref}
                            resolution["replay"] = replay
                            # Re-read the resolution so market/measurement match the
                            # run that now stands, never the superseded one.
                            if receipt.source_chat_id is not None and receipt.source_message_id is not None:
                                _md2 = receipt.metadata_json or {}
                                _fresh2 = (_md2.get("decision_reading")
                                           or ((_md2.get("ai_routing") or {}).get("final_reading")) or None)
                                refreshed = self._duplicate_resolution(
                                    session, source_chat_id=int(receipt.source_chat_id),
                                    source_message_id=int(receipt.source_message_id),
                                    requesting_user_id=receipt.forwarding_user_id,
                                    fresh_reading=_fresh2 if isinstance(_fresh2, dict) else None,
                                )
                                if refreshed is not None and (refreshed.get("replay") or {}).get("run_id") == healed_run.id:
                                    resolution = refreshed
                                    replay = resolution.get("replay") or replay
                            receipt.metadata_json = {**(receipt.metadata_json or {}), "duplicate_resolution": resolution}
                            session.flush()
                            healed_status = str(healed_run.status)
                            if healed_status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
                                replay_statuses.append(healed_status)
                            elif healed_status == "REPLAY_PARTIAL":
                                partial += 1
                                replay_statuses.append(healed_status)
                            elif healed_status == "REPLAY_FAILED":
                                failed += 1
                                replay_statuses.append(healed_status)
                            else:
                                failed += 1
                                replay_statuses.append(healed_status)
                    except HistoricalSignalValidationError as exc:
                        # The earlier receipt never became a replayable signal: say so honestly (review), not "failed".
                        review_required += 1
                        replay = {**replay, "replay_status": "REVIEW_REQUIRED", "retry_error_type": type(exc).__name__,
                                  "reason": "PREVIOUS_RECEIPT_NOT_MATERIALIZED"}
                        resolution["replay"] = replay
                        receipt.metadata_json = {**(receipt.metadata_json or {}), "duplicate_resolution": resolution}
                        session.flush()
                    except Exception as exc:
                        failed += 1
                        logging.getLogger(__name__).warning("G6 duplicate retry failed: receipt_id=%s previous_receipt_id=%s detail=%s", receipt.id, previous_receipt_id, _safe_error_detail(exc))
                        replay = {**replay, "replay_status": "FAILED", "retry_error_type": type(exc).__name__}
                        resolution["replay"] = replay
                        receipt.metadata_json = {**(receipt.metadata_json or {}), "duplicate_resolution": resolution}
                        session.flush()
                duplicate_item = {
                    "receipt_id": receipt.id,
                    "status": "ALREADY_REGISTERED",
                    "replay_status": replay.get("replay_status"),
                    "event_count": replay.get("event_count", 0),
                    "last_event": replay.get("last_event"),
                    "lifecycle_status": replay.get("lifecycle_status"),
                    "resolution_quality": replay.get("resolution_quality"),
                    "termination_reason": replay.get("termination_reason"),
                    "exit_timestamp": replay.get("exit_timestamp"),
                    "coverage_status": replay.get("coverage_status"),
                    "coverage_ratio": replay.get("coverage_ratio"),
                    "assumed_market": replay.get("assumed_market"),
                    "market_fallback": bool(replay.get("market_fallback")),
                    "measurement": replay.get("measurement"),
                    "replay_run_id": replay.get("run_id"),
                    "duplicate": True,
                    "market_source": replay.get("market_source"),
                    "reprocess_lineage": resolution.get("reprocess_lineage") or replay.get("reprocess_lineage"),
                    "previous_receipt_id": resolution.get("previous_receipt_id"),
                    "effective_receipt_id": resolution.get("effective_receipt_id"),
                    "canonical_message_id": resolution.get("canonical_message_id"),
                    "message": "SOURCE_MESSAGE_ALREADY_REGISTERED",
                }
                self._log_receipt_decision(receipt, item=duplicate_item, decision="REUSE_OR_REPROCESS")
                items.append(duplicate_item)
                continue
            if receipt.validation_status != "STAGED":
                if receipt.id in previous_by_receipt:
                    items.append(previous_by_receipt[receipt.id])
                elif receipt.validation_status == "INGESTED":
                    # Already ingested by an earlier pass whose summary was not kept: report what the database holds
                    # instead of an empty list (which printed 0 / 0 / 0 for items that had in fact been simulated).
                    items.append(self._item_from_db(session, receipt))
                continue
            item: dict[str, Any] = {"receipt_id": receipt.id, "status": "REVIEW_REQUIRED"}
            # Classify within existing intake, before replay. The label is descriptive only.
            has_media = bool((receipt.metadata_json or {}).get("media"))
            if receipt.id in observed:
                item["channel_message_classification"] = classify_message(receipt.raw_text, has_media=has_media)
            signal = None
            materialization = None
            start = None
            try:
                with session.begin_nested():
                    revision = session.execute(
                        select(HistoricalMessageRevision)
                        .where(HistoricalMessageRevision.receipt_id == receipt.id)
                        .order_by(HistoricalMessageRevision.revision_number.desc())
                    ).scalars().first()
                    if revision is None:
                        # G1 deduplicates canonical revisions by message/content hash.
                        # A repeated genuine forward can therefore reuse an existing
                        # revision whose receipt_id points at an earlier receipt. Recover
                        # that shared revision through the foundation contract instead of
                        # treating the new receipt as an administrative review failure.
                        revision = self.message_foundation_service.record_receipt(
                            session,
                            receipt=receipt,
                        )
                    if revision is None:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:REVISION_NOT_FOUND")
                    draft = session.execute(
                        select(HistoricalRecommendationDraft).where(
                            HistoricalRecommendationDraft.revision_id == revision.id,
                            HistoricalRecommendationDraft.draft_kind == "NEW_RECOMMENDATION",
                        )
                    ).scalar_one_or_none()
                    if draft is None:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:DRAFT_NOT_FOUND")
                    projection = (draft.evidence_chain_json or {}).get("semantic_materialization") or {}
                    if receipt.id in observed:
                        item["channel_message_classification"] = classify_message(receipt.raw_text, projection, has_media=has_media)
                    # The fresh receipt's own complete reading is the progression
                    # record; a stale draft projection built from an earlier
                    # receipt of the same canonical message must not block it
                    # (ENA receipt 691). Without a fresh SUCCESS reading the
                    # stored projection gate below binds unchanged.
                    from capitalguard.application.services.historical_single_truth import (
                        projection_from_record as _projection_from_record,
                        single_truth_record as _single_truth_record)
                    _fresh_record = _single_truth_record(session, receipt.id, HistoricalForwardReceipt)
                    _fresh_success = (_fresh_record is not None
                                      and _projection_from_record(_fresh_record, {}, None).get("status") == "SUCCESS")
                    if projection.get("status") != "SUCCESS" and not _fresh_success:
                        # Field NAMES only, never values: names the real blocker without leaking message content.
                        _GATE_LOG.warning(
                            "Semantic gate blocked receipt_id=%s status=%s missing=%s conflicting=%s",
                            receipt.id,
                            str(projection.get("status"))[:32],
                            [str(n)[:32] for n in (projection.get("missing_fields") or [])][:10],
                            [str(n)[:32] for n in (projection.get("conflicting_fields") or [])][:10],
                        )
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:SEMANTIC_REVIEW_REQUIRED")
                    # An ACCEPTED draft is not a blocker: acceptance (system policy or
                    # documented review) is exactly what materialization requires, and
                    # a re-forward of a message whose earlier attempt accepted the
                    # shared revision's draft but never created evidence must still
                    # progress on the fresh reading (ENA receipt 688: complete
                    # reading, STAGED for ever behind an unnamed generic reason).
                    # Only a draft a reviewer closed against progression blocks, by name.
                    if draft.status == "REJECTED":
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:DRAFT_REJECTED")
                    if draft.status in {"SUPERSEDED", "CANCELLED"}:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:DRAFT_SUPERSEDED")
                    if draft.status not in {"DRAFT", "REVIEW_REQUIRED", "ACCEPTED"}:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:DRAFT_REVIEW_REQUIRED")
                    # A successful semantic projection is the system-policy acceptance
                    # boundary for genuine Telegram forwards. The adjudicator may still
                    # have marked the draft REVIEW_REQUIRED because extracted candidates
                    # start as PENDING; AUTO progression accepts those candidates below.
                    from capitalguard.application.services.historical_single_truth import single_truth_record, projection_from_record
                    st_record = single_truth_record(session, receipt.id, HistoricalForwardReceipt)
                    st_mode = st_record is not None
                    if st_mode and projection_from_record(st_record, {}, None).get("status") != "SUCCESS":
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED")
                    candidate_ids = self.materialization_service._flatten_candidate_ids(draft.evidence_chain_json)
                    candidates = session.execute(
                        select(HistoricalFinancialCandidate).where(HistoricalFinancialCandidate.id.in_(candidate_ids))
                    ).scalars().all() if candidate_ids else []
                    if (not candidate_ids or len(candidates) != len(candidate_ids)) and not st_mode:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:CANDIDATE_PROVENANCE_INCOMPLETE")
                    if any(candidate.status != "CANDIDATE" for candidate in candidates) and not st_mode:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:CANDIDATE_CONFLICT")
                    # REVIEW_REQUIRED is an internal adjudication state. A complete
                    # semantic projection is the system-policy acceptance boundary;
                    # genuine field conflicts were already rejected by candidate.status
                    # above, so this state must not block informational historical replay.
                    if any(candidate.review_status not in {"PENDING", "ACCEPTED", "REVIEW_REQUIRED"} for candidate in candidates) and not st_mode:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:CANDIDATE_REVIEW_REQUIRED")
                    for candidate in candidates:
                        if not st_mode:
                            candidate.review_status = "ACCEPTED"
                    if draft.status != "ACCEPTED":
                        # Never overwrite an existing acceptance record (human or policy).
                        self._accept_automatic_historical_draft(draft, policy=self.AUTO_PROGRESS_POLICY)
                    evidence = self.evidence_ingestion_service.ingest_automatic_forward_receipt(
                        session,
                        batch_id=batch.id,
                        receipt=receipt,
                        policy_version=self.AUTO_PROGRESS_POLICY,
                    )
                    if evidence is None:
                        raise HistoricalSignalMaterializationBlocked("AUTO_PROGRESS_BLOCKED:EVIDENCE_NOT_CREATED")
                    revision.evidence_id = evidence.id
                    pre_existing_materialization = session.execute(
                        select(HistoricalSignalMaterialization).where(
                            HistoricalSignalMaterialization.draft_id == draft.id
                        )
                    ).scalar_one_or_none()
                    signal = self.materialization_service.materialize(
                        session, draft_id=draft.id, receipt_id=receipt.id)
                    materialization = session.execute(
                        select(HistoricalSignalMaterialization).where(
                            HistoricalSignalMaterialization.draft_id == draft.id
                        )
                    ).scalar_one()
                    start = self._utc(signal.decision_timestamp)
                    _market_source = (materialization.provenance_json or {}).get("market_source")
                    if _market_source:
                        item["market_source"] = _market_source
                    _effective = (materialization.provenance_json or {}).get("effective_receipt_id")
                    if _effective is not None:
                        item["effective_receipt_id"] = _effective
                    item.update({
                        "status": "MATERIALIZED",
                        "materialization_status": "MATERIALIZED",
                        "signal_id": signal.id,
                        "public_ref": signal.public_ref,
                        "replay_policy": self.AUTO_PROGRESS_POLICY,
                        "source_timestamp": start.isoformat(),
                    })
                    if pre_existing_materialization is not None:
                        # Reuse of an earlier materialization must never present
                        # its defective shares as this reading's result: when the
                        # fresh reading carries complete observed shares bound to
                        # the same target prices, measurement is reprocessed from
                        # it (original row untouched, duplicate outside the
                        # denominator, lineage declared) — the same plan the
                        # duplicate-card path applies.
                        fresh_reading = (receipt.metadata_json or {}).get("decision_reading")
                        plan = duplicate_reprocess_plan(signal.targets, fresh_reading)
                        if plan is not None and not self._reprocess_plan_matches(
                                signal, materialization, fresh_reading):
                            # Events were simulated on the old entry/stop plan;
                            # differing fresh weights or stop condition must not
                            # inherit them as if simulated from the new reading.
                            plan = None
                            item["record_reuse"] = "PRE_EXISTING_MATERIALIZATION_PLAN_MISMATCH"
                        if plan is not None:
                            item["reprocess_targets"] = plan["targets"]
                            item["reprocess_entry_levels"] = plan.get("entry_levels")
                            item["reprocess_lineage"] = plan["lineage"]
                        elif "record_reuse" not in item:
                            item["record_reuse"] = "PRE_EXISTING_MATERIALIZATION"
                progressed += 1
            except (HistoricalSignalMaterializationBlocked, HistoricalEvidenceIngestionError) as exc:
                item["materialization_status"] = "BLOCKED"
                item["reason"] = str(exc)
                review_required += 1
                self._log_receipt_decision(receipt, item=item, decision="BLOCKED")
                items.append(item)
                continue
            except Exception as exc:
                item["status"] = "PROGRESSION_FAILED"
                item["materialization_status"] = "FAILED"
                item["reason"] = f"AUTO_PROGRESS_FAILED:{type(exc).__name__}"
                failed += 1
                self._log_receipt_decision(receipt, item=item, decision="FAILED")
                items.append(item)
                continue

            # Network/provider work happens after the G5 savepoint has released.
            interval = self._auto_replay_interval(start, end)
            if interval == "1d":
                # A first-time forward of an old signal takes the same adaptive path as a re-forward (daily to find the day, 1m to resolve it).
                interval = "1m"
            adaptive_fallback_used = False
            while True:
                replay_returned = False
                try:
                    with session.begin_nested():
                        replay = self.replay_service.replay_g6(
                            session,
                            signal_id=signal.id,
                            materialization_id=materialization.id,
                            start=start,
                            replay_end=end,
                            interval=interval,
                            limit=limit,
                            provider=provider,
                        )
                        replay_returned = True  # a retry is only safe when replay_g6 itself raised: nothing after it ran
                        item["market_assumed"] = bool(replay.get("market_assumed"))
                        item["assumed_market"] = replay.get("assumed_market")
                        item["market_fallback"] = bool(replay.get("market_fallback"))
                        events = replay.get("events") or []
                        result_status = str(replay.get("status") or "FAILED")
                        run = replay.get("run")
                        coverage = replay.get("coverage")
                        coverage_status = getattr(run, "coverage_status", None) or (coverage.status.value if coverage else None)
                        coverage_ratio = getattr(run, "coverage_ratio", None)
                        if coverage_ratio is None and coverage is not None:
                            coverage_ratio = coverage.coverage_ratio
                        actual_start = getattr(run, "actual_start", None) or (coverage.actual_start if coverage else None)
                        actual_end = getattr(run, "actual_end", None) or (coverage.actual_end if coverage else None)
                        item.update({
                            "status": "REPLAYED" if result_status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"} else "REPLAY_PARTIAL" if result_status == "REPLAY_PARTIAL" else "REPLAY_FAILED",
                            "replay_status": result_status,
                            "event_count": len(events),
                            "last_event": getattr(events[-1], "event_type", None) if events else None,
                            "lifecycle_status": self._lifecycle_status(signal, events),
                            "interval": interval,
                            "coverage_status": coverage_status,
                            "replay_run_id": getattr(run, "id", None),
                            "coverage_ratio": coverage_ratio,
                            "coverage_start": actual_start.isoformat() if actual_start else None,
                            "coverage_end": actual_end.isoformat() if actual_end else None,
                            "decision_time_source": (getattr(materialization, "provenance_json", None) or {}).get("decision_time_source"),
                            "decision_timestamp": self._utc(signal.decision_timestamp).isoformat(),
                        })
                        replay_statuses.append(result_status)
                        measure_signal = signal
                        if item.get("reprocess_targets"):
                            from types import SimpleNamespace as _NS
                            measure_signal = _NS(entry=signal.entry, stop_loss=signal.stop_loss,
                                                 side=signal.side, targets=item["reprocess_targets"],
                                                 market=signal.market,
                                                 decision_timestamp=signal.decision_timestamp)
                        self._attach_measurement(item, measure_signal, events, replay, result_status, start)
                        if result_status == "FAILED":
                            # The provider/validation message is one of our own static strings (never a raw upstream body).
                            failure_reason = str(replay.get("failure_reason") or getattr(run, "failure_reason", None) or "")[:200]
                            item["failure_reason"] = failure_reason or None
                            # Only a provider failure reaches here (other exceptions are re-raised by the replay service).
                            item["failure_code"] = "PROVIDER_UNAVAILABLE"
                            logging.getLogger(__name__).warning(
                                "G6 replay run failed: receipt_id=%s signal_id=%s interval=%s reason=%s",
                                receipt.id, signal.id, interval, failure_reason or "-")
                        if result_status in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
                            pass
                        elif result_status == "REPLAY_PARTIAL":
                            partial += 1
                        elif result_status == "REPLAY_FAILED":
                            failed += 1
                        else:
                            failed += 1
                    if replay_returned:
                        # Outside the savepoint (the fetch is network work); a per-batch fetch budget keeps provider load bounded.
                        zones_budget = self._attach_zones(
                            item, receipt, signal, replay, provider, end, zones_budget,
                            stop_close=(materialization.provenance_json or {}).get("stop_close"),
                        )
                    break
                except Exception as exc:
                    if not replay_returned and not adaptive_fallback_used and interval != "1m" and not isinstance(exc, HistoricalSignalValidationError):
                        adaptive_fallback_used = True
                        item["adaptive_fallback"] = True  # internal flag for counting, not shown on the card
                        logging.getLogger(__name__).warning("G6 replay retry on adaptive path: receipt_id=%s from_interval=%s detail=%s", receipt.id, interval, _safe_error_detail(exc))
                        interval = "1m"
                        continue
                    logging.getLogger(__name__).error(
                        "G6 batch replay failed (%s): receipt_id=%s signal_id=%s materialization_id=%s "
                        "interval=%s replay_end=%s validation_reason=%s detail=%s",
                        type(exc).__name__,
                        receipt.id,
                        getattr(signal, "id", None),
                        getattr(materialization, "id", None),
                        interval,
                        end.isoformat(),
                        _safe_validation_reason(exc),
                        _safe_error_detail(exc),
                    )
                    # Type only: raw provider/runtime exception text is not safe API output.
                    error_message = f"[{type(exc).__name__}] replay failed; G5 evidence was preserved."
                    item.update({
                        "status": "REPLAY_FAILED",
                        "replay_status": "FAILED",
                        "reason": error_message,
                        "error_type": type(exc).__name__,
                        "failure_reason": _known_failure_reason(exc),
                        "error_message": "replay failed",
                        "interval": interval,
                        "replay_end": end.isoformat(),
                    })
                    failed += 1
                break

            items.append(item)
            self._log_receipt_decision(receipt, item=item, decision="REPLAY")

        remaining_staged = sum(
            1 for receipt in receipts
            if receipt.validation_status == "STAGED"
        )

        if remaining_staged == 0 and progressed:
            batch.status = "EVIDENCE_INGESTED"

        overall_status = "PARTIAL"

        if (
            not progressed
            and not review_required
            and not failed
            and partial == 0
            and duplicate_count
        ):
            overall_status = "ALREADY_REGISTERED"

        elif (
            progressed
            and not review_required
            and not failed
            and partial == 0
        ):
            overall_status = (
                "COMPLETED_UNVERIFIABLE"
                if "COMPLETED_UNVERIFIABLE" in replay_statuses
                else "COMPLETED"
            )

        elif partial > 0:
            overall_status = "PARTIAL"

        # Keep derived per-message metadata on its receipt, so scoped historical purge
        # removes it. The aggregate is computed on read and never cached on the batch.
        for item in items:
            receipt = observed.get(item.get("receipt_id"))
            label = item.get("channel_message_classification")
            if receipt is not None and label is not None:
                receipt.metadata_json = dict(receipt.metadata_json or {}, channel_message_classification=label)
        channel_message_cohort = classification_summary()
        batch.metadata_json = {
            **(batch.metadata_json or {}),
            "auto_progression": {
                "policy": self.AUTO_PROGRESS_POLICY,
                "status": overall_status,
                "progressed": progressed,
                "review_required": review_required,
                "failed": failed,
                "partial": partial,
                "duplicate_count": duplicate_count,
                "replay_end": end.isoformat(),
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "items": self._persistable_items(items),
            },
        }
        session.flush()
        return {
            "status": overall_status,
            "progressed": progressed,
            "review_required": review_required,
            "failed": failed,
            "partial": partial,
            "duplicate_count": duplicate_count,
            "items": [attach_receipt_classification(item) for item in items],
            "channel_message_cohort": channel_message_cohort,
            "cycle_completed": True,
        }

    def validate_batch(self, session: Session, *, batch_id: int, owner_note: str) -> HistoricalImportBatch:
        preview = self.preview_batch(session, batch_id=batch_id)
        if not owner_note.strip():
            raise HistoricalSignalValidationError("Owner approval note is required")
        batch = self.signal_service.validate_import_batch(
            session,
            batch_id=batch_id,
            accepted_records=preview.accepted_records,
            rejected_records=preview.rejected_records,
        )
        batch.metadata_json = {**(batch.metadata_json or {}), "owner_approval_note": owner_note.strip()}
        session.flush()
        return batch

