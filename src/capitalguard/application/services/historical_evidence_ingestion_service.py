from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import (
    ChannelCatalog,
    HistoricalForwardReceipt,
    HistoricalImportBatch,
    HistoricalMessageRevision,
    HistoricalSignalEvidence,
)
from capitalguard.infrastructure.db.repository import ParsingRepository

from .channel_audit_scope import PUBLIC_PREVIEW_BATCH_STATUS, PUBLIC_PREVIEW_POLICY, PUBLIC_PREVIEW_SOURCE
from .historical_ai_routing_record import has_usable_read
from .historical_parser_service import HistoricalParserService
from .historical_signal_service import HistoricalSignalService, HistoricalSignalValidationError
from .parsing_service import ParsingService


class HistoricalEvidenceIngestionError(ValueError):
    """Raised when a staged historical batch cannot be ingested safely."""


class HistoricalEvidenceIngestionService:
    """Moves reviewed forwarding receipts into immutable evidence, never live entities."""

    def __init__(self, signal_service: HistoricalSignalService | None = None, parser: HistoricalParserService | None = None):
        self.signal_service = signal_service or HistoricalSignalService()
        self.parser = parser or HistoricalParserService(ParsingService(ParsingRepository))

    def _ensure_replayable_signal(self, session: Session, *, receipt: HistoricalForwardReceipt) -> bool:
        """G5 blocks direct Evidence/Parser → HistoricalSignal materialization.

        Evidence Ingestion records immutable source material only. The sole signal
        writer is G5 and requires an ACCEPTED G4 draft with an auditable chain.
        """
        receipt.metadata_json = {
            **(receipt.metadata_json or {}),
            "g5_materialization": "REQUIRED",
            "legacy_direct_signal_creation": "BLOCKED",
        }
        session.flush()
        return False

    def ensure_replayable_signals(self, session: Session, *, batch_id: int) -> int:
        """Deprecated compatibility method: G5 blocks legacy direct signal backfill."""
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None or batch.status != "EVIDENCE_INGESTED":
            raise HistoricalEvidenceIngestionError("Batch requires evidence ingestion before replay preparation")
        receipts = session.execute(
            select(HistoricalForwardReceipt).where(
                HistoricalForwardReceipt.batch_id == batch_id,
                HistoricalForwardReceipt.validation_status == "INGESTED",
            )
        ).scalars().all()
        for receipt in receipts:
            self._ensure_replayable_signal(session, receipt=receipt)
        session.flush()
        return 0

    def ingest_automatic_forward_receipt(
        self,
        session: Session,
        *,
        batch_id: int,
        receipt: HistoricalForwardReceipt,
        policy_version: str,
    ):
        """Ingest a genuine Telegram forward for historical replay only.

        Canonical sources retain their stronger proof. Other forwards retain
        explicit ``UNVERIFIED_FORWARD`` provenance, but are still replayable;
        replay is informational and never creates live trading state.
        """
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None or receipt.batch_id != batch.id:
            raise HistoricalEvidenceIngestionError("Automatic evidence receipt is not attached to the requested batch")
        metadata = batch.metadata_json or {}
        catalog = session.get(ChannelCatalog, batch.channel_catalog_id) if batch.channel_catalog_id else None
        canonical_source = bool(
            catalog
            and catalog.telegram_channel_id == receipt.source_chat_id
            and metadata.get("claim_status") == "CANONICAL"
            and metadata.get("canonical_channel_catalog_id") in {None, catalog.id}
        )
        if (
            batch.status not in {"STAGING", "DRY_RUN", "EVIDENCE_INGESTED"}
            or batch.source_kind != "TELEGRAM_FORWARD"
            or metadata.get("mode") != "AUTO"
            or receipt.source_chat_id is None
            or receipt.source_message_id is None
            or receipt.source_message_timestamp is None
        ):
            raise HistoricalEvidenceIngestionError("Automatic evidence requires Telegram forward provenance")
        if receipt.validation_status != "STAGED":
            return session.get(HistoricalSignalEvidence, receipt.evidence_id) if receipt.evidence_id else None
        if receipt.source_message_timestamp is None:
            raise HistoricalEvidenceIngestionError("Automatic evidence requires a source timestamp")
        try:
            evidence = self.signal_service.ingest_evidence(
                session,
                source_kind=batch.source_kind,
                batch_id=None,
                channel_catalog_id=batch.channel_catalog_id,
                telegram_channel_id=receipt.source_chat_id,
                telegram_message_id=receipt.source_message_id,
                message_revision=receipt.source_message_revision or 0,
                message_timestamp=receipt.source_message_timestamp,
                raw_text=receipt.raw_text,
                source_uri=(receipt.metadata_json or {}).get("source_uri")
                or f"telegram://{receipt.source_chat_id}/{receipt.source_message_id}",
                ownership_proof_type=(
                    "CANONICAL_SOURCE_POLICY" if canonical_source else "TELEGRAM_FORWARD_PROVENANCE"
                ),
                ownership_proof_ref=f"batch:{batch.id}:policy:{policy_version}",
                metadata={
                    "receipt_id": receipt.id,
                    "automatic": True,
                    "policy_version": policy_version,
                    "source_chat_id": receipt.source_chat_id,
                    "source_trust": "CANONICAL" if canonical_source else "UNVERIFIED_FORWARD",
                    "claim_status": metadata.get("claim_status"),
                },
            )
        except HistoricalSignalValidationError as exc:
            raise HistoricalEvidenceIngestionError(str(exc)) from exc
        evidence.batch_id = batch.id
        receipt.evidence_id = evidence.id
        linked_revisions = session.execute(
            select(HistoricalMessageRevision).where(HistoricalMessageRevision.receipt_id == receipt.id)
        ).scalars().all()
        for revision in linked_revisions:
            revision.evidence_id = evidence.id
        receipt.validation_status = "INGESTED"
        receipt.metadata_json = {
            **(receipt.metadata_json or {}),
            "evidence_id": evidence.id,
            "automatic_policy": policy_version,
            "reviewer_type": "SYSTEM_POLICY",
            "source_trust": "CANONICAL" if canonical_source else "UNVERIFIED_FORWARD",
        }
        self._ensure_replayable_signal(session, receipt=receipt)
        session.flush()
        return evidence

    def ingest_public_audit_receipt(self, session: Session, *, batch: HistoricalImportBatch,
                                    receipt: HistoricalForwardReceipt, revision: HistoricalMessageRevision):
        """Store a public snapshot as unverified and actor-isolated, never as a Telegram forward."""
        metadata = receipt.metadata_json or {}
        if (batch.source_kind != PUBLIC_PREVIEW_SOURCE or batch.status != PUBLIC_PREVIEW_BATCH_STATUS
                or ((batch.metadata_json or {}).get("channel_audit") or {}).get("phase") != "PROCESSING"
                or not batch.requested_by_user_id or receipt.batch_id != batch.id
                or receipt.forwarding_user_id != batch.requested_by_user_id or revision.receipt_id != receipt.id
                or receipt.source_origin_type != "PUBLIC_PREVIEW" or receipt.source_chat_id is not None
                or receipt.source_message_timestamp is None or receipt.source_message_id is None
                or metadata.get("source_verification") != "PUBLIC_PREVIEW_UNVERIFIED"
                or metadata.get("audit_edit_marker") or metadata.get("audit_repost")
                or receipt.validation_status != "STAGED" or not has_usable_read(metadata, receipt.raw_text or "")):
            raise HistoricalEvidenceIngestionError("Public audit snapshot lacks complete scope and reading evidence")
        evidence = self.signal_service.ingest_evidence(
            session, batch_id=batch.id, source_kind=PUBLIC_PREVIEW_SOURCE,
            message_timestamp=receipt.source_message_timestamp, raw_text=receipt.raw_text,
            telegram_message_id=receipt.source_message_id, source_uri=metadata["source_uri"],
            public_preview_receipt_id=receipt.id,
            metadata={"receipt_id": receipt.id, "policy_version": PUBLIC_PREVIEW_POLICY,
                      "source_trust": "UNVERIFIED_PUBLIC_PREVIEW", "ownership_verified": False},
        )
        revision.evidence_id = evidence.id
        receipt.evidence_id = evidence.id
        receipt.validation_status = "INGESTED"
        session.flush()
        return evidence

    def ingest_automatic_canonical_receipt(
        self,
        session: Session,
        *,
        batch_id: int,
        receipt: HistoricalForwardReceipt,
        policy_version: str,
    ):
        """Backward-compatible name for the generic automatic forward policy."""
        return self.ingest_automatic_forward_receipt(
            session,
            batch_id=batch_id,
            receipt=receipt,
            policy_version=policy_version,
        )

    def ingest_reviewed_receipt(
        self,
        session: Session,
        *,
        batch,
        receipt,
        reviewer_user_id: int,
        allow_ingested_batch: bool = False,
    ):
        """Ingest ONE owner-approved STAGED receipt into evidence (the T1 step, shared by the batch loop and the
        deferred auto-ingest T4). Caller guarantees the receipt carries a usable read (has_usable_read).
        allow_ingested_batch is only for the T4 settlement, where the batch already flipped to EVIDENCE_INGESTED
        while this receipt was deferred; the caller proves approval coverage and an unchanged manifest first."""
        try:
            evidence = self.signal_service.ingest_evidence(
                session,
                source_kind=batch.source_kind,
                allow_ingested_batch=allow_ingested_batch,
                batch_id=batch.id,
                channel_catalog_id=batch.channel_catalog_id,
                telegram_channel_id=receipt.source_chat_id,
                telegram_message_id=receipt.source_message_id,
                message_revision=receipt.source_message_revision or 0,
                message_timestamp=receipt.source_message_timestamp,
                raw_text=receipt.raw_text,
                source_uri=(receipt.metadata_json or {}).get("source_uri")
                or (
                    f"telegram://{receipt.source_chat_id}/{receipt.source_message_id}"
                    if receipt.source_chat_id is not None and receipt.source_message_id is not None
                    else f"manual://batch/{batch.id}/receipt/{receipt.id}"
                ),
                ownership_proof_type="OWNER_REVIEW",
                ownership_proof_ref=f"batch:{batch.id}:reviewer:{reviewer_user_id}",
                metadata={
                    "receipt_id": receipt.id,
                    "source_edit_date": receipt.source_edit_date.isoformat() if receipt.source_edit_date else None,
                    "source_reply_to_message_id": receipt.source_reply_to_message_id,
                    "owner_reviewed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except HistoricalSignalValidationError as exc:
            raise HistoricalEvidenceIngestionError(str(exc)) from exc
        receipt.evidence_id = evidence.id
        linked_revisions = session.execute(
            select(HistoricalMessageRevision).where(HistoricalMessageRevision.receipt_id == receipt.id)
        ).scalars().all()
        for revision in linked_revisions:
            revision.evidence_id = evidence.id
        receipt.validation_status = "INGESTED"
        receipt.metadata_json = {
            **(receipt.metadata_json or {}),
            "evidence_id": evidence.id,
            "ingested_by_user_id": reviewer_user_id,
        }
        self._ensure_replayable_signal(session, receipt=receipt)
        return evidence

    def ingest_reviewed_batch(
        self,
        session: Session,
        *,
        batch_id: int,
        reviewer_user_id: int,
    ) -> tuple[int, int, int]:
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None:
            raise HistoricalEvidenceIngestionError("Historical batch does not exist")
        owner_review = (batch.metadata_json or {}).get("owner_review") or {}
        if batch.status == "EVIDENCE_INGESTED":
            created = self.ensure_replayable_signals(session, batch_id=batch_id)
            existing_receipts = session.execute(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)).scalars().all()
            return created, sum(1 for receipt in existing_receipts if receipt.validation_status == "INGESTED"), 0
        if batch.status != "VALIDATED" or owner_review.get("approved") is not True:
            raise HistoricalEvidenceIngestionError("Batch requires approved owner review before evidence ingestion")
        if not reviewer_user_id:
            raise HistoricalEvidenceIngestionError("reviewer_user_id is required")
        receipts = session.execute(
            select(HistoricalForwardReceipt)
            .where(HistoricalForwardReceipt.batch_id == batch_id)
            .order_by(HistoricalForwardReceipt.id)
        ).scalars().all()
        ingested = 0
        skipped = 0
        deferred = 0
        for receipt in receipts:
            if receipt.validation_status != "STAGED":
                skipped += 1
                continue
            if receipt.source_message_timestamp is None:
                skipped += 1
                continue
            if not has_usable_read(receipt.metadata_json, receipt.raw_text):
                # T2: an approved receipt without a usable AI read is never ingested; it moves to an explicit
                # deferred state and the receipt-retry sweeper owns its re-read (no silent state, no loss).
                receipt.metadata_json = {
                    **(receipt.metadata_json or {}),
                    "ai_deferred": {"at": datetime.now(timezone.utc).isoformat(), "content_hash": receipt.content_hash},
                }
                receipt.validation_status = "AWAITING_AI_READ"
                deferred += 1
                continue
            self.ingest_reviewed_receipt(session, batch=batch, receipt=receipt, reviewer_user_id=reviewer_user_id)
            ingested += 1
        batch.metadata_json = {
            **(batch.metadata_json or {}),
            "evidence_ingestion": {
                "ingested": ingested,
                "skipped": skipped,
                "deferred": deferred,
                "ingested_by_user_id": reviewer_user_id,
                "ingested_at": datetime.now(timezone.utc).isoformat(),
            },
        }
        batch.status = "EVIDENCE_INGESTED"
        session.flush()
        return ingested, skipped, deferred
