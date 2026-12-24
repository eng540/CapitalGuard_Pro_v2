from __future__ import annotations

import logging

import hashlib
import json
import math
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.application.display_presentation import status_label_ar
from capitalguard.application.services.continuum_handoff_gate import ContinuumHandoffFacts, ContinuumHandoffGate
from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionService
from capitalguard.application.services.historical_owner_review_service import HistoricalOwnerReviewService
from capitalguard.application.services.lifecycle_service import UserTradeManagementRejected
from capitalguard.application.services.operational_admission_service import OperationalAdmissionService
from capitalguard.application.services.operational_decision_service import OperationalDecisionService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalImportBatch, HistoricalSignal, HistoricalSignalEvidence, HistoricalSignalMaterialization, User, UserTrade, UserTradeStatusEnum, WebCommandAudit
from capitalguard.infrastructure.db.plan_projection import owned_personal_scalar_user_trade
from capitalguard.infrastructure.db.repository import UserRepository, user_trade_market


logger = logging.getLogger(__name__)


_BE_GUARD_REFUSALS = frozenset({
    "Cannot move to BE: live price unavailable, try again.",
    "Cannot move to BE: price is already beyond the breakeven level.",
})


class WebCommandError(ValueError):
    """Raised when a privileged Web command violates the Core command boundary."""


class WebTradeAttemptUnconfirmed(WebCommandError):
    """The reserved attempt has no committed terminal outcome; never execute it again."""


class WebTradeAttemptConflict(WebCommandError):
    """A reserved or existing key was submitted with a different request."""


class WebTradeAttemptRefused(WebCommandError):
    """A checked business refusal was committed without a trade mutation."""


class WebMarketReviewChanged(WebCommandError):
    """The latest eligible quote no longer matches the interactive review basis."""


class WebMarketPreviewAlreadyUsed(WebCommandError):
    """A new MARKET write is refused; recover the existing outcome with the read route."""


class WebConfirmationPending(WebCommandError):
    """Another request owns this same preview command; retry it, never start a new one."""



def _wrap_command_error(exc: ValueError) -> "WebCommandError":
    """Wrap an inner ValueError for the Web command boundary.

    Only proven safe exception classes pass their text through (constructors
    traced: static strings, internal constants, or the caller's own submitted
    values). Plain ValueErrors from deeper chains become a static message;
    the inner type is logged for operators.
    """
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked,
    )
    from capitalguard.application.services.historical_web_intake_service import (
        HistoricalWebIntakeError,
    )

    if isinstance(exc, WebCommandError):
        return exc
    if isinstance(exc, (HistoricalWebIntakeError, HistoricalSignalMaterializationBlocked)):
        return WebCommandError(str(exc))
    logger.warning("Web command inner ValueError wrapped as static (%s)", type(exc).__name__)
    return WebCommandError("Command rejected: invalid command parameters")

