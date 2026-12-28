from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import (
    Channel,
    ChannelCatalog,
    HistoricalImportBatch,
    HistoricalForwardReceipt,
    HistoricalShadowChannel,
    TemporalForwardDecision,
)

from .historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
from .forward_intake_router import ForwardIntakeRouter
from .historical_signal_service import HistoricalSignalService, HistoricalSignalValidationError
from .temporal_normalizer import TemporalNormalizer

log = logging.getLogger(__name__)



_STOP_CTX = r"(?:stop(?:\s*loss)?|\bsl\b|invalid\w*|fails?|وقف|ستوب|الوقف|يفشل|ويفشل|فشل)"
_CLOSE_TF = r"(?:يومي|اسبوعي|أسبوعي|شهري|اسبوع|أسبوع|يوم|شهر|4h)"
_CLOSE_DIR = r"(?:فوق|أعلى|اعلى|تحت|أسفل|اسفل|بتحت|above|below|under|over)"
# A close CONDITION inside a stop ("stop on a daily close below X", "وقف ... إغلاق يومي تحت X"). Narrow on purpose:
# English only the noun "close" (never "closed") after a stop word; Arabic only with a stop word in the same clause or a
# timeframe word. "تم إغلاق الصفقة ...", "Trade closed above entry" and similar stay real CLOSE events.


SHADOW_LOCK_WAIT_MS = 3000


def _is_postgres(session: Session) -> bool:
    try:
        return session.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


_LOCK_TIMEOUT_VALUE = re.compile(r"^\d+(?:ms|s|min|h|d)?$")


def _short_lock_wait(session: Session) -> str | None:
    """Narrow lock_timeout for the shadow-row wait; return the previous
    transaction-local value so it can be restored exactly.

    RESET lock_timeout would restore the session DEFAULT (0 = no limit),
    silently discarding the bounded lock_timeout the transaction began
    with (10s) and letting a later lock wait run to statement_timeout."""
    if not _is_postgres(session):
        return None
    previous = session.execute(text("SHOW lock_timeout")).scalar()
    session.execute(text(f"SET LOCAL lock_timeout = {int(SHADOW_LOCK_WAIT_MS)}"))
    return str(previous) if previous is not None else None


def _restore_lock_wait(session: Session, previous: str | None = None) -> None:
    if not _is_postgres(session):
        return
    if not getattr(session, "is_active", True):
        # The shadow flush failed (e.g. lock timeout) and the transaction
        # is aborted: SET LOCAL would raise PendingRollbackError and mask
        # the original error the caller must see. Nothing to restore --
        # the transaction-local value is discarded with the rollback.
        return
    if previous is not None and _LOCK_TIMEOUT_VALUE.match(previous.strip()):
        session.execute(text(f"SET LOCAL lock_timeout = '{previous.strip()}'"))
    else:
        # Previous value unprovable (SHOW returned nothing usable):
        # restore the bounded transaction default this codebase sets at
        # transaction begin, never RESET to the unlimited default.
        from capitalguard.infrastructure.db.base import LOCK_TIMEOUT_MS

        session.execute(text(f"SET LOCAL lock_timeout = {int(LOCK_TIMEOUT_MS)}"))

@dataclass(frozen=True)
class DiscoveredSource:
    telegram_channel_id: int | None
    title: str | None
    username: str | None
    canonical_catalog_id: int | None
    shadow_channel_id: int | None
    claim_status: str


