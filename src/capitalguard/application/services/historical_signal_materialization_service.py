from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import (
    HistoricalFinancialCandidate,
    HistoricalMessageRevision,
    HistoricalRecommendationDraft,
    HistoricalSignal,
    HistoricalSignalMaterialization,
)


class HistoricalSignalMaterializationBlocked(ValueError):
    """Raised when a G4 draft cannot be safely materialized into history."""


class HistoricalSignalMaterializationService:
    """G5-only writer: materializes accepted drafts, never market outcomes or live entities."""

    REQUIRED_NEW = {"ASSET", "DIRECTION", "ENTRY"}
    UNIQUE_FIELDS = {"ASSET", "DIRECTION", "ENTRY", "STOP_LOSS", "LEVERAGE", "RISK_PERCENT", "MARKET"}

    @staticmethod
    def _with_local_package_shares(raw_text, target_values):
        """The regex candidates carry no per-target share (close_percent 0). When the deterministic parser read a full set of
        shares from the message itself (every target has one, summing to 100) and its target prices are the same ones,
        the shares are the source's own allocation: keep them even if a model reading disagrees (that stays a note)."""
        return target_values  # rules reader stopped (owner 50594998): allocations never come from it
        try:
            from capitalguard.application.services.historical_parser_service import HistoricalParserService
            from capitalguard.application.services.parsing_service import ParsingService
            from capitalguard.infrastructure.db.repository import ParsingRepository
            local = HistoricalParserService(ParsingService(ParsingRepository)).parse(raw_text or "")
            lt = (local.data or {}).get("targets") or []
            if not lt or any(not isinstance(t, dict) for t in lt):
                return target_values
            shares = [Decimal(str(t.get("close_percent") or 0)) for t in lt]
            prices = [Decimal(str(t["price"])) for t in lt]
            mine = [Decimal(str(t["price"])) for t in target_values]
            if prices != mine or len(set(prices)) != len(prices):
                return target_values   # different targets, or duplicate prices (the engine drops those, shares would not sum to 100)
            if any(x <= 0 for x in shares) or abs(sum(shares) - Decimal(100)) > Decimal("0.1"):
                return target_values
            return [{**t, "close_percent": float(shares[i]), "pct_observed": True} for i, t in enumerate(target_values)]
        except Exception as exc:  # never block a materialization on the optional share read
            logging.getLogger(__name__).warning("package_share_read_failed error_type=%s", type(exc).__name__)
            return target_values

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        if value is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SOURCE_TIMESTAMP_MISSING")
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    @staticmethod
    def _flatten_candidate_ids(chain: dict[str, Any] | None) -> list[int]:
        values: list[Any] = []
        for item in (chain or {}).values():
            values.extend(item if isinstance(item, list) else [item])
        return sorted({int(item) for item in values if isinstance(item, int) or (isinstance(item, str) and item.isdigit())})

    @staticmethod
    def _candidate_value(candidate: HistoricalFinancialCandidate):
        value = candidate.value_json
        if isinstance(value, dict) and "value" in value:
            return value["value"]
        return value if value is not None else candidate.normalized_value

    def materialize(self, session: Session, *, draft_id: int) -> HistoricalSignal:
        existing = session.execute(
            select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.draft_id == draft_id)
        ).scalar_one_or_none()
        if existing is not None:
            return existing.signal

        draft = session.get(HistoricalRecommendationDraft, draft_id)
        if draft is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND")
        if draft.status != "ACCEPTED":
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_ACCEPTED")
        parent_materialization = None
        if draft.related_draft_id is not None:
            parent_materialization = session.execute(
                select(HistoricalSignalMaterialization).where(
                    HistoricalSignalMaterialization.draft_id == draft.related_draft_id
                )
            ).scalar_one_or_none()
            if parent_materialization is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:LIFECYCLE_PARENT_MATERIALIZATION_REQUIRED")
        revision = session.get(HistoricalMessageRevision, draft.revision_id)
        if revision is None or revision.message_id is None or revision.evidence_id is None:
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:PROVENANCE_INCOMPLETE")
        source_timestamp = self._utc(revision.source_timestamp) if revision.source_timestamp is not None else None
        from capitalguard.application.services.claimed_post_time import SOURCE_FORWARD, SOURCE_TEXT, claimed_post_time
        if source_timestamp is not None:
            # Telegram's original message time is always the simulation start.
            decision_time, decision_time_source = source_timestamp, SOURCE_FORWARD
        else:
            claimed_time = claimed_post_time(revision.raw_text, None)
            if claimed_time is None:
                raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SOURCE_TIMESTAMP_MISSING")
            decision_time, decision_time_source = claimed_time, SOURCE_TEXT

        from capitalguard.application.services.historical_single_truth import single_truth_record, projection_from_record
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
        st_record = single_truth_record(session, revision.receipt_id, HistoricalForwardReceipt)
        st_projection = projection_from_record(st_record, {}, None) if st_record is not None else None
        if st_projection is not None and st_projection.get("status") != "SUCCESS":
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:SINGLE_TRUTH_REVIEW_REQUIRED")

        candidate_ids = self._flatten_candidate_ids(draft.evidence_chain_json)
        candidates = session.execute(
            select(HistoricalFinancialCandidate).where(HistoricalFinancialCandidate.id.in_(candidate_ids))
        ).scalars().all() if candidate_ids else []
        if candidate_ids and len(candidates) != len(candidate_ids):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CANDIDATE_PROVENANCE_INCOMPLETE")
        if st_record is None and any(item.status != "CANDIDATE" or item.review_status != "ACCEPTED" for item in candidates):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:CANDIDATE_NOT_ACCEPTED")

        by_field: dict[str, list[HistoricalFinancialCandidate]] = {}
        for item in candidates:
            by_field.setdefault(item.field_type, []).append(item)
        conflicting_fields = {
            field
            for field, items in by_field.items()
            if field in self.UNIQUE_FIELDS
            and len({str(self._candidate_value(item)) for item in items}) > 1
        }
        if conflicting_fields and st_projection is None:
            fields = ",".join(sorted(conflicting_fields))
            raise HistoricalSignalMaterializationBlocked(
                f"MATERIALIZATION_BLOCKED:CANDIDATE_CONFLICT:{fields}"
            )
        if st_projection is None and draft.draft_kind == "NEW_RECOMMENDATION" and not self.REQUIRED_NEW.issubset(by_field):
            raise HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:REQUIRED_CANDIDATE_MISSING")

        values = {field: self._candidate_value(items[0]) for field, items in by_field.items()}
        target_values = []
        for index, candidate in enumerate(by_field.get("TARGET", []), start=1):
            value = self._candidate_value(candidate)
            if isinstance(value, dict):
                target_values.append({
                    "price": value.get("price", value.get("value", value.get("target"))),
                    "close_percent": value.get("close_percent", value.get("percentage", 0)),
                    "index": value.get("index", index),
                })
            else:
                target_values.append({"price": value, "close_percent": 0, "index": index})
        if st_projection is None:
            target_values = self._with_local_package_shares(revision.raw_text, target_values)
        stated_market = str(values["MARKET"]) if "MARKET" in values else None
        if stated_market is None:
            # The market the message itself stated (EXPLICIT) lives only in the semantic projection, not in a candidate.
            projection = (draft.evidence_chain_json or {}).get("semantic_materialization") or {}
            resolution = projection.get("market_resolution") or {}
            canonical_market = (projection.get("canonical") or {}).get("market")
            if canonical_market and str(resolution.get("source") or "").upper() in {"EXPLICIT", "INFERRED_FROM_LEVERAGE"}:
                stated_market = str(canonical_market).strip().upper()
        if st_projection is not None:
            # The stored AI reading is the only value source. Regex candidates remain provenance, never inputs to G5.
            r = st_record["reading"]
            values = {"ASSET": r.get("asset"), "DIRECTION": r.get("side"), "ENTRY": r.get("entry"),
                      "STOP_LOSS": r.get("stop_loss")}
            levels = r.get("target_levels") or [{"price": value, "pct": None} for value in r.get("targets") or []]
            target_values = [{"price": level["price"], "close_percent": float(level["pct"]) if level.get("pct") is not None else 0,
                              "pct_observed": level.get("pct") is not None, "index": i}
                             for i, level in enumerate(levels, 1)]
            stated_market = r.get("market")
        signal = parent_materialization.signal if parent_materialization else HistoricalSignal(
            public_ref=f"HIST-G5-{draft.id:012d}",
            evidence_id=revision.evidence_id,
            asset=str(values["ASSET"]) if "ASSET" in values else None,
            side=str(values["DIRECTION"]) if "DIRECTION" in values else None,
            entry=Decimal(str(values["ENTRY"])) if "ENTRY" in values else None,
            stop_loss=Decimal(str(values["STOP_LOSS"])) if "STOP_LOSS" in values else None,
            targets=target_values,
            market=stated_market,
            decision_timestamp=decision_time,
            status="MATERIALIZED",
            trust_tier="UNVERIFIED",
            confidence_score=Decimal(str(draft.confidence_score or 0)),
            eligible_for_ranking=False,
        )
        try:
            if parent_materialization is None:
                session.add(signal)
                session.flush()
            materialization = HistoricalSignalMaterialization(
                draft_id=draft.id,
                signal_id=signal.id,
                related_materialization_id=parent_materialization.id if parent_materialization else None,
                revision_id=revision.id,
                evidence_id=revision.evidence_id,
                materialization_kind=draft.draft_kind,
                source_timestamp=decision_time,
                provenance_json={
                    "draft_id": draft.id,
                    "candidate_ids": candidate_ids,
                    "revision_id": revision.id,
                    "canonical_message_id": revision.message_id,
                    "evidence_id": revision.evidence_id,
                    "source_timestamp": source_timestamp.isoformat() if source_timestamp is not None else None,
                    "decision_time_source": decision_time_source,
                    "decision_timestamp": decision_time.isoformat(),
                },
            )
            session.add(materialization)
            session.flush()
        except IntegrityError:
            session.rollback()
            materialized = session.execute(
                select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.draft_id == draft_id)
            ).scalar_one_or_none()
            if materialized is None:
                raise
            return materialized.signal
        return signal