class WebCommandService:
    _IDEMPOTENCY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,159}$")

    REVIEW = "HISTORICAL_OWNER_REVIEW"
    INGEST = "HISTORICAL_EVIDENCE_INGEST"
    MATERIALIZE = "HISTORICAL_SIGNAL_MATERIALIZE"
    REPLAY_BINANCE = "HISTORICAL_BINANCE_REPLAY"
    G6_REPLAY = "G6_HISTORICAL_REPLAY"
    CONTINUUM_HANDOFF_DECISION = "CONTINUUM_HANDOFF_DECISION"
    CONTINUUM_HANDOFF_EXECUTE = "CONTINUUM_HANDOFF_EXECUTE"
    CONTINUUM_ACTIVATE_USER_TRADE = "CONTINUUM_ACTIVATE_USER_TRADE"
    CLOSE_USER_TRADE = "USER_TRADE_MANUAL_CLOSE"
    PARTIAL_CLOSE_USER_TRADE = "USER_TRADE_MANUAL_PARTIAL_CLOSE"
    MOVE_USER_TRADE_STOP_TO_BREAKEVEN = "USER_TRADE_MOVE_STOP_TO_BREAKEVEN"
    UPDATE_PENDING_USER_TRADE_ENTRY = "USER_TRADE_PENDING_ENTRY_UPDATE"
    CANCEL_USER_TRADE = "USER_TRADE_PENDING_CANCEL"
    ASSIGN_ANALYST = "ANALYST_ROLE_ASSIGNMENT"
    CREATE_ANALYST_RECOMMENDATION = "ANALYST_RECOMMENDATION_CONFIRM"

    @staticmethod
    def _require_owner(session: Session, actor_telegram_id: int):
        configured_owner = str(settings.TELEGRAM_ADMIN_CHAT_ID or "")
        if not configured_owner or configured_owner != str(actor_telegram_id):
            raise WebCommandError("Owner authorization required")
        user = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if user is None:
            raise WebCommandError("Owner identity does not exist in Core")
        return user

    def require_owner(self, session: Session, actor_telegram_id: int):
        """Existing owner assertion for historical inspection."""
        return self._require_owner(session, actor_telegram_id)

    def require_active_owner(self, session: Session, actor_telegram_id: int):
        """The W4 operations workspace also requires an active account."""
        owner = self._require_owner(session, actor_telegram_id)
        if not owner.is_active:
            raise WebCommandError("Active owner authorization required")
        return owner

    @staticmethod
    def require_analyst(session: Session, actor_telegram_id: int):
        actor = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if actor is None or not actor.is_active or actor.user_type != UserType.ANALYST:
            raise WebCommandError("Analyst authorization required")
        return actor

    def assign_analyst(self, session: Session, *, actor_telegram_id: int,
                       target_telegram_id: int, idempotency_key: str) -> dict:
        """Assign an existing active Core user; never provision or activate accounts here."""
        owner = self._require_owner(session, actor_telegram_id)
        if not owner.is_active:
            raise WebCommandError("Owner authorization required")
        target = session.execute(
            select(User).where(User.telegram_user_id == target_telegram_id).with_for_update()
        ).scalar_one_or_none()
        if target is None or not target.is_active:
            raise WebCommandError("An existing active Core user is required")

        request_hash = self._fingerprint(self.ASSIGN_ANALYST, actor_telegram_id, "USER", target.id, {})
        replay = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if replay is not None:
            return replay
        before = target.user_type.value
        changed = target.user_type != UserType.ANALYST
        # Use Core's existing identity allocator, including for earlier analysts without a code.
        target = UserRepository(session).find_or_create(target_telegram_id, user_type=UserType.ANALYST)
        response = {"ok": True, "role": "analyst", "previous_role": before.lower(), "changed": changed}
        self._record(session, idempotency_key=idempotency_key, command_type=self.ASSIGN_ANALYST,
                     actor_user_id=owner.id, target_type="USER", target_id=target.id,
                     request_hash=request_hash, response=response)
        return response

    @staticmethod
    def _fingerprint(
        command_type: str,
        actor_telegram_id: int,
        target_type: str,
        target_id: int,
        payload: dict,
    ) -> str:
        raw = json.dumps(
            {
                "command_type": command_type,
                "actor": actor_telegram_id,
                "target_type": target_type,
                "target_id": target_id,
                "payload": payload,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def _validate_idempotency_key(cls, idempotency_key: str) -> str:
        if not isinstance(idempotency_key, str) or not cls._IDEMPOTENCY_KEY_PATTERN.fullmatch(idempotency_key):
            raise WebCommandError("Idempotency key must be 8-160 safe characters")
        return idempotency_key

    @classmethod
    def _replay_or_reject(cls, session: Session, *, idempotency_key: str, request_hash: str) -> dict | None:
        idempotency_key = cls._validate_idempotency_key(idempotency_key)
        existing = session.execute(select(WebCommandAudit).where(WebCommandAudit.idempotency_key == idempotency_key)).scalar_one_or_none()
        if existing is None:
            return None
        if existing.request_hash != request_hash:
            raise WebCommandError("Idempotency key cannot be reused with a different command")
        replayed = dict(existing.response_json or {})
        replayed.pop("_meta", None)
        return replayed

    @classmethod
    def _record(cls, session: Session, *, idempotency_key: str, command_type: str, actor_user_id: int, target_type: str, target_id: int, request_hash: str, response: dict, status: str = "COMPLETED") -> None:
        idempotency_key = cls._validate_idempotency_key(idempotency_key)
        audit_response = dict(response)
        audit_response["_meta"] = {
            "correlation_id": idempotency_key,
            "request_hash": request_hash,
        }
        session.add(WebCommandAudit(
            idempotency_key=idempotency_key,
            command_type=command_type,
            actor_user_id=actor_user_id,
            target_type=target_type,
            target_id=target_id,
            request_hash=request_hash,
            status=status,
            response_json=audit_response,
        ))
        session.flush()

    def list_reviewable_batches(self, session: Session, *, actor_telegram_id: int) -> list[dict]:
        self._require_owner(session, actor_telegram_id)
        batches = session.execute(
            select(HistoricalImportBatch)
            .where(HistoricalImportBatch.status.in_(("DRY_RUN", "REVIEW_REQUIRED", "VALIDATED", "EVIDENCE_INGESTED")))
            .order_by(HistoricalImportBatch.created_at.desc())
            .limit(100)
        ).scalars().all()
        batch_ids = [batch.id for batch in batches]
        reviewed_signal_counts = {}
        if batch_ids:
            reviewed_signal_counts = dict(
                session.execute(
                    select(HistoricalSignalEvidence.batch_id, func.count(HistoricalSignal.id))
                    .join(HistoricalSignal, HistoricalSignal.evidence_id == HistoricalSignalEvidence.id)
                    .where(HistoricalSignalEvidence.batch_id.in_(batch_ids))
                    .group_by(HistoricalSignalEvidence.batch_id)
                ).all()
            )
        result = []
        for batch in batches:
            replay_signal_count = int(reviewed_signal_counts.get(batch.id, 0))
            replay_ready = batch.status == "EVIDENCE_INGESTED" and replay_signal_count > 0
            replay_block_reason = None
            if batch.status == "EVIDENCE_INGESTED" and not replay_ready:
                replay_block_reason = "HISTORICAL_REPLAY_NOT_READY"
            result.append({
                "id": batch.id,
                "ref": batch.batch_ref,
                "status": batch.status,
                "source_kind": batch.source_kind,
                "total_records": batch.total_records,
                "accepted_records": batch.accepted_records,
                "rejected_records": batch.rejected_records,
                "created_at": batch.created_at.isoformat() if batch.created_at else None,
                "owner_review": (batch.metadata_json or {}).get("owner_review"),
                "replay_ready": replay_ready,
                "replay_signal_count": replay_signal_count,
                "replay_block_reason": replay_block_reason,
            })
        return result

    @staticmethod
    def _batch_review_snapshot(session: Session, batch_id: int, *, lock: bool = False) -> dict:
        stmt = select(HistoricalImportBatch).where(HistoricalImportBatch.id == batch_id)
        batch = session.execute(stmt.with_for_update() if lock else stmt).scalar_one_or_none()
        if batch is None or batch.status not in {"DRY_RUN", "REVIEW_REQUIRED"}:
            raise WebCommandError("Batch no longer available for review")
        receipt_stmt = select(HistoricalForwardReceipt).where(
            HistoricalForwardReceipt.batch_id == batch_id,
        ).order_by(HistoricalForwardReceipt.id)
        receipts = session.execute(receipt_stmt.with_for_update() if lock else receipt_stmt).scalars().all()
        terms = {
            "id": batch.id, "ref": batch.batch_ref, "status": batch.status, "source_kind": batch.source_kind,
            "total_records": batch.total_records, "accepted_records": batch.accepted_records,
            "rejected_records": batch.rejected_records, "manifest_hash": batch.manifest_hash,
        }
        contents = [{
            "id": row.id, "status": row.validation_status, "content_hash": row.content_hash,
            "source_chat_id": row.source_chat_id, "source_message_id": row.source_message_id,
            "source_message_revision": row.source_message_revision,
            "source_origin_type": row.source_origin_type,
            "source_message_timestamp": row.source_message_timestamp.isoformat() if row.source_message_timestamp else None,
            "rejection_reason": row.rejection_reason, "raw_text": row.raw_text,
            "content_basis": (row.metadata_json or {}).get("historical_preview"),
        } for row in receipts]
        staged_ids = [row.id for row in receipts if row.validation_status == "STAGED"]
        digest = hashlib.sha256(json.dumps([terms, staged_ids, contents], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        # Visible projection only (the digest above still covers the stored
        # contents, so a snapshot already shown stays valid): a stored raw
        # exception text under ``error`` never reaches the owner preview.
        # Its Arabic classification (``error_ar``) is what is shown; a legacy
        # row that only has the raw text gets the generic Arabic line, and
        # the translated rejection reason beside it is unchanged.
        visible = []
        for item in contents:
            basis = item.get("content_basis")
            if isinstance(basis, dict) and "error" in basis:
                basis = {k: v for k, v in basis.items() if k != "error"}
                basis.setdefault("error_ar", "تعذّر استخراج قيم هذا السجل؛ السجل محفوظ للمراجعة.")
                item = {**item, "content_basis": basis}
            visible.append(item)
        contents = visible
        return {**terms, "contents": contents, "snapshot": digest, "receipt_ids": staged_ids,
                "can_approve": batch.accepted_records > 0 and len(staged_ids) == batch.accepted_records}

    def preview_batch_review(self, session: Session, *, actor_telegram_id: int, batch_id: int, page: int = 0) -> dict:
        self.require_active_owner(session, actor_telegram_id)
        batch = self._batch_review_snapshot(session, batch_id)
        page_size = 10
        contents = batch["contents"]
        page_count = max(1, (len(contents) + page_size - 1) // page_size)
        if not 0 <= page < page_count:
            raise WebCommandError("Batch content page no longer exists")
        batch["contents"] = contents[page * page_size:(page + 1) * page_size]
        return {"ok": True, "batch": {**batch, "page": page, "page_count": page_count}}

    def review_batch(self, session: Session, *, actor_telegram_id: int, batch_id: int, approved: bool, note: str | None, idempotency_key: str, reviewed_snapshot: str | None = None) -> dict:
        owner = self.require_active_owner(session, actor_telegram_id)
        request_hash = self._fingerprint(self.REVIEW, actor_telegram_id, "HISTORICAL_IMPORT_BATCH", batch_id, {"approved": approved, "note": note, "reviewed_snapshot": reviewed_snapshot})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        receipt_ids = None
        if approved:
            current = self._batch_review_snapshot(session, batch_id, lock=True)
            if not current["can_approve"] or current["snapshot"] != reviewed_snapshot:
                raise WebCommandError("Batch approval contents changed or could not be verified")
            receipt_ids = current["receipt_ids"]
        batch = HistoricalOwnerReviewService().review_batch(
            session,
            batch_id=batch_id,
            reviewer_user_id=owner.id,
            approved=approved,
            note=note,
            reviewed_receipt_ids=receipt_ids,
            reviewed_snapshot=reviewed_snapshot if approved else None,
        )
        # ``status`` stays the transport/proof key; ``status_label`` is the Arabic
        # display name from the one presenter, so the owner panel never prints
        # the raw batch state (VALIDATED/REJECTED/...) in its toast.
        response = {"ok": True, "batch_id": batch.id, "status": batch.status,
                    "status_label": status_label_ar(batch.status), "replayed": False}
        self._record(session, idempotency_key=idempotency_key, command_type=self.REVIEW, actor_user_id=owner.id, target_type="HISTORICAL_IMPORT_BATCH", target_id=batch_id, request_hash=request_hash, response=response)
        return response

    def ingest_evidence(self, session: Session, *, actor_telegram_id: int, batch_id: int, idempotency_key: str) -> dict:
        owner = self.require_active_owner(session, actor_telegram_id)
        request_hash = self._fingerprint(self.INGEST, actor_telegram_id, "HISTORICAL_IMPORT_BATCH", batch_id, {})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        ingested, skipped, deferred = HistoricalEvidenceIngestionService().ingest_reviewed_batch(
            session,
            batch_id=batch_id,
            reviewer_user_id=owner.id,
        )
        response = {"ok": True, "batch_id": batch_id, "ingested": ingested, "skipped": skipped, "deferred": deferred, "replayed": False}
        self._record(session, idempotency_key=idempotency_key, command_type=self.INGEST, actor_user_id=owner.id, target_type="HISTORICAL_IMPORT_BATCH", target_id=batch_id, request_hash=request_hash, response=response)
        return response

    def materialize_accepted_historical_draft(self, session: Session, *, actor_telegram_id: int, draft_id: int, idempotency_key: str) -> dict:
        """Owner-only G5 boundary; browser never supplies financial fields or replay inputs."""
        owner = self._require_owner(session, actor_telegram_id)
        request_hash = self._fingerprint(self.MATERIALIZE, actor_telegram_id, "HISTORICAL_RECOMMENDATION_DRAFT", draft_id, {})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
        try:
            signal = HistoricalSignalMaterializationService().materialize(session, draft_id=draft_id)
        except ValueError as exc:
            raise _wrap_command_error(exc) from exc
        response = {
            "ok": True,
            "draft_id": draft_id,
            "signal_id": signal.id,
            "public_ref": signal.public_ref,
            "status": signal.status,
            "replayed": False,
            "commercial_enabled": False,
        }
        self._record(session, idempotency_key=idempotency_key, command_type=self.MATERIALIZE, actor_user_id=owner.id, target_type="HISTORICAL_RECOMMENDATION_DRAFT", target_id=draft_id, request_hash=request_hash, response=response)
        return response

    def replay_historical_signal_from_binance(self, session: Session, *, actor_telegram_id: int, signal_id: int, start: datetime, end: datetime, interval: str, limit: int, idempotency_key: str) -> dict:
        owner = self._require_owner(session, actor_telegram_id)
        signal = session.get(HistoricalSignal, signal_id)
        if signal is None or signal.evidence is None or signal.evidence.batch is None or signal.evidence.batch.status != "EVIDENCE_INGESTED" or not signal.evidence.ownership_proof_ref:
            raise WebCommandError("Historical replay requires reviewed evidence")
        request_hash = self._fingerprint(self.REPLAY_BINANCE, actor_telegram_id, "HISTORICAL_SIGNAL", signal_id, {"start": start.isoformat(), "end": end.isoformat(), "interval": interval, "limit": limit})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        try:
            events = HistoricalMarketReplayService().replay_from_binance(session, signal_id=signal_id, start=start, replay_end=end, interval=interval, limit=limit)
        except Exception as exc:
            raise WebCommandError("Historical Binance replay failed without changes") from exc
        response = {"ok": True, "signal_id": signal_id, "event_count": len(events), "replayed": False, "commercial_enabled": False}
        self._record(session, idempotency_key=idempotency_key, command_type=self.REPLAY_BINANCE, actor_user_id=owner.id, target_type="HISTORICAL_SIGNAL", target_id=signal_id, request_hash=request_hash, response=response)
        return response

    def replay_reviewed_batch_from_binance(self, session: Session, *, actor_telegram_id: int, batch_id: int, idempotency_key: str) -> dict:
        """Replay all reviewed signals in one ingested batch using Core-derived windows.

        The Web client never supplies a signal identifier or timestamps.  A one-day
        1m window ending at the source decision timestamp is deliberately bounded
        by the provider's 1500-candle limit and is recorded in command audit.
        """
        owner = self._require_owner(session, actor_telegram_id)
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None or batch.status != "EVIDENCE_INGESTED":
            raise WebCommandError("Historical replay requires evidence ingested from this batch")
        HistoricalEvidenceIngestionService().ensure_replayable_signals(session, batch_id=batch_id)
        signals = session.execute(
            select(HistoricalSignal)
            .join(HistoricalSignalEvidence, HistoricalSignal.evidence_id == HistoricalSignalEvidence.id)
            .where(HistoricalSignalEvidence.batch_id == batch_id)
            .order_by(HistoricalSignal.id)
        ).scalars().all()
        if not signals:
            raise WebCommandError("Historical batch has no reviewed signals ready for replay")
        request_hash = self._fingerprint(self.REPLAY_BINANCE, actor_telegram_id, "HISTORICAL_IMPORT_BATCH", batch_id, {"window": "SOURCE_TIMESTAMP_MINUS_24H", "interval": "1m", "limit": 1500})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
        total_events = 0
        for signal in signals:
            end = signal.decision_timestamp
            start = end - timedelta(hours=24)
            try:
                total_events += len(HistoricalMarketReplayService().replay_from_binance(session, signal_id=signal.id, start=start, replay_end=end, interval="1m", limit=1500))
            except HistoricalMarketProviderError as exc:
                raise WebCommandError("Historical Binance source unavailable; replay made no changes") from exc
        response = {"ok": True, "batch_id": batch_id, "signal_ids": [signal.id for signal in signals], "event_count": total_events, "window": "SOURCE_TIMESTAMP_MINUS_24H", "commercial_enabled": False, "replayed": True}
        self._record(session, idempotency_key=idempotency_key, command_type=self.REPLAY_BINANCE, actor_user_id=owner.id, target_type="HISTORICAL_IMPORT_BATCH", target_id=batch_id, request_hash=request_hash, response=response)
        return response

    def retry_g6_historical_receipt(self, session: Session, *, actor_telegram_id: int, receipt_id: int, idempotency_key: str) -> dict:
        owner = self._require_owner(session, actor_telegram_id)
        receipt = session.get(HistoricalForwardReceipt, receipt_id)
        if receipt is None:
            raise WebCommandError("Historical receipt does not exist")
        request_hash = self._fingerprint("G6_HISTORICAL_REPLAY_RETRY", actor_telegram_id, "HISTORICAL_FORWARD_RECEIPT", receipt_id, {})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        try:
            result = HistoricalMarketReplayService().retry_g6(session, receipt_id=receipt_id)
        except ValueError as exc:
            raise _wrap_command_error(exc) from exc
        run = result["run"]
        response = {"ok": result["status"] != "FAILED", "receipt_id": receipt_id, "signal_id": run.signal_id, "materialization_id": run.materialization_id, "replay_run_id": run.id, "replay_run_ref": run.run_ref, "status": result["status"], "event_count": len(result.get("events") or []), "coverage_status": run.coverage_status, "coverage_ratio": run.coverage_ratio, "actual_start": run.actual_start.isoformat() if run.actual_start else None, "actual_end": run.actual_end.isoformat() if run.actual_end else None, "quality_status": run.quality_status, "ambiguity_status": run.ambiguity_status, "commercial_enabled": False}
        self._record(session, idempotency_key=idempotency_key, command_type="G6_HISTORICAL_REPLAY_RETRY", actor_user_id=owner.id, target_type="HISTORICAL_FORWARD_RECEIPT", target_id=receipt_id, request_hash=request_hash, response=response, status="FAILED" if result["status"] == "FAILED" else "COMPLETED")
        return response

    def replay_g6_historical_signal(self, session: Session, *, actor_telegram_id: int, signal_id: int, idempotency_key: str) -> dict:
        """Execute the G6 contract from a G5 materialized signal only.

        The Web caller supplies only identity and idempotency. The Core derives the
        historical window and all market parameters from the source signal.
        """
        owner = self._require_owner(session, actor_telegram_id)
        signal = session.get(HistoricalSignal, signal_id)
        materialization = session.execute(
            select(HistoricalSignalMaterialization)
            .where(HistoricalSignalMaterialization.signal_id == signal_id)
            .order_by(HistoricalSignalMaterialization.id)
        ).scalars().first()
        if signal is None or materialization is None:
            raise WebCommandError("G6 replay requires a G5 materialized HistoricalSignal")
        if signal.decision_timestamp is None or signal.decision_timestamp.tzinfo is None:
            raise WebCommandError("G6 replay requires a timezone-aware source decision timestamp")
        from datetime import timedelta
        start = signal.decision_timestamp
        end = signal.decision_timestamp + timedelta(hours=24)
        interval = "1m"
        limit = 1500
        request_hash = self._fingerprint(
            self.G6_REPLAY,
            actor_telegram_id,
            "HISTORICAL_SIGNAL",
            signal_id,
            {
                "materialization_id": materialization.id,
                "window": "SOURCE_TIMESTAMP_PLUS_24H",
                "interval": interval,
                "limit": limit,
            },
        )
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        try:
            result = HistoricalMarketReplayService().replay_g6(
                session,
                signal_id=signal_id,
                materialization_id=materialization.id,
                start=start,
                replay_end=end,
                interval=interval,
                limit=limit,
            )
        except ValueError as exc:
            raise _wrap_command_error(exc) from exc
        run = result["run"]
        response = {
            "ok": result["status"] != "FAILED",
            "signal_id": signal_id,
            "materialization_id": materialization.id,
            "replay_run_id": run.id,
            "replay_run_ref": run.run_ref,
            "status": result["status"],
            "event_count": len(result["events"]),
            "window": "SOURCE_TIMESTAMP_PLUS_24H",
            "replay_version": run.replay_version,
            "ambiguity_status": run.ambiguity_status,
            "quality_status": run.quality_status,
            "failure_reason": result.get("failure_reason"),
            "commercial_enabled": False,
        }
        self._record(
            session,
            idempotency_key=idempotency_key,
            command_type=self.G6_REPLAY,
            actor_user_id=owner.id,
            target_type="HISTORICAL_SIGNAL",
            target_id=signal_id,
            request_hash=request_hash,
            response=response,
            status="FAILED" if result["status"] == "FAILED" else "COMPLETED",
        )
        return response

    def _continuum_handoff_context(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        signal_id: int,
        consent_given: bool,
        idempotency_key: str,
        command_type: str,
    ):
        owner = self._require_owner(session, actor_telegram_id)
        signal = session.get(HistoricalSignal, signal_id)
        if signal is None or signal.evidence is None or signal.evidence.batch is None:
            raise WebCommandError("Continuum handoff requires a materialized historical signal")
        evidence = signal.evidence
        batch = evidence.batch
        materialization = session.execute(
            select(HistoricalSignalMaterialization)
            .where(HistoricalSignalMaterialization.signal_id == signal_id)
            .order_by(HistoricalSignalMaterialization.id)
        ).scalars().first()
        if materialization is None:
            raise WebCommandError("Continuum handoff requires accepted signal materialization")

        latest_replay = None
        market_evidence = getattr(signal, "market_evidence", None) or []
        if market_evidence:
            latest_replay = max(
                market_evidence,
                key=lambda item: getattr(item, "created_at", None) or datetime.min,
            ).replay_run
        replay_verified = bool(
            latest_replay
            and str(getattr(latest_replay, "status", "")).upper() in {"COMPLETED", "VERIFIED"}
            and str(getattr(latest_replay, "quality_status", "")).upper() in {"VERIFIED", "ACCEPTED", "PASSED"}
            and str(getattr(latest_replay, "ambiguity_status", "NONE")).upper() in {"NONE", "RESOLVED"}
        )
        evidence_metadata = evidence.metadata_json or {}
        facts = ContinuumHandoffFacts(
            parse_complete=True,
            source_trusted=bool(evidence.ownership_proof_ref)
            and str(batch.status).upper() in {"EVIDENCE_INGESTED", "REPLAYED", "VERIFIED"},
            replay_evidence_verified=replay_verified,
            lifecycle_status=str(
                evidence_metadata.get("continuum_lifecycle_status")
                or getattr(signal, "status", "")
            ).upper(),
            # Missing duplicate proof is unsafe. Core must explicitly establish
            # that no pending/live entity exists before a future handoff command.
            duplicate_exists=bool(evidence_metadata.get("continuum_duplicate_exists", True)),
            protection_policy=evidence_metadata.get("continuum_protection_policy"),
            consent_given=bool(consent_given),
            idempotency_key=idempotency_key,
            audit_ready=True,
        )
        request_hash = self._fingerprint(
            command_type,
            actor_telegram_id,
            "HISTORICAL_SIGNAL",
            signal_id,
            {
                "materialization_id": materialization.id,
                "consent_given": bool(consent_given),
                "replay_run_id": getattr(latest_replay, "id", None),
            },
        )
        return owner, signal, evidence, materialization, facts, request_hash

    @staticmethod
    def _continuum_trade_data(signal: HistoricalSignal, evidence_metadata: dict) -> dict:
        targets = []
        for target in signal.targets or []:
            if isinstance(target, dict):
                targets.append({
                    "price": target.get("price", target.get("value")),
                    "close_percent": target.get("close_percent", target.get("percentage", 0.0)),
                })
            else:
                targets.append({"price": target, "close_percent": 0.0})
        policy = evidence_metadata.get("continuum_protection_policy") or {}
        return {
            "asset": signal.asset,
            "side": signal.side,
            "market": signal.market or "Futures",
            **({} if signal.market else {"market_source": "ASSUMED"}),
            "entry": signal.entry,
            "stop_loss": signal.stop_loss,
            "targets": targets,
            "profit_stop_mode": policy.get("profit_stop_mode", "NONE"),
            "profit_stop_price": policy.get("profit_stop_price"),
            "profit_stop_trailing_value": policy.get("profit_stop_trailing_value"),
            "profit_stop_active": bool(policy.get("profit_stop_active", False)),
            "break_even_after_profit_pct": policy.get("break_even_after_profit_pct"),
            "break_even_buffer": policy.get("break_even_buffer", 0),
        }

    def assess_continuum_handoff(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        signal_id: int,
        consent_given: bool,
        idempotency_key: str,
    ) -> dict:
        """Persist a readiness decision only; it never creates a live entity."""
        owner, _signal, _evidence, materialization, facts, request_hash = self._continuum_handoff_context(
            session,
            actor_telegram_id=actor_telegram_id,
            signal_id=signal_id,
            consent_given=consent_given,
            idempotency_key=idempotency_key,
            command_type=self.CONTINUUM_HANDOFF_DECISION,
        )
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        decision = ContinuumHandoffGate().evaluate(facts)
        response = {
            "ok": True,
            "signal_id": signal_id,
            "materialization_id": materialization.id,
            "status": decision.status.value,
            "approved": decision.approved,
            "reason_codes": list(decision.reason_codes),
            "execution_allowed": False,
            "next_step": "EXPLICIT_PENDING_TRACKING_COMMAND_REQUIRED" if decision.approved else "REMEDIATE_BLOCK_REASONS",
            "replayed": False,
        }
        self._record(
            session,
            idempotency_key=idempotency_key,
            command_type=self.CONTINUUM_HANDOFF_DECISION,
            actor_user_id=owner.id,
            target_type="HISTORICAL_SIGNAL",
            target_id=signal_id,
            request_hash=request_hash,
            response=response,
            status=decision.status.value,
        )
        return response

    async def execute_continuum_handoff(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        signal_id: int,
        consent_given: bool,
        idempotency_key: str,
        creation_service,
    ) -> dict:
        """Create pending tracking only after a fresh, explicit gate approval.

        This reuses CreationService's existing forwarding path. It deliberately
        requests PENDING_ACTIVATION, never ACTIVATED, and never subscribes to a
        market stream directly.
        """
        owner, signal, evidence, materialization, facts, request_hash = self._continuum_handoff_context(
            session,
            actor_telegram_id=actor_telegram_id,
            signal_id=signal_id,
            consent_given=consent_given,
            idempotency_key=idempotency_key,
            command_type=self.CONTINUUM_HANDOFF_EXECUTE,
        )
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        decision = ContinuumHandoffGate().evaluate(facts)
        if not decision.approved:
            response = {
                "ok": True,
                "signal_id": signal_id,
                "materialization_id": materialization.id,
                "status": decision.status.value,
                "approved": False,
                "reason_codes": list(decision.reason_codes),
                "execution_allowed": False,
                "replayed": False,
            }
            self._record(
                session,
                idempotency_key=idempotency_key,
                command_type=self.CONTINUUM_HANDOFF_EXECUTE,
                actor_user_id=owner.id,
                target_type="HISTORICAL_SIGNAL",
                target_id=signal_id,
                request_hash=request_hash,
                response=response,
                status=decision.status.value,
            )
            return response
        if creation_service is None:
            raise WebCommandError("Continuum pending tracking service unavailable")

        evidence_metadata = evidence.metadata_json or {}
        channel_info = None
        if evidence.telegram_channel_id:
            channel_info = {
                "id": evidence.telegram_channel_id,
                "title": evidence_metadata.get("source_title"),
            }
        result = await creation_service.create_trade_from_forwarding_async(
            user_id=str(actor_telegram_id),
            trade_data=self._continuum_trade_data(signal, evidence_metadata),
            original_text=evidence.raw_text,
            db_session=session,
            status_to_set="PENDING_ACTIVATION",
            original_published_at=evidence.message_timestamp,
            channel_info=channel_info,
            source_type="CONTINUUM_HANDOFF",
        )
        if not result.get("success"):
            raise WebCommandError(result.get("error") or "Continuum pending tracking failed")
        evidence.metadata_json = {
            **evidence_metadata,
            "continuum_duplicate_exists": True,
            "continuum_handoff_trade_id": result.get("trade_id"),
            "continuum_handoff_status": "PENDING_ACTIVATION",
        }
        session.flush()
        response = {
            "ok": True,
            "signal_id": signal_id,
            "materialization_id": materialization.id,
            "trade_id": result.get("trade_id"),
            "public_ref": result.get("public_ref"),
            "status": "PENDING_ACTIVATION",
            "approved": True,
            "execution_allowed": False,
            "live_activation": False,
            "replayed": False,
        }
        self._record(
            session,
            idempotency_key=idempotency_key,
            command_type=self.CONTINUUM_HANDOFF_EXECUTE,
            actor_user_id=owner.id,
            target_type="HISTORICAL_SIGNAL",
            target_id=signal_id,
            request_hash=request_hash,
            response=response,
        )
        return response

    async def activate_continuum_user_trade(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        idempotency_key: str,
        lifecycle_service,
        price_service,
    ) -> dict:
        """Explicitly activate a Continuum pending trade at a Core price only."""
        actor = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if actor is None or not actor.is_active:
            raise WebCommandError("Active trader authorization required")
        normalized_ref = public_ref.strip()
        if not normalized_ref:
            raise WebCommandError("Continuum UserTrade public reference is required")
        trade = session.query(UserTrade).filter(
            UserTrade.user_id == actor.id,
            UserTrade.public_ref == normalized_ref,
        ).with_for_update().first()
        if trade is None:
            raise WebCommandError("Continuum UserTrade was not found")
        request_hash = self._fingerprint(
            self.CONTINUUM_ACTIVATE_USER_TRADE,
            actor_telegram_id,
            "USER_TRADE",
            trade.id,
            {"public_ref": normalized_ref, "source_type": "CONTINUUM_HANDOFF"},
        )
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            return existing
        if str(getattr(trade, "source_type", "")).upper() != "CONTINUUM_HANDOFF":
            raise WebCommandError("Only a Continuum pending UserTrade can be activated by this command")
        if trade.status == UserTradeStatusEnum.ACTIVATED:
            raise WebCommandError("Continuum UserTrade is already activated")
        if trade.status in (UserTradeStatusEnum.CLOSED, UserTradeStatusEnum.CANCELLED):
            raise WebCommandError("Continuum UserTrade is terminal")
        if trade.status not in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST):
            raise WebCommandError("Continuum UserTrade is not pending activation")
        if lifecycle_service is None or price_service is None:
            raise WebCommandError("Continuum activation services unavailable")
        live_price = await price_service.get_cached_price(trade.asset, user_trade_market(trade), force_refresh=True, allow_coingecko=False)
        if not isinstance(live_price, (int, float)) or live_price <= 0:
            raise WebCommandError("Trusted market price is unavailable; UserTrade was not changed")
        try:
            activated_trade = await lifecycle_service.activate_pending_user_trade_async(
                str(actor_telegram_id),
                trade.id,
                Decimal(str(live_price)),
                session,
            )
        except ValueError as exc:
            raise _wrap_command_error(exc) from exc
        if activated_trade is None:
            raise WebCommandError("Continuum UserTrade activation failed")
        response = {
            "ok": True,
            "entity_type": "USER_TRADE",
            "public_ref": activated_trade.public_ref,
            "status": getattr(activated_trade.status, "value", str(activated_trade.status)),
            "activation_price": float(live_price),
            "live_activation": True,
            "replayed": False,
        }
        self._record(
            session,
            idempotency_key=idempotency_key,
            command_type=self.CONTINUUM_ACTIVATE_USER_TRADE,
            actor_user_id=actor.id,
            target_type="USER_TRADE",
            target_id=trade.id,
            request_hash=request_hash,
            response=response,
        )
        return response

    async def _run_owned_trade_command(self, session, *, actor_telegram_id, public_ref, idempotency_key, command_type,
                                       payload, apply, prepare=None):
        key = self._validate_idempotency_key(idempotency_key)
        actor = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if actor is None or not actor.is_active:
            raise WebCommandError("Active trader authorization required")
        ref = public_ref.strip()
        if not ref:
            raise WebCommandError("UserTrade public reference is required")
        actor_id = actor.id
        owned = owned_personal_scalar_user_trade(actor_id, ref)
        trade_id = session.scalar(owned.with_only_columns(UserTrade.id))
        if trade_id is None:
            raise WebCommandError("UserTrade was not found")
        fingerprint = self._fingerprint(command_type, actor_telegram_id, "USER_TRADE", trade_id, {"public_ref": ref, **payload})
        lookup = select(WebCommandAudit).where(WebCommandAudit.idempotency_key == key)
        existing = session.scalar(lookup)
        if existing is None:
            try:
                # Flush under a savepoint so a unique-key race cannot roll back an outer
                # unit of work. The sole successful inserter owns the one execution.
                with session.begin_nested():
                    self._record(session, idempotency_key=key, command_type=command_type, actor_user_id=actor_id,
                        target_type="USER_TRADE", target_id=trade_id, request_hash=fingerprint, response={}, status="PENDING")
            except IntegrityError:
                existing = session.scalar(lookup)
                if existing is None:
                    raise
        if existing is not None:
            if (existing.request_hash != fingerprint or existing.actor_user_id != actor_id
                    or existing.target_type != "USER_TRADE" or existing.target_id != trade_id or existing.command_type != command_type):
                raise WebTradeAttemptConflict("Idempotency key cannot be reused with a different command")
            recorded = dict(existing.response_json or {})
            recorded.pop("_meta", None)
            if existing.status == "COMPLETED":
                return recorded
            if existing.status == "REFUSED":
                raise WebTradeAttemptRefused(recorded.get("message", "Command rejected"))
            raise WebTradeAttemptUnconfirmed("No committed outcome for this attempt")

        # Boundary 1: the reservation survives a crash. A retry can read it but
        # never acquire the right to execute it, even if we did not start applying.
        session.commit()
        after_commit = []
        refusal = None
        try:
            prepared = await prepare(actor_id, trade_id) if prepare is not None else None
            audit = session.scalar(lookup.with_for_update().execution_options(populate_existing=True))
            if audit is None or audit.status != "PENDING" or audit.request_hash != fingerprint:
                raise RuntimeError("Missing or changed trade command reservation")
            try:
                # A named business refusal rolls back the entire mutation block
                # before we store its outcome. Infrastructure errors remain pending.
                with session.begin_nested():
                    if not session.scalar(select(User.is_active).where(User.id == actor_id)):
                        raise WebCommandError("Active trader authorization required")
                    trade = session.scalar(owned.where(UserTrade.id == trade_id).with_for_update().execution_options(populate_existing=True))
                    if trade is None:
                        raise WebCommandError("UserTrade was not found")
                    response = await apply(trade, after_commit, prepared)
            except (WebCommandError, UserTradeManagementRejected) as exc:
                public_error = _wrap_command_error(exc) if isinstance(exc, UserTradeManagementRejected) else exc
                refusal = WebTradeAttemptRefused(str(public_error))
                response = {"ok": False, "reason": "COMMAND_REFUSED", "message": str(refusal)}
            audit.status = "REFUSED" if refusal is not None else "COMPLETED"
            audit.response_json = {**response, "_meta": audit.response_json["_meta"]}
            # Boundary 2: lifecycle row, lifecycle event and terminal receipt
            # are committed by this one transaction, before any side effects.
            session.commit()
        except BaseException:
            session.rollback()
            raise
        if refusal is not None:
            raise refusal
        for dispatch in after_commit:
            try:
                await dispatch()
            except Exception as exc:
                logger.warning("UserTrade post-commit dispatch failed (%s)", type(exc).__name__)
        return response

    @staticmethod
    def _owned_trade_stored_price(price):
        value = Decimal(str(price))
        if not value.is_finite() or not 0 < value < Decimal("1e12"):
            raise WebCommandError("Price cannot be stored at the trade price precision")
        stored = value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        if not 0 < stored < Decimal("1e12"):
            raise WebCommandError("Price cannot be stored at the trade price precision")
        return stored

    @staticmethod
    def _owned_entry_review_term(value: Decimal) -> str:
        # Decimal.normalize() can drop significant digits via the ambient
        # context. Keep terms exact, including inputs Core will refuse.
        if not value.is_finite() or abs(value.adjusted()) > 100:
            return str(value)
        if value.is_zero():
            return "0"
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text

    @staticmethod
    def _owned_trade_flush_receipt(session, trade, *fields):
        session.flush()
        session.refresh(trade, attribute_names=list(fields))

    async def close_user_trade(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        idempotency_key: str,
        lifecycle_service,
        price_service,
    ) -> dict:
        async def apply(trade, after_commit, _prepared):
            if trade.status == UserTradeStatusEnum.CLOSED:
                raise WebCommandError("UserTrade is already closed")
            if trade.status == UserTradeStatusEnum.CANCELLED:
                raise WebCommandError("UserTrade is already cancelled")
            if trade.status != UserTradeStatusEnum.ACTIVATED:
                raise WebCommandError("Pending UserTrade must be cancelled without a market price")
            live_price = await price_service.get_cached_price(trade.asset, user_trade_market(trade), force_refresh=True, allow_coingecko=False)
            if not isinstance(live_price, (int, float)) or not math.isfinite(live_price) or live_price <= 0:
                raise WebCommandError("Trusted market price is unavailable; UserTrade was not changed")
            closed_trade = await lifecycle_service.close_user_trade_async(
                str(actor_telegram_id),
                trade.id,
                self._owned_trade_stored_price(live_price),
                session, after_commit=after_commit,
            )
            self._owned_trade_flush_receipt(session, closed_trade, "status", "close_price")
            response = {
                "ok": True,
                "entity_type": "USER_TRADE",
                "public_ref": closed_trade.public_ref,
                "status": getattr(closed_trade.status, "value", str(closed_trade.status)),
                "close_price": float(closed_trade.close_price),
                "replayed": False,
            }
            return response

        return await self._run_owned_trade_command(session, actor_telegram_id=actor_telegram_id,
            public_ref=public_ref, idempotency_key=idempotency_key, command_type=self.CLOSE_USER_TRADE,
            payload={}, apply=apply)

    async def cancel_pending_user_trade(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        idempotency_key: str,
        lifecycle_service,
    ) -> dict:
        async def apply(trade, after_commit, _prepared):
            if trade.status == UserTradeStatusEnum.CANCELLED:
                raise WebCommandError("UserTrade is already cancelled")
            if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
                raise WebCommandError("Only a pending UserTrade can be cancelled")
            cancelled_trade = await lifecycle_service.cancel_pending_user_trade_async(
                str(actor_telegram_id), trade.id, session, after_commit=after_commit,
            )
            self._owned_trade_flush_receipt(session, cancelled_trade, "status", "close_price", "pnl_percentage")
            if cancelled_trade.close_price is not None or cancelled_trade.pnl_percentage is not None:
                raise RuntimeError("Pending cancellation did not store a no-fill result")
            response = {
                "ok": True,
                "entity_type": "USER_TRADE",
                "public_ref": cancelled_trade.public_ref,
                "status": getattr(cancelled_trade.status, "value", str(cancelled_trade.status)),
                "close_price": None,
                "pnl_percentage": None,
                "replayed": False,
            }
            return response

        return await self._run_owned_trade_command(session, actor_telegram_id=actor_telegram_id,
            public_ref=public_ref, idempotency_key=idempotency_key, command_type=self.CANCEL_USER_TRADE,
            payload={}, apply=apply)

    async def partial_close_user_trade(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        close_percent: Decimal,
        idempotency_key: str,
        lifecycle_service,
        price_service,
    ) -> dict:
        requested_percent = Decimal(str(close_percent))
        async def apply(trade, after_commit, _prepared):
            if not requested_percent.is_finite() or requested_percent <= 0:
                raise WebCommandError("Partial close percentage must be a positive finite value")
            if trade.status == UserTradeStatusEnum.CLOSED:
                raise WebCommandError("UserTrade is already closed")
            if trade.status == UserTradeStatusEnum.CANCELLED:
                raise WebCommandError("UserTrade is already cancelled")
            if trade.status != UserTradeStatusEnum.ACTIVATED:
                raise WebCommandError("Only an activated UserTrade can be partially closed at a market price")
            remaining_percent = Decimal(str(trade.open_size_percent))
            if requested_percent >= remaining_percent:
                raise WebCommandError("Partial close percentage must be less than the remaining open size; use full close")
            effective_percent = requested_percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if effective_percent != requested_percent:
                raise WebCommandError("Reviewed partial close percentage exceeds stored precision")
            if not 0 < effective_percent < remaining_percent:
                raise WebCommandError("Partial close does not change a storable portion below the remaining size")
            live_price = await price_service.get_cached_price(trade.asset, user_trade_market(trade), force_refresh=True, allow_coingecko=False)
            if not isinstance(live_price, (int, float)) or not math.isfinite(live_price) or live_price <= 0:
                raise WebCommandError("Trusted market price is unavailable; UserTrade was not changed")
            stored_price = self._owned_trade_stored_price(live_price)
            updated_trade = await lifecycle_service.partial_close_user_trade_async(
                str(actor_telegram_id),
                trade.id,
                effective_percent,
                stored_price,
                session, after_commit=after_commit,
            )
            self._owned_trade_flush_receipt(session, updated_trade, "status", "open_size_percent")
            actual_percent = remaining_percent - updated_trade.open_size_percent
            if actual_percent != effective_percent:
                raise RuntimeError("Stored partial close does not match its event")
            response = {
                "ok": True,
                "entity_type": "USER_TRADE",
                "public_ref": updated_trade.public_ref,
                "status": getattr(updated_trade.status, "value", str(updated_trade.status)),
                "closed_percent": float(actual_percent),
                "remaining_open_size_percent": float(updated_trade.open_size_percent),
                "partial_close_price": float(stored_price),
                "replayed": False,
            }
            return response

        return await self._run_owned_trade_command(session, actor_telegram_id=actor_telegram_id,
            public_ref=public_ref, idempotency_key=idempotency_key, command_type=self.PARTIAL_CLOSE_USER_TRADE,
            payload={"close_percent": str(requested_percent)}, apply=apply)

    async def move_user_trade_stop_to_breakeven(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        idempotency_key: str,
        lifecycle_service,
    ) -> dict:
        async def prepare(actor_id, trade_id):
            snapshot = getattr(lifecycle_service, "snapshot_breakeven_price_async", None)
            if snapshot is None:
                return None
            identity = lifecycle_service.user_trade_be_identity(session, UserTrade.user_id == actor_id, UserTrade.id == trade_id)
            return await snapshot(identity)

        async def apply(trade, after_commit, be_snapshot):
            if trade.status == UserTradeStatusEnum.CLOSED:
                raise WebCommandError("UserTrade is already closed")
            if trade.status == UserTradeStatusEnum.CANCELLED:
                raise WebCommandError("UserTrade is already cancelled")
            if trade.status != UserTradeStatusEnum.ACTIVATED:
                raise WebCommandError("Only an activated UserTrade can move its stop to breakeven")
            try:
                snapshot_kw = {"be_price_snapshot": be_snapshot} if be_snapshot is not None else {}
                updated_trade = await lifecycle_service.move_user_trade_stop_to_breakeven_async(
                    str(actor_telegram_id), trade.id, session, after_commit=after_commit, **snapshot_kw,
                )
            except ValueError as exc:
                # Only the BE price guard's two static refusals are surfaced; any other ValueError keeps propagating.
                if str(exc) in _BE_GUARD_REFUSALS:
                    raise WebCommandError(str(exc)) from exc
                raise
            self._owned_trade_flush_receipt(session, updated_trade, "status", "stop_loss")
            response = {
                "ok": True,
                "entity_type": "USER_TRADE",
                "public_ref": updated_trade.public_ref,
                "status": getattr(updated_trade.status, "value", str(updated_trade.status)),
                "stop_loss": float(updated_trade.stop_loss),
                "replayed": False,
            }
            return response

        return await self._run_owned_trade_command(session, actor_telegram_id=actor_telegram_id,
            public_ref=public_ref, idempotency_key=idempotency_key, command_type=self.MOVE_USER_TRADE_STOP_TO_BREAKEVEN,
            payload={}, apply=apply, prepare=prepare)

    async def update_pending_user_trade_entry(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        public_ref: str,
        entry: Decimal,
        idempotency_key: str,
        lifecycle_service,
    ) -> dict:
        requested_entry = Decimal(str(entry))
        async def apply(trade, after_commit, _prepared):
            if not requested_entry.is_finite() or requested_entry <= 0:
                raise WebCommandError("UserTrade entry must be a positive finite value")
            if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
                raise WebCommandError("Only a non-activated UserTrade entry can be amended")
            previous_entry = trade.entry
            stored_entry = self._owned_trade_stored_price(requested_entry)
            if stored_entry != requested_entry:
                raise WebCommandError("Reviewed pending entry exceeds stored precision")
            if previous_entry == stored_entry:
                raise WebCommandError("Pending entry does not change at the stored price precision")
            updated_trade = await lifecycle_service.update_pending_user_trade_entry_async(
                str(actor_telegram_id), trade.id, stored_entry, session, after_commit=after_commit,
            )
            self._owned_trade_flush_receipt(session, updated_trade, "status", "entry")
            if updated_trade.entry == previous_entry or updated_trade.entry != stored_entry:
                raise RuntimeError("Stored pending entry does not match its event")
            response = {
                "ok": True,
                "entity_type": "USER_TRADE",
                "public_ref": updated_trade.public_ref,
                "status": getattr(updated_trade.status, "value", str(updated_trade.status)),
                "entry": float(updated_trade.entry),
                "replayed": False,
            }
            return response

        return await self._run_owned_trade_command(session, actor_telegram_id=actor_telegram_id,
            public_ref=public_ref, idempotency_key=idempotency_key, command_type=self.UPDATE_PENDING_USER_TRADE_ENTRY,
            payload={"entry": self._owned_entry_review_term(requested_entry)}, apply=apply)

    def recommendation_attempt(self, session: Session, *, actor_telegram_id: int, attempt_ref: str) -> dict:
        actor = self.require_analyst(session, actor_telegram_id)
        if not re.fullmatch(r"preview-v1-[a-f0-9]{64}", attempt_ref):
            raise WebCommandError("Invalid recommendation attempt reference")

        def completed():
            return session.execute(select(WebCommandAudit).where(
                WebCommandAudit.actor_user_id == actor.id,
                WebCommandAudit.command_type == self.CREATE_ANALYST_RECOMMENDATION,
                WebCommandAudit.idempotency_key == attempt_ref,
            )).scalar_one_or_none()

        audit = completed()
        if audit is None and session.get_bind().dialect.name == "postgresql":
            lock = int.from_bytes(hashlib.sha256(attempt_ref.encode()).digest()[:8], "big", signed=True)
            if not session.scalar(select(func.pg_try_advisory_xact_lock(lock))):
                return {"ok": True, "state": "IN_PROGRESS"}
            audit = completed()
        if audit is None:
            return {"ok": True, "state": "NOT_RECORDED"}
        response = dict(audit.response_json or {})
        response.pop("_meta", None)
        return {"ok": True, "state": "SAVED", "confirmation": response}

    async def confirm_analyst_recommendation(
        self,
        session: Session,
        *,
        actor_telegram_id: int,
        idempotency_key: str,
        creation_service,
        recommendation: dict,
        reviewed_market_entry: str | None = None,
        preview_token: str | None = None,
        creation_surface: str = "web",
        telegram_plan_review: dict | None = None,
    ) -> dict:
        """Persist a signed preview issuance once, even across request retries."""
        if creation_surface not in ("web", "telegram"):
            raise WebCommandError("Unsupported analyst confirmation surface.")
        actor = self.require_analyst(session, actor_telegram_id)
        from capitalguard.domain.preview_binding import (
            PreviewBindingError, exact_price_delta, market_outside_review_message, market_review_terms, price_in_market_review_band,
            verify_recommendation_preview,
        )
        from capitalguard.config import settings as _settings

        is_market = str(recommendation["order_type"]).strip().upper() == "MARKET"
        if not preview_token:
            raise WebCommandError("A fresh recommendation preview is required. Nothing was saved.")
        if str(recommendation["order_type"]).strip().upper() == "MARKET" and (
            not isinstance(reviewed_market_entry, str) or not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,24})?", reviewed_market_entry)
        ):
            raise WebMarketReviewChanged('Review the venue entry and targets again before confirming. Nothing was saved.')
        if recommendation.get('market_entry_band') is not None:
            raise WebCommandError('حدود MARKET اليدوية أُلغيت. اطلب معاينة من النموذج الجديد؛ لم تُحفظ توصية.')
        if is_market and recommendation.get('entry') != 0:
            raise WebCommandError('لا تكتب سعر دخول لأمر MARKET؛ استخدم LIMIT لسعر مكتوب.')
        if not is_market and (reviewed_market_entry is not None or recommendation.get('market_slippage_pct') is not None):
            raise WebCommandError("Unexpected venue review for this order type. Nothing was saved.")
        signing_key = _settings.API_KEY or _settings.TELEGRAM_BOT_TOKEN
        try:
            proof = verify_recommendation_preview(signing_key, preview_token, actor_telegram_id,
                                                  recommendation, reviewed_market_entry)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise WebCommandError("Preview binding invalid: re-preview the exact values before confirming. Nothing was saved.") from exc
        idempotency_key = proof.attempt_ref

        normalized_channels = sorted({int(channel_id) for channel_id in recommendation.get("target_channel_ids", set())})
        if not normalized_channels:
            paper_mode = (str(recommendation['order_type']).strip().upper() == 'BREAKOUT'
                          and getattr(creation_service, 'native_spot_sequence_only', False) is True)
            if not paper_mode:
                raise WebCommandError('❌ لم يتم اختيار أي قنوات. لم تُحفظ توصية.')
        fingerprint_payload = {
            "asset": str(recommendation["asset"]).strip().upper(),
            "side": str(recommendation["side"]).upper(),
            "market": str(recommendation.get("market", "Futures")),
            "order_type": str(recommendation["order_type"]).upper(),
            "entry": str(recommendation["entry"]),
            "stop_loss": str(recommendation["stop_loss"]),
            "targets": [
                {"price": str(target["price"]), "close_percent": target.get("close_percent", 0.0)}
                for target in recommendation["targets"]
            ],
            "notes": recommendation.get("notes"),
            "leverage_x": recommendation.get("leverage_x"),
            "reviewed_market_entry": reviewed_market_entry if preview_token else None,
            "target_channel_ids": normalized_channels,
        }
        request_hash = self._fingerprint(self.CREATE_ANALYST_RECOMMENDATION, actor_telegram_id,
                                         "RECOMMENDATION_CREATE", 0, {"reviewed_content": proof.content_hash})
        existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
        if existing is not None:
            if is_market:
                raise WebMarketPreviewAlreadyUsed("This MARKET preview was already used. Read the prior outcome; nothing was saved again.")
            return existing
        try:
            proof.require_current()
        except PreviewBindingError as exc:
            raise WebCommandError("Preview binding invalid: re-preview the exact values before confirming. Nothing was saved.") from exc

        if session.get_bind().dialect.name == "postgresql":
            # Do not block the async Web worker while a concurrent confirmation
            # may be awaiting the same venue. The unique audit ID is still the
            # write invariant; the nonblocking lock gives a truthful retry state.
            preview_lock = int.from_bytes(hashlib.sha256(idempotency_key.encode()).digest()[:8], "big", signed=True)
            if not session.scalar(select(func.pg_try_advisory_xact_lock(preview_lock))):
                raise WebConfirmationPending("Confirmation is already in progress. Retry the same preview.")
            existing = self._replay_or_reject(session, idempotency_key=idempotency_key, request_hash=request_hash)
            if existing is not None:
                if is_market:
                    raise WebMarketPreviewAlreadyUsed("This MARKET preview was already used. Read the prior outcome; nothing was saved again.")
                return existing

        if creation_surface == "web":
            from capitalguard.application.services.market_data_service import (
                CURRENT_RECOMMENDATION_VENUE, require_recommendation_venue_symbol,
            )
            require_recommendation_venue_symbol(getattr(creation_service, 'market_data_service', None),
                                                venue=CURRENT_RECOMMENDATION_VENUE,
                                                asset=fingerprint_payload['asset'], market=fingerprint_payload['market'])

        source_draft = None
        draft_ref = recommendation.get('source_draft_ref')
        if draft_ref is not None:
            if creation_surface != 'telegram' or not isinstance(draft_ref, str) or not re.fullmatch(r'tv-draft-[a-f0-9]{64}', draft_ref):
                raise WebCommandError('Invalid recommendation draft context.')
            from capitalguard.application.services.tradingview_intake import TradingViewDraftError, claim_reviewed_draft
            try:
                source_draft = claim_reviewed_draft(session, actor.id, draft_ref)
            except TradingViewDraftError as exc:
                raise WebCommandError(str(exc)) from exc

        canonical = {
            "asset": fingerprint_payload["asset"],
            "direction": fingerprint_payload["side"],
            "market": fingerprint_payload["market"],
            "entry": fingerprint_payload["entry"],
            "stop_loss": fingerprint_payload["stop_loss"],
            "targets": [item["price"] for item in fingerprint_payload["targets"]],
        }
        venue_market_quote = None
        market_confirmation_quote = None
        market_confirmation = None
        if fingerprint_payload['order_type'] == 'MARKET':
            from capitalguard.application.services.price_service import PriceService
            from capitalguard.application.services.web_venue_quote import allowed_venue_quote_sources, resolve_web_venue_quote
            from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
            symbol = PriceService()._normalize_symbol(canonical['asset'])
            market = {'SPOT': 'Spot', 'FUTURES': 'Futures'}.get(canonical['market'].strip().upper())
            if market not in ('Spot', 'Futures'):
                raise WebCommandError('Invalid MARKET venue.')
            signed_observation = proof.market_observation
            reviewed_entry = Decimal(reviewed_market_entry)
            try:
                pct, lower, upper, _ = market_review_terms(recommendation.get('market_slippage_pct'), reviewed_entry,
                    recommendation['side'], Decimal(str(recommendation['stop_loss'])),
                    [Decimal(str(target['price'])) for target in recommendation['targets']])
                if signed_observation['band'] != {'min': format(lower, 'f'), 'max': format(upper, 'f')}:
                    raise PreviewBindingError('signed band')
                original_stamp = datetime.fromisoformat(signed_observation['observed_at'])
                permitted_sources = allowed_venue_quote_sources(market)
                if signed_observation['source'] not in permitted_sources or original_stamp.utcoffset() is None:
                    raise PreviewBindingError('signed venue observation')
                venue_market_quote = CardObservedQuote(symbol, market, signed_observation['source'], reviewed_entry, original_stamp)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise WebCommandError('A valid signed MARKET preview and entry band are required. Nothing was saved.') from exc
            market_confirmation_quote, remaining = await resolve_web_venue_quote(
                getattr(creation_service, 'price_service', None), getattr(creation_service, 'alert_service', None),
                symbol, market, cached_only=False)
            if not remaining:
                raise WebMarketReviewChanged('لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة؛ لم تُنشأ توصية.')
            if not price_in_market_review_band(market_confirmation_quote.price, lower, upper):
                raise WebMarketReviewChanged(market_outside_review_message(reviewed_entry, market_confirmation_quote.price, pct))
            market_confirmation = {
                'reviewed_entry': reviewed_market_entry,
                'venue_price': format(market_confirmation_quote.price, 'f'),
                'delta_from_reviewed_entry': exact_price_delta(market_confirmation_quote.price, reviewed_entry),
                'venue_observed_at': market_confirmation_quote.observed_at.isoformat(),
                'market_slippage_pct': pct,
            }
            canonical.update(asset=symbol, market=market, entry=str(market_confirmation_quote.price))
            # A wire entry still identifies an old client's request, but never supplies entry evidence.
            recommendation = {**recommendation, 'market': market, 'entry': Decimal('0')}

        decision = OperationalDecisionService().prepare_recommendation(
            canonical,
            actor_ref=str(actor.telegram_user_id),
            command_id=idempotency_key,
            evidence={
                "source_ref": f"{creation_surface}:analyst-recommendation:{idempotency_key}",
                "correlation_id": idempotency_key,
                "causation_id": str(actor.id),
            },
        )
        admission = OperationalAdmissionService().admit_recommendation(
            decision,
            actor_ref=str(actor.telegram_user_id),
            command_id=idempotency_key,
        )
        OperationalAdmissionService.validate_admission_payload(admission.payload)

        # One savepoint for the whole confirmation write: if creation,
        # hydration, draft consumption or the audit record fails after rows
        # were flushed, the shadow recommendation, its event and its outbox
        # deliveries roll back together. A caller that converts the error
        # and returns normally (the Telegram review handler) can therefore
        # never commit orphan rows that no activation was scheduled for.
        with session.begin_nested():
            rec, report = await creation_service.create_and_publish_recommendation_async(
                user_id=str(actor_telegram_id),
                db_session=session,
                _review_proof=proof,
                **({"_web_venue_market_quote": venue_market_quote, "_web_market_confirmation_quote": market_confirmation_quote}
                   if venue_market_quote is not None else {}),
                **({"_telegram_plan_review": telegram_plan_review} if creation_surface == 'telegram' and telegram_plan_review is not None else {}),
                **recommendation,
            )
            if rec is None:
                raise WebCommandError("Recommendation was not created")
            if source_draft is not None:
                from capitalguard.application.services.tradingview_intake import mark_draft_consumed
                mark_draft_consumed(source_draft, rec.id)
            response = {
                "ok": True,
                "entity_type": "RECOMMENDATION",
                "public_ref": rec.public_ref,
                **({"market_confirmation": market_confirmation} if market_confirmation is not None else {}),
                "publication": {
                    "state": "QUEUED" if normalized_channels else "SAVED",
                    "queued_delivery_count": len(normalized_channels),
                },
                "decision": {
                    "status": decision.status,
                    "target": decision.target.value,
                    "decision_fingerprint": decision.decision_fingerprint,
                    "trace_id": decision.trace.trace_id,
                    "admission_status": admission.status.value,
                },
                "replayed": False,
            }
            self._record(
                session,
                idempotency_key=idempotency_key,
                command_type=self.CREATE_ANALYST_RECOMMENDATION,
                actor_user_id=actor.id,
                target_type="RECOMMENDATION",
                target_id=rec.id,
                request_hash=request_hash,
                response=response,
            )
        # P1: the row is saved as a shadow; activate it (flip, trigger index,
        # symbol feed) once this unit of work commits. Scheduled only after
        # the savepoint released, so a rolled-back confirmation arms nothing.
        creation_service.schedule_activation_after_commit(
            session, rec.id, actor.id, set(recommendation.get("target_channel_ids") or ()) or None
        )
        return response
