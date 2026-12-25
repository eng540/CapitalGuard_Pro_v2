from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import HistoricalContentInterpretation, HistoricalFinancialCandidate, HistoricalForwardReceipt, HistoricalImportBatch, HistoricalMessageRevision, HistoricalRecommendationDraft, HistoricalSignal, HistoricalSignalEvent, HistoricalReplayRun, HistoricalSignalEvidence, WebCommandAudit
from capitalguard.application.services.financial_consistency_service import FinancialConsistencyService
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.application.services.historical_web_intake_identity import historical_web_intake_identity
from capitalguard.application.services.historical_message_foundation_service import HistoricalMessageFoundationService
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService, HistoricalSignalValidationError
from capitalguard.application.services.manual_card import manual_card_descriptor

from .channel_audit_public_reader import PublicChannelSnapshot
from .channel_audit_scope import PUBLIC_PREVIEW_BATCH_STATUS, PUBLIC_PREVIEW_MODE, PUBLIC_PREVIEW_SOURCE


log = logging.getLogger(__name__)


class HistoricalWebIntakeError(ValueError):
    """Raised when a Web historical intake cannot be staged safely."""


class HistoricalWebIntakeService:
    """Thin Web orchestration facade over the existing historical services.

    It owns no new persistence model. Existing batches and receipts remain the
    source of truth; this class only adapts Web 1..N input into them and records
    a per-item preview in the existing receipt metadata.
    """

    ALLOWED_SOURCE_KINDS = {"TELEGRAM_EXPORT", "MANUAL_ADMIN_IMPORT"}
    ALLOWED_INPUT_MODES = {"PASTE", "UPLOAD", "TELEGRAM_EXPORT"}
    MAX_ITEMS = 5000
    MAX_TEXT_LENGTH = 50_000
    CORRECTION_COMMAND = "HISTORICAL_ITEM_CORRECTION"
    CORRECTION_TARGET = "HISTORICAL_FORWARD_RECEIPT"
    CORRECTION_METHOD = "HISTORICAL_USER_CORRECTION_V2"

    def __init__(self):
        self.signal_service = HistoricalSignalService()
        self.forwarding_service = HistoricalForwardingService(signal_service=self.signal_service)
        self.message_foundation = HistoricalMessageFoundationService()
        self.semantic_service = HistoricalSemanticMaterializationService()

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        if value is None:
            return datetime.now(timezone.utc)
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    @staticmethod
    def _safe_int(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _content_hash(raw_text: str | None, media: dict[str, Any] | None) -> str:
        payload = {
            "raw_text": raw_text or "",
            "media": media or {},
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _json_safe(value: Any):
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {key: HistoricalWebIntakeService._json_safe(item) for key, item in value.items()}
        if isinstance(value, list):
            return [HistoricalWebIntakeService._json_safe(item) for item in value]
        return value

    @staticmethod
    def _item_status(parsed_status: str, projection: dict[str, Any] | None) -> str:
        if projection and projection.get("status"):
            return str(projection["status"]).upper()
        return "SUCCESS" if parsed_status == "PARSED" else "INCOMPLETE"

    @staticmethod
    def _missing_from_parser(data: dict[str, Any]) -> list[str]:
        required = ("asset", "side", "entry", "stop_loss", "targets")
        return [field for field in required if not data.get(field)]

    @staticmethod
    def _preview_error_ar(exc: BaseException) -> str:
        """Arabic classification of a preview failure (display only).

        The exception text is internal vocabulary and is never stored in the
        preview the owner can open; the type stays in the server log.
        """
        if isinstance(exc, HistoricalSignalValidationError):
            return "قيم هذا السجل لم تجتز فحص الصلاحية، فلم تُعتمد قراءته؛ السجل محفوظ للمراجعة."
        return "تعذّر استخراج قيم هذا السجل (بيانات غير صالحة)؛ السجل محفوظ للمراجعة."

    def _preview_without_source(self, raw_text: str | None) -> dict[str, Any]:
        # Rules reader stopped (owner 50594998): a web preview has no reading until the AI reads it.
        data: dict[str, Any] = {}
        missing = ["parse"]
        return {
            "status": "INCOMPLETE",
            "parse_status": "AWAITING_AI_READING",
            "canonical": data,
            "missing_fields": missing,
            "conflicting_fields": data.get("conflicting_fields", []),
            "source_verification": "UNVERIFIED",
        }

    def _source_verification(self, receipt: HistoricalForwardReceipt, metadata: dict[str, Any]) -> str:
        if metadata.get("source_verification"):
            return str(metadata["source_verification"])
        return "VERIFIED_PROVENANCE" if receipt.source_chat_id is not None and receipt.source_message_id is not None else "UNVERIFIED"

    def _stored_semantic_preview(self, session: Session, receipt: HistoricalForwardReceipt) -> dict[str, Any] | None:
        metadata = receipt.metadata_json or {}
        direct_preview = metadata.get("historical_preview")
        if isinstance(direct_preview, dict) and direct_preview:
            return direct_preview
        routing = metadata.get("ai_routing")
        reading = (routing or {}).get("final_reading") if isinstance(routing, dict) else None
        if isinstance(reading, dict) and routing.get("outcome") == "AI_PARSED" and reading.get("asset"):
            # The AI reading stored for this receipt is the preview; nothing is read locally.
            canonical = {k: v for k, v in reading.items() if v not in (None, "", [])}
            return {
                "status": "INCOMPLETE" if routing.get("needs_review") else "READY",
                "parse_status": "AI_READING",
                "canonical": canonical,
                "missing_fields": self._missing_from_parser(canonical),
                "conflicting_fields": [],
                "source_verification": self._source_verification(receipt, metadata),
                "extraction_source": "AI_READING",
            }
        revision = session.execute(
            select(HistoricalMessageRevision)
            .where(HistoricalMessageRevision.receipt_id == receipt.id)
            .order_by(HistoricalMessageRevision.id.desc())
        ).scalars().first()
        if revision is None:
            return None
        draft = session.execute(
            select(HistoricalRecommendationDraft)
            .where(HistoricalRecommendationDraft.revision_id == revision.id,
                   HistoricalRecommendationDraft.draft_kind != "USER_CORRECTED_RECOMMENDATION")
            .order_by(HistoricalRecommendationDraft.id.desc())
        ).scalars().first()
        chain = (draft.evidence_chain_json or {}) if draft is not None else {}
        materialization = chain.get("semantic_materialization")
        if not isinstance(materialization, dict):
            return None
        canonical = dict(materialization.get("canonical") or {})
        if canonical.get("side") is None and canonical.get("direction") is not None:
            canonical["side"] = canonical["direction"]
        return {
            "status": materialization.get("status", "INCOMPLETE"),
            "parse_status": "MATERIALIZED",
            "canonical": canonical,
            "missing_fields": list(materialization.get("missing_fields") or []),
            "conflicting_fields": list(materialization.get("conflicting_fields") or []),
            "source_verification": self._source_verification(receipt, metadata),
            "materialization_version": materialization.get("materialization_version"),
            "extraction_source": "HISTORICAL_RECOMMENDATION_DRAFT",
        }

    def _item_response(self, session: Session, receipt: HistoricalForwardReceipt, fallback_order: int | None = None, *,
                       correction_history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        metadata = receipt.metadata_json or {}
        preview = self._stored_semantic_preview(session, receipt) or {}
        order = metadata.get("item_order") or fallback_order
        item_key = metadata.get("item_key") or (f"message-{receipt.source_message_id}" if receipt.source_message_id is not None else f"item-{order or receipt.id}")
        return {
            "id": receipt.id,
            "order": order,
            "item_key": item_key,
            "status": receipt.validation_status,
            "semantic_status": preview.get("status", "NOT_PROCESSED"),
            "parse_status": preview.get("parse_status"),
            "source_verification": preview.get("source_verification") or self._source_verification(receipt, metadata),
            "source_chat_id": receipt.source_chat_id,
            "source_message_id": receipt.source_message_id,
            "source_timestamp": receipt.source_message_timestamp.isoformat() if receipt.source_message_timestamp else None,
            "raw_text": receipt.raw_text,
            "content_hash": receipt.content_hash,
            "missing_fields": preview.get("missing_fields", []),
            "conflicting_fields": preview.get("conflicting_fields", []),
            "canonical": preview.get("canonical", {}),
            # Stage 8/9: the Web screen renders the same unified manual
            # card descriptor as the bot button (one Core contract).
            "manual_card": manual_card_descriptor(
                metadata=metadata, canonical=preview.get("canonical", {}),
                missing_fields=list(preview.get("missing_fields", []) or []),
                conflicting_fields=list(preview.get("conflicting_fields", []) or []),
                owner_id=None, receipt_id=receipt.id,
                source={"published_at": receipt.source_message_timestamp.isoformat()
                        if receipt.source_message_timestamp else None}),
            "reader_version": preview.get("reader_version") or "unknown",
            "rejection_reason": receipt.rejection_reason,
            "correction_history": correction_history or [],
            "correction_history_partial": bool(metadata.get("correction_history_partial") or metadata.get("correction_idempotency_keys")
                or (metadata.get("last_correction") and not metadata.get("correction_history_recorded"))),
            "metadata": {
                "input_mode": metadata.get("input_mode"),
                "source_uri": metadata.get("source_uri"),
                "media": metadata.get("media"),
                "related_item_key": metadata.get("related_item_key"),
            },
        }

    @staticmethod
    def _result_contract(batch: HistoricalImportBatch) -> dict[str, Any]:
        metadata = batch.metadata_json or {}
        processed_count = int(metadata.get("processed_count", batch.total_records or 0))
        changed_count = int(metadata.get("changed_count", max(0, (batch.total_records or 0) - (batch.rejected_records or 0))))
        result_status = str(metadata.get("result_status") or ("NO_CHANGE" if changed_count == 0 else "PARTIAL_CHANGE" if (batch.rejected_records or 0) else "CHANGED"))
        return {
            "processed_count": max(0, processed_count),
            "changed_count": max(0, changed_count),
            "result_status": result_status,
        }

    def _batch_response(self, session: Session, batch: HistoricalImportBatch, *, include_correction_history: bool = True) -> dict[str, Any]:
        receipts = session.execute(
            select(HistoricalForwardReceipt)
            .where(HistoricalForwardReceipt.batch_id == batch.id)
            .order_by(HistoricalForwardReceipt.id)
        ).scalars().all()
        histories: dict[int, list[dict[str, Any]]] = {}
        if receipts and include_correction_history:
            audits = session.execute(select(WebCommandAudit).join(
                HistoricalForwardReceipt, HistoricalForwardReceipt.id == WebCommandAudit.target_id,
            ).where(
                HistoricalForwardReceipt.batch_id == batch.id,
                WebCommandAudit.actor_user_id == batch.requested_by_user_id,
                WebCommandAudit.command_type == self.CORRECTION_COMMAND,
                WebCommandAudit.target_type == self.CORRECTION_TARGET,
                WebCommandAudit.status == "COMPLETED",
            ).order_by(WebCommandAudit.id)).scalars()
            for entry in audits:
                histories.setdefault(entry.target_id, []).append({"id": entry.id, **entry.response_json})
        items = [self._item_response(session, receipt, index, correction_history=histories.get(receipt.id))
                 for index, receipt in enumerate(receipts, start=1)]
        return {
            "ok": True,
            "batch": {
                "id": batch.id,
                "ref": batch.batch_ref,
                "status": batch.status,
                "source_kind": batch.source_kind,
                "total_records": batch.total_records,
                "accepted_records": batch.accepted_records,
                "rejected_records": batch.rejected_records,
                **self._result_contract(batch),
                "created_at": batch.created_at.isoformat() if batch.created_at else None,
                "metadata": batch.metadata_json or {},
                "items": items,
            },
        }

    def read_intake_outcome(self, session: Session, *, actor_id: int, operation_key: str) -> dict[str, Any]:
        """Look up the actor-owned result without trusting or replaying submitted content."""
        identity = historical_web_intake_identity(
            authenticated_actor_id=actor_id, idempotency_key=operation_key, validated_payload={},
        )
        result = session.execute(select(HistoricalImportBatch.id, HistoricalImportBatch.batch_ref).join(
            WebCommandAudit, WebCommandAudit.target_id == HistoricalImportBatch.id,
        ).where(
            WebCommandAudit.actor_user_id == actor_id,
            HistoricalImportBatch.requested_by_user_id == actor_id,
            WebCommandAudit.idempotency_key == identity.storage_key,
            WebCommandAudit.command_type == "HISTORICAL_WEB_INTAKE",
            WebCommandAudit.target_type == "HISTORICAL_IMPORT_BATCH",
            WebCommandAudit.status == "COMPLETED",
        )).one_or_none()
        if result is None:
            # A writer could still be uncommitted. Absence is not permission
            # to make another attempt with a different operation key.
            return {"ok": True, "state": "NOT_VISIBLE"}
        return {"ok": True, "state": "SAVED", "batch_id": result.id, "batch_ref": result.batch_ref}

    def create_batch_once(self, session: Session, *, actor_id: int, operation_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Own the durable command and its one batch, but never commit the caller's transaction."""
        try:
            identity = historical_web_intake_identity(
                authenticated_actor_id=actor_id, idempotency_key=operation_key, validated_payload=payload,
            )
        except ValueError as exc:
            raise HistoricalWebIntakeError(str(exc)) from None
        command_type, target_type = "HISTORICAL_WEB_INTAKE", "HISTORICAL_IMPORT_BATCH"

        def existing():
            row = session.execute(select(WebCommandAudit).where(
                WebCommandAudit.actor_user_id == actor_id,
                WebCommandAudit.idempotency_key == identity.storage_key,
                WebCommandAudit.command_type == command_type,
                WebCommandAudit.target_type == target_type,
            )).scalar_one_or_none()
            if row is None:
                return None
            if row.request_hash != identity.payload_fingerprint or row.status != "COMPLETED" or row.target_id <= 0:
                raise HistoricalWebIntakeError("Historical intake operation identity could not be verified")
            return self.get_batch(session, batch_id=row.target_id, requested_by_user_id=actor_id)

        result = existing()
        if result is not None:
            return result
        try:
            with session.begin_nested():
                row = WebCommandAudit(idempotency_key=identity.storage_key, command_type=command_type,
                                      target_type=target_type, actor_user_id=actor_id, target_id=0,
                                      request_hash=identity.payload_fingerprint, status="PENDING", response_json={})
                session.add(row)
                session.flush()
                result = self.create_batch(session, requested_by_user_id=actor_id, **payload)
                row.target_id = result["batch"]["id"]
                row.status = "COMPLETED"
                session.flush()
        except IntegrityError as exc:
            name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if name not in {"uq_web_command_audit_idempotency_key", "ix_web_command_audit_idempotency_key"}:
                raise
            result = existing()
            if result is None:
                raise HistoricalWebIntakeError("Historical intake operation identity could not be verified") from None
        return result

    def stage_public_audit_snapshot(self, session: Session, *, batch: HistoricalImportBatch,
                                    snapshot: PublicChannelSnapshot) -> None:
        """Reuse Web intake staging, without accepting caller-supplied coordinates or source proof."""
        self.create_batch(
            session, requested_by_user_id=batch.requested_by_user_id, source_kind=PUBLIC_PREVIEW_SOURCE,
            input_mode=PUBLIC_PREVIEW_MODE, is_partial=not snapshot.scope_complete,
            items=[{
                "item_key": str(post.message_id), "raw_text": post.raw_text,
                "source_message_id": post.message_id, "source_message_timestamp": post.published_at,
                "source_origin_type": "PUBLIC_PREVIEW", "source_uri": f"{snapshot.source.canonical_url}/{post.message_id}",
                "audit_edit_marker": post.edit_marker, "audit_repost": post.is_repost,
                "source_reply_to_message_id": post.reply_to_message_id,
            } for post in snapshot.posts], _audit_batch=batch,
        )

    def create_batch(
        self,
        session: Session,
        *,
        requested_by_user_id: int,
        source_kind: str,
        input_mode: str,
        items: list[dict[str, Any]],
        is_partial: bool = False,
        batch_label: str | None = None,
        _audit_batch: HistoricalImportBatch | None = None,
    ) -> dict[str, Any]:
        source = source_kind.strip().upper()
        mode = input_mode.strip().upper()
        public_audit = (
            _audit_batch is not None and source == PUBLIC_PREVIEW_SOURCE and mode == PUBLIC_PREVIEW_MODE
            and _audit_batch.source_kind == PUBLIC_PREVIEW_SOURCE and _audit_batch.requested_by_user_id == requested_by_user_id
            and _audit_batch.status == PUBLIC_PREVIEW_BATCH_STATUS and not _audit_batch.total_records
            and ((_audit_batch.metadata_json or {}).get("channel_audit") or {}).get("phase") == "PROCESSING"
        )
        if source not in self.ALLOWED_SOURCE_KINDS and not public_audit:
            # Static text from internal constants only: the caller's raw value is
            # unbounded input and must not be reflected into the API response.
            allowed = ", ".join(sorted(self.ALLOWED_SOURCE_KINDS))
            raise HistoricalWebIntakeError(f"Unsupported Web historical source kind (allowed: {allowed})")
        if mode not in self.ALLOWED_INPUT_MODES and not public_audit:
            allowed = ", ".join(sorted(self.ALLOWED_INPUT_MODES))
            raise HistoricalWebIntakeError(f"Unsupported Web historical input mode (allowed: {allowed})")
        if not requested_by_user_id:
            raise HistoricalWebIntakeError("requested_by_user_id is required")
        if not items or len(items) > self.MAX_ITEMS:
            raise HistoricalWebIntakeError(f"items must contain between 1 and {self.MAX_ITEMS} records")

        batch = _audit_batch if public_audit else self.signal_service.create_import_batch(
            session,
            source_kind=source,
            manifest=[],
            requested_by_user_id=requested_by_user_id,
            metadata={
                "input_mode": mode,
                "is_partial": bool(is_partial),
                "batch_label": (batch_label or "").strip()[:255] or None,
                "intake_status": "STAGING",
                "pipeline": "WEB_HISTORICAL_INTAKE",
                "item_count_requested": len(items),
            },
        )
        batch.status = "STAGING"
        session.flush()

        receiver_chat_id = 10_000_000_000 + int(requested_by_user_id)
        seen_hashes: set[str] = set()
        staged = 0
        rejected = 0
        for order, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                rejected += 1
                continue
            raw_text = item.get("raw_text")
            raw_text = str(raw_text) if raw_text is not None else None
            media = item.get("media") if isinstance(item.get("media"), dict) else None
            content_hash = self._content_hash(raw_text, media)
            # F-61: an oversized text is rejected visibly, never cut and then read as if complete.
            text_too_long = raw_text is not None and len(raw_text) > self.MAX_TEXT_LENGTH
            if text_too_long:
                raw_text = raw_text[: self.MAX_TEXT_LENGTH]
            source_chat_id = self._safe_int(item.get("source_chat_id"))
            source_message_id = self._safe_int(item.get("source_message_id"))
            revision = max(0, self._safe_int(item.get("source_message_revision")) or 0)
            source_timestamp = item.get("source_message_timestamp")
            if isinstance(source_timestamp, str):
                try:
                    source_timestamp = datetime.fromisoformat(source_timestamp.replace("Z", "+00:00"))
                except ValueError:
                    source_timestamp = None
            source_timestamp = self._utc(source_timestamp) if source_timestamp is not None or not public_audit else None
            source_origin_type = str(item.get("source_origin_type") or mode).upper()[:40]
            metadata = {
                "item_order": order,
                "item_key": str(item.get("item_key") or f"item-{order}")[:120],
                "input_mode": mode,
                "source_uri": str(item.get("source_uri") or "")[:500] or None,
                "media": media,
                "related_item_key": str(item.get("related_item_key") or "")[:120] or None,
                "partial_input": bool(is_partial),
                # F-61: ids in a web payload are typed by the user, so they prove nothing.
                "source_verification": "UNVERIFIED",
            }
            if public_audit:
                metadata.update(source_verification="PUBLIC_PREVIEW_UNVERIFIED", audit_edit_marker=item["audit_edit_marker"],
                                audit_repost=item["audit_repost"])
            status = "STAGED"
            rejection_reason = None
            if text_too_long:
                status = "REJECTED"
                rejection_reason = f"raw_text exceeds {self.MAX_TEXT_LENGTH} characters; item not read"
            elif content_hash in seen_hashes and (not public_audit or raw_text):
                status = "DUPLICATE"
                rejection_reason = "Duplicate content within intake batch"
            seen_hashes.add(content_hash)

            receipt = HistoricalForwardReceipt(
                batch_id=batch.id,
                forwarding_user_id=requested_by_user_id,
                receiver_chat_id=receiver_chat_id,
                receiver_message_id=batch.id * 1_000_000 + order,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
                source_message_revision=revision,
                source_origin_type=source_origin_type,
                source_message_timestamp=source_timestamp,
                source_edit_date=None,
                source_reply_to_message_id=self._safe_int(item.get("source_reply_to_message_id")),
                raw_text=raw_text,
                content_hash=content_hash,
                validation_status=status,
                rejection_reason=rejection_reason,
                metadata_json=metadata,
            )
            session.add(receipt)
            session.flush()
            if status in ("DUPLICATE", "REJECTED"):
                rejected += 1
                continue

            try:
                revision_row = self.message_foundation.record_receipt(session, receipt=receipt)
                # Public snapshots await the same AI-first, source-checked reader before semantic projection.
                projection = self._preview_without_source(raw_text) if public_audit else self.semantic_service.materialize_revision(
                    session,
                    revision_id=revision_row.id,
                    image_provenance={
                        "source_chat_id": source_chat_id,
                        "source_message_id": source_message_id,
                        "input_mode": mode,
                        "source_verification": metadata["source_verification"],
                    },
                )
                source_verification = metadata["source_verification"]
                safe_projection = self._json_safe(projection)
                receipt.metadata_json = {
                    **metadata,
                    "historical_preview": {
                        **safe_projection,
                        "source_verification": source_verification,
                    },
                }
                staged += 1
            except (HistoricalSignalValidationError, ValueError, TypeError) as exc:
                log.warning("historical web preview failed for receipt %s: error_type=%s", receipt.id, type(exc).__name__)
                receipt.metadata_json = {
                    **metadata,
                    "historical_preview": {
                        "status": "INCOMPLETE",
                        "parse_status": "ERROR",
                        "canonical": {},
                        "missing_fields": [],
                        "conflicting_fields": [],
                        "source_verification": metadata["source_verification"],
                        "error_ar": self._preview_error_ar(exc),
                    },
                }
                staged += 1
            session.flush()

        receipts = session.execute(
            select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch.id)
        ).scalars().all()
        accepted = sum(
            1
            for receipt in receipts
            if receipt.validation_status == "STAGED"
            and (receipt.metadata_json or {}).get("historical_preview", {}).get("status") in {"SUCCESS", "INCOMPLETE", "CONFLICT"}
        )
        rejected = sum(1 for receipt in receipts if receipt.validation_status in {"DUPLICATE", "REJECTED"})
        batch.total_records = len(receipts)
        batch.accepted_records = accepted
        batch.rejected_records = rejected
        manifest = [
            {
                "item_key": (receipt.metadata_json or {}).get("item_key"),
                "content_hash": receipt.content_hash,
                "source_chat_id": receipt.source_chat_id,
                "source_message_id": receipt.source_message_id,
                "source_message_revision": receipt.source_message_revision,
            }
            for receipt in receipts
        ]
        batch.manifest_hash = hashlib.sha256(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        batch.status = PUBLIC_PREVIEW_BATCH_STATUS if public_audit else "REVIEW_REQUIRED" if accepted else "REJECTED"
        processed_count = len(receipts)
        changed_count = staged
        result_status = "NO_CHANGE" if changed_count == 0 else "PARTIAL_CHANGE" if rejected else "CHANGED"
        batch.metadata_json = {
            **(batch.metadata_json or {}),
            "intake_status": batch.status,
            "item_count_staged": staged,
            "item_count_rejected": rejected,
            "processed_count": processed_count,
            "changed_count": changed_count,
            "result_status": result_status,
            "batch_summary": {
                "partial": bool(is_partial),
                "has_incomplete": any(
                    (receipt.metadata_json or {}).get("historical_preview", {}).get("status") == "INCOMPLETE"
                    for receipt in receipts
                ),
                "has_conflict": any(
                    (receipt.metadata_json or {}).get("historical_preview", {}).get("status") == "CONFLICT"
                    for receipt in receipts
                ),
            },
        }
        session.flush()
        return {"ok": True} if public_audit else self._batch_response(session, batch)

    @staticmethod
    def _qualified_result(signal: HistoricalSignal, events: list[HistoricalSignalEvent],
                          latest_run: Any = None) -> dict[str, Any] | None:
        """F web face: one eligibility/measurement envelope scoped to the
        governing replay's evidence. Only the latest run's VERIFIED events
        measure; an inferred/ambiguous event, partial coverage, or an
        unfinished/failed run fails closed — events from other runs never
        combine into an official result."""
        from capitalguard.application.services.replay_measurement import Levels, measure
        if latest_run is None:
            return {"status": "NOT_QUALIFIED", "reason": "NO_GOVERNING_REPLAY"}
        run_status = str(getattr(latest_run, "status", "") or "").upper()
        if run_status not in {"COMPLETED", "COMPLETED_UNVERIFIABLE"}:
            return {"status": "NOT_QUALIFIED", "reason": "REPLAY_NOT_COMPLETED"}
        if str(getattr(latest_run, "coverage_status", "") or "").upper() != "FULL":
            return {"status": "NOT_QUALIFIED", "reason": "PARTIAL_COVERAGE"}
        governing = [e for e in events if getattr(e, "replay_run_id", None) == latest_run.id]
        # Preserve the verified subset as a qualified partial only: an
        # unverified event in the governing run makes the result
        # unverifiable with official denominator 0, never discards the
        # verified realized/residual shares and never closes on inference.
        has_unverified = any(str(e.replay_status).upper() != "VERIFIED" for e in governing)
        events = [e for e in governing if str(e.replay_status).upper() == "VERIFIED"]
        if signal.entry is None or signal.stop_loss is None or not signal.side or not events:
            return {"status": "NOT_QUALIFIED", "reason": "NO_VERIFIED_EVENTS"}
        targets, seen = [], set()
        for t in (signal.targets or []):
            if not isinstance(t, dict) or t.get("price") is None:
                continue
            try:
                price = Decimal(str(t["price"]))
            except Exception as exc:
                log.warning("qualified target price unparseable: error_type=%s", type(exc).__name__)
                continue
            if price in seen:
                continue
            seen.add(price); targets.append(t)
        if not targets:
            return None
        def _share(t: dict):
            if t.get("close_percent") is None or t.get("pct_assumed") is True:
                return None
            if t.get("close_percent") in (0, 0.0, "0", "0.0", "0.00") and t.get("pct_observed") is not True:
                return None
            try:
                return Decimal(str(t["close_percent"])) / 100
            except Exception as exc:  # malformed share -> NaN -> SHARES_INVALID downstream
                log.warning("qualified share unparseable: error_type=%s", type(exc).__name__)
                return Decimal("NaN")
        shares = [_share(t) for t in targets]
        try:
            result = measure(
                Levels(str(signal.side), Decimal(str(signal.entry)), Decimal(str(signal.stop_loss)),
                       tuple(Decimal(str(t["price"])) for t in targets),
                       tuple(shares) if any(v is not None for v in shares) else None,
                       shares_conflicting=any(t.get("share_source") == "CONFLICTING" for t in targets)),
                [{"type": e.event_type, "timestamp": e.event_timestamp, "price": e.price,
                  "event_data": getattr(e, "event_data", None)} for e in events])
        except Exception as exc:  # measurement must not break the report read
            log.warning("qualified result failed: error_type=%s", type(exc).__name__)
            return None
        contract = result.get("result_contract") if isinstance(result.get("result_contract"), dict) else {}
        scenario = result.get("equal_split_scenario") if isinstance(result.get("equal_split_scenario"), dict) else None
        unverifiable = run_status == "COMPLETED_UNVERIFIABLE" or has_unverified
        if unverifiable:
            # Publish partial numbers only on actual verified partial
            # evidence: a measured positive realized share AND a positive
            # residual still open. A fully-realized unverifiable close,
            # or an inferred-only target with nothing verified realized
            # (0% realized / 100% residual), is not a verified partial:
            # fail the financial result closed.
            try:
                _residual = Decimal(str(result.get("residual_pct")))
                _realized = Decimal(str(result.get("realized_pct")))
            except Exception:
                _residual = _realized = None
            if not (_residual is not None and _realized is not None
                    and _residual > 0 and Decimal("0") < _realized < Decimal("100")
                    and result.get("pnl_pct") is not None):
                return {"status": "CLOSED_UNVERIFIABLE", "reason": "UNVERIFIABLE_CLOSE",
                        "pnl_pct": None, "r_value": None, "realized_pct": None,
                        "residual_pct": None, "availability": "UNVERIFIABLE",
                        "denominator": 0, "equal_split_scenario": None}
        return {
            "status": "CLOSED_UNVERIFIABLE" if unverifiable else result.get("status"),
            "pnl_pct": result.get("pnl_pct"),
            "r_value": result.get("r_value"),
            "realized_pct": result.get("realized_pct"),
            "residual_pct": result.get("residual_pct"),
            "availability": ("PARTIAL_REALIZED_ONLY" if unverifiable
                             else contract.get("availability")),
            "denominator": 0 if unverifiable else contract.get("denominator"),
            "equal_split_scenario": (
                {"pnl_pct": scenario.get("pnl_pct"), "realized_pct": scenario.get("realized_pct"),
                 "outside_denominator": True} if scenario and not unverifiable
                and scenario.get("pnl_pct") is not None else None),
        }

    def _signal_lifecycle_view(self, session: Session, signal: HistoricalSignal, events: list[HistoricalSignalEvent]) -> dict[str, Any]:
        ordered = sorted(events, key=lambda event: (event.event_timestamp, event.id))
        timeline = [
            {
                "event_type": event.event_type,
                "event_timestamp": event.event_timestamp.isoformat() if event.event_timestamp else None,
                "market_as_of": event.market_as_of.isoformat() if event.market_as_of else None,
                "replay_status": event.replay_status,
                "price": str(event.price) if event.price is not None else None,
                "data_source": event.data_source,
                "replay_run_id": getattr(event, "replay_run_id", None),
            }
            for event in ordered
        ]
        receipt = session.execute(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.evidence_id == signal.evidence_id).order_by(HistoricalForwardReceipt.id.desc())).scalars().first()
        latest_run = session.execute(select(HistoricalReplayRun).where(HistoricalReplayRun.signal_id == signal.id).order_by(HistoricalReplayRun.started_at.desc(), HistoricalReplayRun.id.desc())).scalars().first()
        qualified = self._qualified_result(signal, ordered, latest_run)
        # One governing envelope for headline and details: lifecycle,
        # ambiguity and last event come from the latest run only; older
        # runs' events are archival record, labeled as such in timeline.
        governing = [e for e in ordered if latest_run is not None
                     and getattr(e, "replay_run_id", None) == latest_run.id]
        lifecycle_status = self.forwarding_service._lifecycle_status(signal, governing)
        if any(str(event.replay_status).upper() != "VERIFIED" for event in governing):
            lifecycle_status = "AMBIGUOUS"
        for point in timeline:
            point["governing"] = latest_run is not None and point["replay_run_id"] == latest_run.id
        governing_timeline = [pt for pt in timeline if pt["governing"]]
        return {
            "receipt_id": receipt.id if receipt else None,
            "replay_status": latest_run.status if latest_run else None,
            "coverage_status": latest_run.coverage_status if latest_run else None,
            "coverage_ratio": latest_run.coverage_ratio if latest_run else None,
            "actual_start": latest_run.actual_start.isoformat() if latest_run and latest_run.actual_start else None,
            "actual_end": latest_run.actual_end.isoformat() if latest_run and latest_run.actual_end else None,
            "public_ref": signal.public_ref,
            "asset": signal.asset,
            "side": signal.side,
            "status": signal.status,
            "confidence_score": str(signal.confidence_score),
            "trust_tier": signal.trust_tier,
            "eligible_for_ranking": bool(signal.eligible_for_ranking),
            "events": len(governing),
            "verified_events": sum(event.replay_status == "VERIFIED" for event in governing),
            "archival_events": len(ordered) - len(governing),
            "lifecycle_status": lifecycle_status,
            "qualified_result": qualified,
            "last_event": governing_timeline[-1]["event_type"] if governing_timeline else None,
            "timeline": timeline,
        }

    def batch_report(self, session: Session, *, batch_id: int, requested_by_user_id: int) -> dict[str, Any]:
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None or batch.source_kind == PUBLIC_PREVIEW_SOURCE or batch.requested_by_user_id != requested_by_user_id:
            raise HistoricalWebIntakeError("Historical batch not found")
        evidence = session.execute(select(HistoricalSignalEvidence).where(HistoricalSignalEvidence.batch_id == batch_id)).scalars().all()
        evidence_ids = [row.id for row in evidence]
        signals = session.execute(select(HistoricalSignal).where(HistoricalSignal.evidence_id.in_(evidence_ids))).scalars().all() if evidence_ids else []
        signal_ids = [row.id for row in signals]
        events = session.execute(select(HistoricalSignalEvent).where(HistoricalSignalEvent.signal_id.in_(signal_ids))).scalars().all() if signal_ids else []
        # Governing counts only: latest run per signal; older runs are
        # archival, counted separately under an explicit archival label.
        _latest: dict[int, int] = {}
        for _run in session.execute(select(HistoricalReplayRun).where(
                HistoricalReplayRun.signal_id.in_(signal_ids)).order_by(
                HistoricalReplayRun.started_at.desc(), HistoricalReplayRun.id.desc())).scalars().all() if signal_ids else []:
            _latest.setdefault(_run.signal_id, _run.id)
        governing_events = [e for e in events
                            if _latest.get(e.signal_id) is not None
                            and _latest.get(e.signal_id) == getattr(e, "replay_run_id", None)]
        verified_events = [event for event in governing_events if event.replay_status == "VERIFIED"]
        return {
            "ok": True,
            "report": {
                "batch_id": batch.id,
                "batch_ref": batch.batch_ref,
                "status": batch.status,
                "source_kind": batch.source_kind,
                "counts": {
                    "input_records": batch.total_records,
                    "accepted_records": batch.accepted_records,
                    "rejected_records": batch.rejected_records,
                    "processed_count": self._result_contract(batch)["processed_count"],
                    "changed_count": self._result_contract(batch)["changed_count"],
                    "result_status": self._result_contract(batch)["result_status"],
                    "evidence_records": len(evidence),
                    "historical_signals": len(signals),
                    "replay_events": len(governing_events),
                    "verified_replay_events": len(verified_events),
                    "archival_replay_events": len(events) - len(governing_events),
                },
                "readiness": {
                    "owner_review_approved": (batch.metadata_json or {}).get("owner_review", {}).get("approved") is True,
                    "evidence_ingested": batch.status in {"EVIDENCE_INGESTED", "REPLAY_READY", "REPLAYED"},
                    "replay_available": bool(signals),
                    "commercial_enabled": False,
                },
                "signals": [
                    self._signal_lifecycle_view(
                        session,
                        signal,
                        [event for event in events if event.signal_id == signal.id],
                    )
                    for signal in signals
                ],
                "next_action": (
                    "OWNER_REVIEW" if batch.status in {"DRY_RUN", "REVIEW_REQUIRED"} else
                    "EVIDENCE_INGESTION" if batch.status == "VALIDATED" else
                    "G5_DRAFT_REVIEW" if batch.status == "EVIDENCE_INGESTED" and not signals else
                    "REPLAY_REVIEW" if signals and not verified_events else
                    "REPORT_READY"
                ),
            },
        }

    def correct_item(
        self,
        session: Session,
        *,
        batch_id: int,
        item_id: int,
        requested_by_user_id: int,
        fields: dict[str, Any],
        idempotency_key: str,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Persist a user's field correction through the existing G1-G5 chain.

        The correction is an explicit user action, not an owner-review shortcut.
        Original candidates remain immutable evidence; new candidates carry the
        correction actor and policy provenance, and the draft points only to the
        corrected candidate set for subsequent historical progression.
        """
        batch = session.execute(select(HistoricalImportBatch).where(
            HistoricalImportBatch.id == batch_id,
            HistoricalImportBatch.requested_by_user_id == requested_by_user_id,
        ).with_for_update()).scalar_one_or_none()
        if batch is None:
            raise HistoricalWebIntakeError("Historical batch not found")
        receipt = session.get(HistoricalForwardReceipt, item_id)
        if receipt is None or receipt.batch_id != batch_id:
            raise HistoricalWebIntakeError("Historical item not found")
        key = (idempotency_key or "").strip()
        if len(key) < 16 or len(key) > 128:
            raise HistoricalWebIntakeError("A valid correction idempotency key is required")
        metadata = dict(receipt.metadata_json or {})
        applied_keys = list(metadata.get("correction_idempotency_keys") or [])
        # The batch lock serializes corrections with the existing owner review.
        # Actor + batch + receipt scoping keeps another item from consuming the key.
        storage_key = "historical-correction:" + hashlib.sha256(json.dumps(
            [requested_by_user_id, batch.id, receipt.id, key], separators=(",", ":"),
        ).encode()).hexdigest()
        note = (note or "").strip() or None
        if note is not None and len(note) > 240:
            raise HistoricalWebIntakeError("Historical correction note exceeds its limit")
        try:
            serialized = json.dumps(self._json_safe({"fields": fields, "note": note}),
                                    sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError):
            raise HistoricalWebIntakeError("Invalid correction details") from None
        request_hash = hashlib.sha256(serialized.encode()).hexdigest()
        existing = session.execute(select(WebCommandAudit.request_hash).where(
            WebCommandAudit.idempotency_key == storage_key,
            WebCommandAudit.actor_user_id == requested_by_user_id,
            WebCommandAudit.command_type == self.CORRECTION_COMMAND,
            WebCommandAudit.target_type == self.CORRECTION_TARGET,
            WebCommandAudit.target_id == receipt.id,
        )).scalar_one_or_none()
        if existing is not None:
            if existing != request_hash:
                raise HistoricalWebIntakeError("Historical correction key was already used with different details")
            return self._batch_response(session, batch)
        if key in applied_keys:
            raise HistoricalWebIntakeError("Legacy correction key has no verifiable request fingerprint")
        if batch.status not in {"DRY_RUN", "REVIEW_REQUIRED"}:
            raise HistoricalWebIntakeError("Historical corrections are closed after batch review")
        if receipt.validation_status in {"DUPLICATE", "REJECTED"}:
            raise HistoricalWebIntakeError("Historical item cannot be corrected")

        allowed = {"asset", "side", "market", "order_type", "entry", "entry_high", "entry_terms",
                   "stop_loss", "stop_close", "targets", "leverage", "timeframe", "plans"}
        unknown = set(fields) - allowed
        if unknown:
            raise HistoricalWebIntakeError("Unsupported historical correction field")
        revision = session.execute(
            select(HistoricalMessageRevision)
            .where(HistoricalMessageRevision.receipt_id == receipt.id)
            .order_by(HistoricalMessageRevision.id.desc())
        ).scalars().first()
        if revision is None:
            raise HistoricalWebIntakeError("Historical item has no canonical revision")
        interpretation = session.execute(
            select(HistoricalContentInterpretation)
            .where(HistoricalContentInterpretation.revision_id == revision.id)
            .order_by(HistoricalContentInterpretation.id.desc())
        ).scalars().first()
        if interpretation is None:
            raise HistoricalWebIntakeError("Historical item has no semantic interpretation")

        current_preview = self._stored_semantic_preview(session, receipt) or {}
        previous = dict(current_preview.get("canonical") or {})
        canonical = dict(previous)
        canonical.update({name: value for name, value in fields.items() if value is not None})
        if "leverage" in fields and fields["leverage"] is None:
            canonical.pop("leverage", None)  # explicit clear: no stale leverage survives a merge
        canonical["asset"] = str(canonical.get("asset") or "").strip().upper() or None
        canonical["side"] = str(canonical.get("side") or canonical.get("direction") or "").strip().upper() or None
        canonical["market"] = str(canonical.get("market") or "").strip().upper() or None
        for name in ("entry", "stop_loss"):
            if canonical.get(name) is not None:
                try:
                    canonical[name] = str(Decimal(str(canonical[name])))
                    if Decimal(canonical[name]) <= 0:
                        raise ValueError
                except (ValueError, ArithmeticError):
                    raise HistoricalWebIntakeError(f"Invalid correction value for {name}")
        targets = canonical.get("targets") or []
        normalized_targets: list[dict[str, Any]] = []
        if not isinstance(targets, list):
            raise HistoricalWebIntakeError("Targets correction must be a list")
        for index, target in enumerate(targets, start=1):
            raw_price = target.get("price") if isinstance(target, dict) else target
            try:
                price = Decimal(str(raw_price))
                if price <= 0:
                    raise ValueError
            except (ValueError, ArithmeticError):
                raise HistoricalWebIntakeError("Invalid correction value for targets")
            row = {"price": str(price), "index": index}
            if isinstance(target, dict) and target.get("percentage", target.get("close_percent")) is not None:
                row["percentage"] = target.get("percentage", target.get("close_percent"))
            normalized_targets.append(row)
        canonical["targets"] = normalized_targets

        # Plan stage 3: Web Intake correction goes through the ONE
        # correction_blockers gate (the confirmed-correction check), never
        # a weaker parallel check. A complete correction must pass it
        # whole; an incomplete one may be saved for review only when it
        # carries no contradiction (Spot+SHORT, remaining leverage,
        # duplicate targets, zero share). Checked before any write.
        from capitalguard.application.services.correction_blockers import (
            contradiction_blockers, correction_blockers, with_implicit_single_share)
        required = ("asset", "side", "entry", "stop_loss", "targets", "market")
        missing = [name for name in required if canonical.get(name) in (None, "", [])]
        _preview = {
            "asset": canonical.get("asset"), "side": canonical.get("side"),
            "market": canonical.get("market"), "entry": canonical.get("entry"),
            "entry_high": canonical.get("entry_high"), "entry_kind": canonical.get("entry_kind"),
            "entry_terms": canonical.get("entry_terms"), "stop_loss": canonical.get("stop_loss"),
            "leverage": canonical.get("leverage"),
            "targets": [{"price": row["price"], "close_percent": row.get("percentage")}
                        for row in normalized_targets],
            "channel_info": {"id": receipt.source_chat_id or receipt.batch_id},
            "message_date": (receipt.source_message_timestamp.isoformat()
                             if getattr(receipt, "source_message_timestamp", None) else "declared"),
            "source": None,
        }
        _preview = with_implicit_single_share(_preview)
        _blockers = correction_blockers(_preview) if not missing else contradiction_blockers(_preview)
        if _blockers:
            raise HistoricalWebIntakeError("Inconsistent correction: " + " ".join(_blockers))
        projection = {
            "materialization_version": "g6-semantic-v1",
            "status": "INCOMPLETE" if missing else "SUCCESS",
            "canonical": canonical,
            "field_evidence": {},
            "missing_fields": missing,
            "conflicting_fields": [],
            "source_verification": self._source_verification(receipt, metadata),
            "extraction_source": "USER_CORRECTION",
            "reader_version": "user_corrected",
            "denominator": "MANUAL_SEPARATE",
            "official_denominator": False,
            "correction_policy": self.CORRECTION_METHOD,
        }
        extractor_version = "user-correction-v2"
        chain: dict[str, list[int]] = {}
        values: list[tuple[str, Any, str, str]] = [
            ("ASSET", canonical.get("asset"), canonical.get("asset"), "asset"),
            ("DIRECTION", canonical.get("side"), canonical.get("side"), "side"),
            ("MARKET", canonical.get("market"), canonical.get("market"), "market"),
            ("ENTRY", canonical.get("entry"), canonical.get("entry"), "entry"),
            ("STOP_LOSS", canonical.get("stop_loss"), canonical.get("stop_loss"), "stop_loss"),
        ]
        for field_type, raw_value, normalized, field_name in values:
            if raw_value in (None, ""):
                continue
            span = f"{storage_key}:{field_name}"
            candidate = session.execute(
                select(HistoricalFinancialCandidate).where(
                    HistoricalFinancialCandidate.interpretation_id == interpretation.id,
                    HistoricalFinancialCandidate.extractor_version == extractor_version,
                    HistoricalFinancialCandidate.span_text == span,
                )
            ).scalars().first()
            if candidate is None:
                candidate = HistoricalFinancialCandidate(
                    interpretation_id=interpretation.id,
                    field_type=field_type,
                    value_json={"value": str(raw_value)},
                    normalized_value=str(normalized),
                    span_text=span,
                    confidence_score=Decimal("1.0000"),
                    status="CANDIDATE",
                    extractor_version=extractor_version,
                    provenance_json={"actor_type": "USER_CORRECTION", "actor_user_id": requested_by_user_id, "source_receipt_id": receipt.id, "policy": self.CORRECTION_METHOD},
                    review_status="ACCEPTED",
                    review_note="Explicit user correction",
                )
                session.add(candidate)
                session.flush()
            chain.setdefault(field_type, []).append(candidate.id)
        for index, target in enumerate(normalized_targets, start=1):
            span = f"{storage_key}:target:{index}"
            candidate = session.execute(
                select(HistoricalFinancialCandidate).where(
                    HistoricalFinancialCandidate.interpretation_id == interpretation.id,
                    HistoricalFinancialCandidate.extractor_version == extractor_version,
                    HistoricalFinancialCandidate.span_text == span,
                )
            ).scalars().first()
            if candidate is None:
                candidate = HistoricalFinancialCandidate(
                    interpretation_id=interpretation.id,
                    field_type="TARGET",
                    value_json={"value": target["price"], "index": index, "percentage": target.get("percentage")},
                    normalized_value=target["price"],
                    span_text=span,
                    confidence_score=Decimal("1.0000"),
                    status="CANDIDATE",
                    extractor_version=extractor_version,
                    provenance_json={"actor_type": "USER_CORRECTION", "actor_user_id": requested_by_user_id, "source_receipt_id": receipt.id, "policy": self.CORRECTION_METHOD, "index": index},
                    review_status="ACCEPTED",
                    review_note="Explicit user correction",
                )
                session.add(candidate)
                session.flush()
            chain.setdefault("TARGET", []).append(candidate.id)

        draft = session.execute(
            select(HistoricalRecommendationDraft)
            .where(HistoricalRecommendationDraft.revision_id == revision.id, HistoricalRecommendationDraft.draft_kind == "NEW_RECOMMENDATION")
            .order_by(HistoricalRecommendationDraft.id.desc())
        ).scalars().first()
        if draft is None:
            raise HistoricalWebIntakeError("Historical item has no recommendation draft")
        draft.evidence_chain_json = {**chain, "correction_policy": self.CORRECTION_METHOD}
        draft.status = "ACCEPTED" if not missing else "REVIEW_REQUIRED"
        draft.confidence_score = Decimal("1.0000") if not missing else Decimal("0")
        draft.override_json = {"actor_type": "USER_CORRECTION", "actor_user_id": requested_by_user_id, "fields": canonical, "idempotency_key": key}
        draft.review_note = "Explicit user correction; not owner review"
        receipt_metadata = {
            **metadata,
            "correction_history_partial": bool(metadata.get("correction_history_partial") or applied_keys
                or (metadata.get("last_correction") and not metadata.get("correction_history_recorded"))),
            "correction_history_recorded": True,
            "historical_preview": self._json_safe(projection),
            "semantic_projection": self._json_safe(projection),
            "last_correction": {"actor_type": "USER_CORRECTION", "actor_user_id": requested_by_user_id, "at": datetime.now(timezone.utc).isoformat()},
        }
        receipt.metadata_json = receipt_metadata
        batch_metadata = dict(batch.metadata_json or {})
        batch_metadata["last_user_correction_at"] = datetime.now(timezone.utc).isoformat()
        batch_metadata["result_status"] = "PARTIAL_CHANGE"
        batch.metadata_json = batch_metadata
        changes = {name: {"before": previous.get(name), "after": canonical.get(name)}
                   for name in sorted(fields) if fields[name] is not None and previous.get(name) != canonical.get(name)}
        session.add(WebCommandAudit(
            idempotency_key=storage_key, actor_user_id=requested_by_user_id,
            command_type=self.CORRECTION_COMMAND, target_type=self.CORRECTION_TARGET, target_id=receipt.id,
            request_hash=request_hash, status="COMPLETED", response_json=self._json_safe({
                "method_version": self.CORRECTION_METHOD,
                "at": receipt_metadata["last_correction"]["at"],
                "changes": changes,
                "note": note,
            }),
        ))
        session.flush()
        return self._batch_response(session, batch)

    def list_batches(self, session: Session, *, requested_by_user_id: int, limit: int = 25) -> dict[str, Any]:
        if not requested_by_user_id:
            raise HistoricalWebIntakeError("requested_by_user_id is required")
        safe_limit = max(1, min(int(limit), 100))
        batches = session.execute(
            select(HistoricalImportBatch)
            .where(HistoricalImportBatch.requested_by_user_id == requested_by_user_id,
                   HistoricalImportBatch.source_kind != PUBLIC_PREVIEW_SOURCE)
            .order_by(HistoricalImportBatch.created_at.desc())
            .limit(safe_limit)
        ).scalars().all()
        return {
            "ok": True,
            "batches": [self._batch_response(session, batch, include_correction_history=False)["batch"] for batch in batches],
        }

    def get_batch(self, session: Session, *, batch_id: int, requested_by_user_id: int) -> dict[str, Any]:
        batch = session.execute(select(HistoricalImportBatch).where(
            HistoricalImportBatch.id == batch_id,
            HistoricalImportBatch.requested_by_user_id == requested_by_user_id,
            HistoricalImportBatch.source_kind != PUBLIC_PREVIEW_SOURCE,
        )).scalar_one_or_none() if requested_by_user_id else None
        if batch is None:
            raise HistoricalWebIntakeError("Historical batch not found")
        return self._batch_response(session, batch)