class FrictionlessIngestionService:
    """Direct historical intake facade; never creates live trading entities."""

    SOURCE_KIND = "TELEGRAM_FORWARD"
    AUTO_MODE = "AUTO"

    def __init__(
        self,
        forwarding_service: HistoricalForwardingService | None = None,
        signal_service: HistoricalSignalService | None = None,
    ):
        self.forwarding_service = forwarding_service or HistoricalForwardingService()
        self.signal_service = signal_service or HistoricalSignalService()
        self.temporal_normalizer = TemporalNormalizer()
        self.forward_router = ForwardIntakeRouter()

    @staticmethod
    def _chat_id(value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return None

    def discover_source(
        self,
        session: Session,
        *,
        telegram_channel_id: Any,
        title: str | None,
        username: str | None,
        discovered_by_user_id: int | None,
    ) -> DiscoveredSource:
        channel_id = self._chat_id(telegram_channel_id)
        if channel_id is None:
            return DiscoveredSource(None, title, username, None, None, "UNVERIFIED")

        catalog = session.execute(
            select(ChannelCatalog).where(ChannelCatalog.telegram_channel_id == channel_id)
        ).scalar_one_or_none()
        if catalog is not None:
            if title and not catalog.title:
                catalog.title = title[:255]
            return DiscoveredSource(
                channel_id,
                catalog.title or title,
                username,
                catalog.id,
                None,
                "CANONICAL",
            )

        # The shadow-channel row is shared by every forward from one source. The bot handles several forwards on ONE event
        # loop with this synchronous session: a second forward waiting for the row lock that the first (suspended on an
        # await, transaction still open) holds would freeze the whole loop forever. Wait at most a few seconds, then fail
        # (the handler's retry path runs it again) instead of blocking the loop.
        _previous_lock_wait = _short_lock_wait(session)
        try:
            return self._discover_shadow(session, channel_id, title, username, discovered_by_user_id)
        finally:
            _restore_lock_wait(session, _previous_lock_wait)

    def _discover_shadow(self, session, channel_id, title, username, discovered_by_user_id):
        shadow = session.execute(
            select(HistoricalShadowChannel).where(
                HistoricalShadowChannel.telegram_channel_id == channel_id
            )
        ).scalar_one_or_none()
        now = datetime.now(timezone.utc)
        if shadow is None:
            shadow = HistoricalShadowChannel(
                telegram_channel_id=channel_id,
                title=(title or "")[:255] or None,
                username=(username or "")[:255] or None,
                claim_status="UNCLAIMED",
                discovered_by_user_id=discovered_by_user_id,
                first_seen_at=now,
                last_seen_at=now,
                sample_count=0,
                metadata_json={"discovery_source": "DIRECT_FORWARD"},
            )
            session.add(shadow)
            session.flush()
        else:
            if title:
                shadow.title = title[:255]
            if username:
                shadow.username = username[:255]
            shadow.last_seen_at = now
        shadow.sample_count = int(shadow.sample_count or 0) + 1
        session.flush()
        return DiscoveredSource(
            channel_id,
            shadow.title or title,
            shadow.username or username,
            None,
            shadow.id,
            shadow.claim_status or "UNCLAIMED",
        )

    def preauthorized_study_source(self, session: Session, *, message: ForwardedMessageInput, lock: bool = False) -> DiscoveredSource | None:
        """Read the active explicit /link_channel binding; never discover or register a source here."""
        channel_id = self._chat_id(message.source_chat_id)
        if message.source_origin_type != "CHANNEL" or channel_id is None or not message.source_message_id or not message.forwarding_user_id:
            return None
        statement = select(ChannelCatalog.id).join(Channel, Channel.channel_catalog_id == ChannelCatalog.id).where(
            Channel.analyst_id == message.forwarding_user_id, Channel.telegram_channel_id == channel_id,
            Channel.is_active.is_(True), ChannelCatalog.telegram_channel_id == channel_id, ChannelCatalog.is_active.is_(True),
        )
        if lock:
            statement = statement.with_for_update(of=Channel)
        catalog_id = session.scalar(statement)
        return DiscoveredSource(channel_id, None, None, catalog_id, None, "CANONICAL") if catalog_id is not None else None

    def stage_preauthorized_clean_analysis(self, session: Session, *, message: ForwardedMessageInput):
        from .historical_channel_classification import ANALYSIS_WITHOUT_NUMBERS, CLASSIFIED_ONLY, classify_message

        if classify_message(message.raw_text, has_media=bool((message.metadata or {}).get("media")))["kind"] != ANALYSIS_WITHOUT_NUMBERS:
            return None
        source = self.preauthorized_study_source(session, message=message, lock=True)
        if source is None or message.source_message_timestamp is None:
            return None
        existing = session.scalars(select(HistoricalForwardReceipt).join(
            HistoricalImportBatch, HistoricalImportBatch.id == HistoricalForwardReceipt.batch_id,
        ).where(
            HistoricalForwardReceipt.forwarding_user_id == message.forwarding_user_id,
            HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
            HistoricalForwardReceipt.source_chat_id == source.telegram_channel_id,
            HistoricalForwardReceipt.source_message_id == message.source_message_id,
            HistoricalForwardReceipt.source_message_revision == message.source_message_revision,
            HistoricalForwardReceipt.validation_status == CLASSIFIED_ONLY,
        ).order_by(HistoricalForwardReceipt.id).limit(1)).first()
        if existing is not None:
            return existing
        with session.begin_nested() as savepoint:
            batch = self.start_or_reuse_auto_batch(session, source=source, requested_by_user_id=message.forwarding_user_id)
            batch.metadata_json = dict(batch.metadata_json, expected_source_chat_id=source.telegram_channel_id,
                                       discovery_source="PREAUTHORIZED_PRIVATE_STUDY")
            receipt = self.forwarding_service.stage_clean_analysis(session, batch_id=batch.id, message=message)
            if receipt is None:
                savepoint.rollback()
                return None
        return receipt

    def start_or_reuse_auto_batch(
        self,
        session: Session,
        *,
        source: DiscoveredSource,
        requested_by_user_id: int,
        existing_batch_id: int | None = None,
    ) -> HistoricalImportBatch:
        if existing_batch_id and source.telegram_channel_id is not None:  # unknown sources never share a batch
            existing = session.execute(select(HistoricalImportBatch).where(
                HistoricalImportBatch.id == existing_batch_id,
                HistoricalImportBatch.requested_by_user_id == requested_by_user_id,
            )).scalar_one_or_none()
            existing_source = (existing.metadata_json or {}).get("source_chat_id") if existing else None
            if (existing is not None and existing.status == "STAGING"
                    and (existing.metadata_json or {}).get("mode") == self.AUTO_MODE):
                if self._chat_id(existing_source) == source.telegram_channel_id:
                    return existing

        metadata = {
            "mode": self.AUTO_MODE,
            "intake_status": "STAGING",
            "source_chat_id": source.telegram_channel_id,
            "source_title": source.title,
            "source_username": source.username,
            "claim_status": source.claim_status,
            "shadow_channel_id": source.shadow_channel_id,
            "canonical_channel_catalog_id": source.canonical_catalog_id,
            "debounce_seconds": 3,
            "discovery_source": "DIRECT_FORWARD",
        }
        batch = self.signal_service.create_import_batch(
            session,
            source_kind=self.SOURCE_KIND,
            manifest=[],
            channel_catalog_id=source.canonical_catalog_id,
            requested_by_user_id=requested_by_user_id,
            metadata=metadata,
        )
        batch.status = "STAGING"
        session.flush()
        return batch

    @staticmethod
    def _model_relation(payload: dict[str, Any]) -> tuple[str, str] | None:
        """Temporal relation from the model's meaning fields (step 1 of the model-decides plan: the model says what
        the post IS). Returns None when the reading carries no meaning fields; the interim regex fallback then runs.
        A full plan with CLOSED still becomes an ordinary recommendation one layer down (D25), so passing CLOSE
        through here is safe."""
        event = str(payload.get("event_kind") or "").strip().upper()
        kind = str(payload.get("message_kind") or "").strip().upper()
        if event == "TARGET_HIT":
            return "TARGET_HIT", "TARGET_HIT"
        if event == "CLOSED":
            return "CLOSE", "CLOSE"
        if event == "LIVE_UPDATE":
            return "AMENDMENT", "AMENDMENT"
        if event == "INITIAL":
            return "INITIAL_SIGNAL", "INITIAL_SIGNAL"
        if kind == "CLOSED_REPORT":
            return "CLOSE", "CLOSE"
        if kind == "UPDATE":
            return "AMENDMENT", "AMENDMENT"
        if kind:
            return "INITIAL_SIGNAL", "INITIAL_SIGNAL"
        return None


    @staticmethod
    def _metadata_time(metadata: dict[str, Any], key: str) -> datetime | None:
        value = metadata.get(key)
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def temporal_metadata_for_message(
        self,
        message: ForwardedMessageInput,
        *,
        parsed_payload: dict[str, Any] | None = None,
        current_price: Any = None,
        market_data_available: bool = False,
        market_snapshot_time: datetime | None = None,
    ) -> dict[str, Any]:
        payload = parsed_payload or {}
        model_relation = self._model_relation(payload) if payload else None
        if model_relation is not None:
            relation_name, event_kind = model_relation
        else:
            # The text regex fallback is deleted (removal plan 59996907): the model decides what the post IS. A reading
            # with no meaning fields at all keeps the old fall-through default and is logged so it stays visible.
            relation_name, event_kind = "INITIAL_SIGNAL", "INITIAL_SIGNAL"
            log.info("temporal relation defaulted to INITIAL_SIGNAL: the reading carried no meaning fields")
        metadata = dict(message.metadata or {})
        received_time = self._metadata_time(metadata, "receiver_date") or datetime.now(timezone.utc)
        temporal = self.temporal_normalizer.normalize(
            source_time=message.source_message_timestamp,
            received_time=received_time,
            ingested_time=datetime.now(timezone.utc),
            event_time=message.source_message_timestamp if relation_name != "INITIAL_SIGNAL" else None,
            edit_time=message.source_edit_date,
            source_origin_type=message.source_origin_type,
            source_chat_id=message.source_chat_id,
            source_message_id=message.source_message_id,
            source_message_revision=message.source_message_revision,
        )
        relation = relation_name
        plan = self.forward_router.plan(
            temporal=temporal,
            parsed_payload=payload,
            current_price=current_price,
            event_kind=event_kind,
            timeline_relation=relation,
            market_data_available=market_data_available,
            edited_after_market=bool(
                temporal.edit_time
                and temporal.event_time
                and temporal.edit_time > temporal.event_time
            ),
        )
        decision_payload = plan.decision.as_dict()
        decision_payload["route"] = plan.route.value
        decision_payload["creates_live_entity"] = plan.creates_live_entity
        decision_payload["creates_historical_candidate"] = plan.creates_historical_candidate
        decision_payload["appends_timeline_event"] = plan.appends_timeline_event
        return {
            "event_kind": event_kind,
            "timeline_relation": relation,
            "temporal_decision": decision_payload,
            "market_as_of": temporal.effective_market_as_of.isoformat()
            if temporal.effective_market_as_of
            else None,
            "market_snapshot": {
                "available": bool(market_data_available and current_price is not None),
                "current_price": str(current_price) if current_price is not None else None,
                "captured_at": (market_snapshot_time or datetime.now(timezone.utc)).isoformat(),
            },
        }

    def record_temporal_decision(
        self,
        session: Session,
        *,
        message: ForwardedMessageInput,
        temporal_metadata: dict[str, Any],
    ) -> TemporalForwardDecision:
        existing = session.execute(
            select(TemporalForwardDecision).where(
                TemporalForwardDecision.receiver_chat_id == message.receiver_chat_id,
                TemporalForwardDecision.receiver_message_id == message.receiver_message_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        decision = temporal_metadata.get("temporal_decision") or {}
        received_time = self._metadata_time(dict(message.metadata or {}), "receiver_date")
        temporal = self.temporal_normalizer.normalize(
            source_time=message.source_message_timestamp,
            received_time=received_time,
            ingested_time=datetime.now(timezone.utc),
            event_time=message.source_message_timestamp
            if temporal_metadata.get("event_kind") != "INITIAL_SIGNAL"
            else None,
            edit_time=message.source_edit_date,
            source_origin_type=message.source_origin_type,
            source_chat_id=message.source_chat_id,
            source_message_id=message.source_message_id,
            source_message_revision=message.source_message_revision,
        )
        price_validity = decision.get("price_validity")
        record = TemporalForwardDecision(
            receiver_chat_id=message.receiver_chat_id,
            receiver_message_id=message.receiver_message_id,
            source_chat_id=message.source_chat_id,
            source_message_id=message.source_message_id,
            source_message_revision=message.source_message_revision,
            source_time=temporal.source_time,
            event_time=temporal.event_time,
            received_time=temporal.received_time,
            ingested_time=temporal.ingested_time,
            edit_time=temporal.edit_time,
            mode=decision.get("mode", "UNVERIFIED_TIME"),
            route=decision.get("route", "QUARANTINE"),
            timeline_relation=decision.get("timeline_relation", temporal_metadata.get("timeline_relation", "UNRELATED")),
            confidence=decision.get("confidence", "0"),
            price_validity_score=price_validity,
            age_seconds=decision.get("age_seconds"),
            replay_readiness=decision.get("replay_readiness", "0"),
            reason_codes=decision.get("reason_codes", []),
            metadata_json={
                "event_kind": temporal_metadata.get("event_kind"),
                "market_as_of": temporal_metadata.get("market_as_of"),
                "market_snapshot": temporal_metadata.get("market_snapshot"),
                "source_origin_type": message.source_origin_type,
            },
        )
        session.add(record)
        session.flush()
        return record

    def stage_owned_direct_intake(
        self, session: Session, *, message: ForwardedMessageInput, existing_batch_id: int | None = None,
        parsed_payload: dict[str, Any] | None = None, current_price: Any = None,
        market_data_available: bool = False, market_snapshot_time: datetime | None = None,
        preauthorized_study: bool = False,
    ) -> tuple[HistoricalImportBatch, HistoricalForwardReceipt, bool]:
        """One owner-scoped storage effect; a committed redelivery does not create a second batch."""
        if not message.forwarding_user_id:
            raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified")
        if _is_postgres(session):
            # A synchronous wait here could freeze the Telegram event loop while
            # the first transaction awaits downstream work. Fail retryably instead.
            import hashlib
            key = int.from_bytes(hashlib.sha256(
                f"historical-receiver:{message.receiver_chat_id}:{message.receiver_message_id}".encode(),
            ).digest()[:8], "big", signed=True)
            if not session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}):
                raise HistoricalSignalValidationError("Historical intake is already in progress; retry the same message")
        row = session.execute(select(HistoricalForwardReceipt, HistoricalImportBatch).join(
            HistoricalImportBatch, HistoricalForwardReceipt.batch_id == HistoricalImportBatch.id,
        ).where(
            HistoricalForwardReceipt.forwarding_user_id == message.forwarding_user_id,
            HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
            HistoricalForwardReceipt.receiver_chat_id == message.receiver_chat_id,
            HistoricalForwardReceipt.receiver_message_id == message.receiver_message_id,
        )).one_or_none()
        if row is not None:
            first, batch = row
            match = self.forwarding_service._existing_stage_receipt(
                session, batch=batch, message=message, source_chat_id=self._chat_id(message.source_chat_id),
                revision=max(0, int(message.source_message_revision or 0)),
                content_hash=self.forwarding_service._source_content_hash(message.raw_text, dict(message.metadata or {})),
                origin_type=str(message.source_origin_type or "UNKNOWN").upper(),
            )
            if match is not first or (batch.metadata_json or {}).get("mode") != self.AUTO_MODE:
                raise HistoricalSignalValidationError("Forwarding receipt identity could not be verified")
            return batch, first, False
        with session.begin_nested():
            details = message.metadata or {}
            if preauthorized_study:
                if existing_batch_id is None:
                    source = self.preauthorized_study_source(session, message=message, lock=True)
                else:
                    owned = session.execute(select(HistoricalImportBatch).where(
                        HistoricalImportBatch.id == existing_batch_id,
                        HistoricalImportBatch.requested_by_user_id == message.forwarding_user_id,
                        HistoricalImportBatch.source_kind == self.SOURCE_KIND,
                        HistoricalImportBatch.status == "STAGING",
                    ).with_for_update()).scalar_one_or_none()
                    frozen = (owned.metadata_json or {}) if owned else {}
                    channel_id = self._chat_id(message.source_chat_id)
                    source = DiscoveredSource(channel_id, None, None, owned.channel_catalog_id,
                                              frozen.get("shadow_channel_id"), frozen.get("claim_status") or "UNCLAIMED") if (
                        owned is not None and channel_id is not None and frozen.get("mode") == self.AUTO_MODE
                        and self._chat_id(frozen.get("source_chat_id")) == channel_id and message.source_origin_type == "CHANNEL"
                    ) else None
                if source is None:
                    raise HistoricalSignalValidationError("Private study source is not preauthorized")
                message = replace(message, metadata={k: v for k, v in details.items() if k in {"receiver_date", "intake_mode"}})
            else:
                source = self.discover_source(
                    session, telegram_channel_id=message.source_chat_id, title=details.get("source_title"),
                    username=details.get("source_username"), discovered_by_user_id=message.forwarding_user_id,
                )
            batch = self.start_or_reuse_auto_batch(
                session, source=source, requested_by_user_id=message.forwarding_user_id, existing_batch_id=existing_batch_id,
            )
            if preauthorized_study and existing_batch_id is None:
                batch.metadata_json = dict(batch.metadata_json, discovery_source="PREAUTHORIZED_PRIVATE_STUDY")
            receipt = self.stage_direct_message(
                session, batch_id=batch.id, message=message, parsed_payload=parsed_payload, current_price=current_price,
                market_data_available=market_data_available, market_snapshot_time=market_snapshot_time,
            )
        return batch, receipt, receipt.receiver_message_id == message.receiver_message_id

    def stage_direct_message(
        self,
        session: Session,
        *,
        batch_id: int,
        message: ForwardedMessageInput,
        parsed_payload: dict[str, Any] | None = None,
        current_price: Any = None,
        market_data_available: bool = False,
        market_snapshot_time: datetime | None = None,
    ):
        batch = session.get(HistoricalImportBatch, batch_id)
        if batch is None:
            raise ValueError("Automatic historical batch does not exist")
        if batch.requested_by_user_id != message.forwarding_user_id:
            raise ValueError("Automatic historical batch identity could not be verified")
        metadata = dict(batch.metadata_json or {})
        metadata["expected_source_chat_id"] = metadata.get("source_chat_id")
        metadata["max_records"] = metadata.get("max_records", 500)
        temporal_metadata = self.temporal_metadata_for_message(
            message,
            parsed_payload=parsed_payload,
            current_price=current_price,
            market_data_available=market_data_available,
            market_snapshot_time=market_snapshot_time,
        )
        message = replace(message, metadata={**(message.metadata or {}), **metadata, **temporal_metadata})
        # Receipt ownership and its constraints arbitrate first; a valid source
        # duplicate with a fresh receiver does not create a disconnected trace.
        with session.begin_nested():
            batch.metadata_json = metadata
            receipt = self.forwarding_service.stage_message(session, batch_id=batch_id, message=message)
            if receipt.receiver_message_id == message.receiver_message_id:
                self.record_temporal_decision(session, message=message, temporal_metadata=temporal_metadata)
        return receipt

    def preview(self, session: Session, *, batch_id: int):
        return self.forwarding_service.preview_batch(session, batch_id=batch_id)
