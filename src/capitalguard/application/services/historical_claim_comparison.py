"""Read-only comparison of admitted channel claims to reviewed originals."""
from __future__ import annotations

from datetime import timezone
import re

from sqlalchemy import select

from capitalguard.domain.coverage import interval_delta
from capitalguard.infrastructure.db.models import (
    HistoricalCanonicalMessage, HistoricalForwardReceipt, HistoricalMessageRelationship,
    HistoricalMessageRevision, HistoricalReplayRun, HistoricalSignalEvent, HistoricalSignalMaterialization,
)
from .closed_result import classify_closed_result

_TARGET_HIT = re.compile(r"(?im)^\s*(?:TP\s*(\d{1,2})?\s+hit|target\s+(?:hit|reached)|(?:تم\s+تحقيق|تحقق)\s+الهدف)\s*[.!]?\s*$")


def _utc(dt):
    return None if dt is None else dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def compare_claim_to_reviewed_original(session, *, receipt: HistoricalForwardReceipt, owner_id: int, source_chat_id: int) -> dict | None:
    """Never compare against the claim's own levels, same numbers, or a guessed link."""
    text = receipt.raw_text or ""
    target_hit = _TARGET_HIT.search(text)
    reported = classify_closed_result(text)
    if not target_hit and not reported:
        return None
    if (receipt.forwarding_user_id != owner_id or receipt.source_chat_id != source_chat_id
            or receipt.source_origin_type != "CHANNEL" or not receipt.source_message_id):
        return None
    unlinked = {"status": "ORIGINAL_NOT_VERIFIED"}
    claim_time = _utc(receipt.source_message_timestamp)
    if claim_time is None:
        return unlinked
    source_id = session.scalar(select(HistoricalCanonicalMessage.id).where(
        HistoricalCanonicalMessage.source_kind == "TELEGRAM",
        HistoricalCanonicalMessage.source_chat_id == source_chat_id,
        HistoricalCanonicalMessage.external_message_id == receipt.source_message_id,
    ))
    if not source_id:
        return unlinked
    links = session.scalars(select(HistoricalMessageRelationship.target_message_id).where(
        HistoricalMessageRelationship.source_message_id == source_id,
        HistoricalMessageRelationship.relationship_type.in_(("CLAIMS_RESULT_FOR", "EXPLICIT_REPLY")),
        HistoricalMessageRelationship.review_status == "ACCEPTED",
        HistoricalMessageRelationship.reviewed_by_user_id == owner_id,
        HistoricalMessageRelationship.reviewed_at.is_not(None),
    )).all()
    targets = set(links) - {source_id}
    if len(targets) != 1:
        return unlinked
    # Require the original as received by the same owner in this study, never
    # borrow a canonical revision that belonged to another owner or batch.
    originals = session.execute(select(HistoricalMessageRevision.id, HistoricalMessageRevision.source_edit_date,
                                        HistoricalForwardReceipt.source_message_timestamp).join(
        HistoricalCanonicalMessage, HistoricalCanonicalMessage.id == HistoricalMessageRevision.message_id,
    ).join(HistoricalForwardReceipt, HistoricalForwardReceipt.id == HistoricalMessageRevision.receipt_id).where(
        HistoricalCanonicalMessage.id == next(iter(targets)),
        HistoricalCanonicalMessage.source_kind == "TELEGRAM",
        HistoricalCanonicalMessage.source_chat_id == source_chat_id,
        HistoricalForwardReceipt.source_chat_id == source_chat_id,
        HistoricalForwardReceipt.source_message_id == HistoricalCanonicalMessage.external_message_id,
        HistoricalForwardReceipt.source_origin_type == "CHANNEL",
        HistoricalForwardReceipt.forwarding_user_id == owner_id,
        HistoricalForwardReceipt.batch_id == receipt.batch_id,
        HistoricalForwardReceipt.validation_status.in_(("STAGED", "INGESTED")),
    )).all()
    versions = [(rid, _utc(edit or stamped)) for rid, edit, stamped in originals]
    versions = [(rid, instant) for rid, instant in versions if instant is not None and instant < claim_time]
    if not versions:
        return unlinked
    latest_at = max(instant for _, instant in versions)
    latest = [rid for rid, instant in versions if instant == latest_at]
    unavailable = {"status": "ORIGINAL_COMPARISON_UNAVAILABLE"}
    if len(latest) != 1:
        return unavailable
    run = session.scalars(select(HistoricalReplayRun).join(
        HistoricalSignalMaterialization, HistoricalSignalMaterialization.id == HistoricalReplayRun.materialization_id,
    ).where(
        HistoricalSignalMaterialization.revision_id == latest[0],
        HistoricalSignalMaterialization.materialization_kind != "USER_CORRECTED_RECOMMENDATION",
        HistoricalSignalMaterialization.materialization_kind == "NEW_RECOMMENDATION",
    ).order_by(HistoricalReplayRun.id.desc()).limit(1)).first()
    if (run is None or run.status != "COMPLETED" or run.coverage_status != "FULL" or run.ambiguity_status != "NONE"
            or not run.dataset_hash or run.interval not in ("1m", "3m", "5m")):
        return unavailable
    result = run.result_json or {}
    if (result.get("activation_risk") or result.get("entry_ambiguity") or result.get("approximate_coarse_candles")
            or not target_hit):
        # A reported percentage is not equal merely because a simulated return
        # has the same sign. Fee, leverage, share and unit basis are not proved.
        return unavailable
    events = session.scalars(select(HistoricalSignalEvent).where(HistoricalSignalEvent.replay_run_id == run.id)).all()
    activates = [_utc(e.event_timestamp) for e in events if e.event_type == "ACTIVATED" and e.replay_status == "VERIFIED"]
    if len(activates) != 1 or activates[0] is None:
        return unavailable
    dt = interval_delta(run.interval)
    expected = f"TP{int(target_hit.group(1))}" if target_hit.group(1) else None
    for event in events:
        instant = _utc(event.event_timestamp)
        if (not re.fullmatch(r"TP[1-9]\d*", event.event_type) or (expected and event.event_type != expected)
                or event.replay_status != "VERIFIED" or instant is None or instant <= activates[0] or instant + dt > claim_time):
            continue
        return {"status": "ORIGINAL_CONFIRMS_TARGET"}
    # A strict terminal stop in clean evidence before the claim can contradict
    # an asserted hit, but only if all events are verified and no same-bar hit
    # could precede activation or stop. Otherwise show no comparable verdict.
    stops = [_utc(e.event_timestamp) for e in events if e.event_type == "SL"]
    if (len(stops) == 1 and stops[0] is not None and activates[0] < stops[0] and stops[0] + dt <= claim_time
            and all(e.replay_status == "VERIFIED" for e in events)
            and not any(re.fullmatch(r"TP[1-9]\d*", e.event_type) for e in events)):
        # G6's stop-first legacy OHLC fallback can hide a hit in the stop bar.
        # Never use a pessimistic assumption as a definitive mismatch.
        stop = next(e for e in events if e.event_type == "SL")
        order_proof = (stop.event_data or {}).get("candle_rule")
        if order_proof in ("ORDERED_TRADES", "VERIFIED_EVENT"):
            return {"status": "ORIGINAL_DOES_NOT_CONFIRM_TARGET"}
    return unavailable
