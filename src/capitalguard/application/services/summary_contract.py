"""C: one Core-owned summary contract for a batch, a channel, or an analyst (owner 153857997).

Scope: ملخص الدفعة والقناة والمحلل بمقامات معلنة وعدّ يفسر كل مدخل بما فيه المكرر وفشل
الاستخراج و«نشطة»، واحترام حد 10 محسومة للقناة المراقبة.

Rules implemented here (binding controls 1-3 of 153857997 and evaluation item 4 of 153273711):
- every input lands in exactly one named bucket; an unrecognized state is surfaced in
  "other_unclassified", never dropped from the count;
- the reconciliation invariant is explicit: sum(buckets) == received, otherwise the contract
  declares the unaccounted count instead of balancing silently;
- no percentage without its denominator; win/loss/breakeven are counted over measurable closed
  records only, a breakeven is never a loss;
- target hits (x of N targets) are reported separately from win x of y measurable closed, with
  the count of targets that cannot be judged;
- ratios are gated: below the settled minimum sample (10 for a monitored channel) no ratio is
  shown, only the raw counts and the reason;
- no overall R unless every included closed record is measurable and shares one result basis;
  any partial figure carries its own denominator; nothing here is a capital/portfolio return.

Read-only: this module never writes, never edits events, and never recomputes a stored result
differently; per-record results come from result_card_service.recommendation_recorded_result
(the B semantics) so every interface shows the same Core value.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional

# Lifecycle buckets for stored records. Every value is a fixed, documented vocabulary.
BUCKET_DUPLICATE = "duplicate"
BUCKET_EXTRACTION_FAILED = "extraction_failed"
BUCKET_INCOMPLETE = "incomplete"
BUCKET_PENDING = "pending"
BUCKET_ACTIVE = "active"
BUCKET_CLOSED_TARGETS = "closed_targets"
BUCKET_CLOSED_STOP = "closed_stop"
BUCKET_EXPIRED_BEFORE_ENTRY = "expired_before_entry"
BUCKET_CANCELLED = "cancelled"
BUCKET_MEASUREMENT_FAILED = "measurement_failed"
BUCKET_CLOSED_MANUAL = "closed_manual"  # any recorded close that is neither SL_HIT nor all-targets
BUCKET_OTHER = "other_unclassified"

LIFECYCLE_BUCKETS = (
    BUCKET_PENDING,
    BUCKET_ACTIVE,
    BUCKET_CLOSED_TARGETS,
    BUCKET_CLOSED_STOP,
    BUCKET_EXPIRED_BEFORE_ENTRY,
    BUCKET_CANCELLED,
    BUCKET_MEASUREMENT_FAILED,
    BUCKET_CLOSED_MANUAL,
    BUCKET_OTHER,
)

# The settled minimum sample before a monitored channel's ratios may be shown (owner-approved
# plan "المحافظ 1/3": نحافظ على حد 10 محسومة قبل إظهار نسب القناة المراقبة).
DEFAULT_MIN_SAMPLE = 10

_TERMINAL_STOP = "SL_HIT"
_TERMINAL_FINAL = "FINAL_CLOSE"
_ACTIVATED = "ACTIVATED"
_TP_HIT_SUFFIX = "_HIT"
_TARGET_STATUSES = {"PENDING", "ACTIVE", "CLOSED", "CANCELLED"}


def _status_of(record: Any) -> str:
    status = getattr(record, "status", None)
    value = getattr(status, "value", status)
    return str(value or "").upper()


def _events_of(record: Any) -> list[Any]:
    events = list(getattr(record, "events", None) or ())
    return sorted(
        events,
        key=lambda e: (
            getattr(e, "event_timestamp", None) is None,
            str(getattr(e, "event_timestamp", None) or ""),
            getattr(e, "id", 0) or 0,
        ),
    )


def _terminal_event_type(record: Any) -> Optional[str]:
    """The last terminal event in recorded order (SL_HIT or FINAL_CLOSE); partial target hits are
    milestones, never a close reason (same conservative rule as the B card)."""
    terminal = None
    for event in _events_of(record):
        etype = str(getattr(event, "event_type", "") or "").upper()
        if etype in (_TERMINAL_STOP, _TERMINAL_FINAL):
            terminal = etype
    return terminal


def _all_targets_hit(record: Any) -> bool:
    """All declared targets carry a recorded TP*_HIT milestone. Missing target data is not a hit."""
    targets = getattr(record, "targets", None)
    t_list = list(targets.values if hasattr(targets, "values") else (targets or []))
    if not t_list:
        return False
    hits = {
        str(getattr(e, "event_type", "") or "").upper()
        for e in _events_of(record)
        if str(getattr(e, "event_type", "") or "").upper().endswith(_TP_HIT_SUFFIX)
    }
    for index, _ in enumerate(t_list, start=1):
        if f"TP{index}_HIT" not in hits:
            return False
    return True


def _has_partial_exit(record: Any) -> bool:
    from capitalguard.application.services.position_returns import _is_partial

    for event in _events_of(record):
        etype = str(getattr(event, "event_type", "") or "")
        if etype == "PARTIAL" or _is_partial(etype):
            return True
    return False


def classify_record(record: Any) -> str:
    """Classify one stored record into exactly one lifecycle bucket. Unknown states are never
    dropped: they land in other_unclassified and stay visible in the count."""
    status = _status_of(record)
    if status not in _TARGET_STATUSES:
        return BUCKET_OTHER
    if status == "CANCELLED":
        return BUCKET_CANCELLED
    if status == "PENDING":
        return BUCKET_PENDING
    if status == "ACTIVE":
        return BUCKET_ACTIVE
    # CLOSED: classify by the recorded terminal evidence only.
    activated = any(
        str(getattr(e, "event_type", "") or "").upper() == _ACTIVATED for e in _events_of(record)
    )
    if not activated:
        return BUCKET_EXPIRED_BEFORE_ENTRY  # closed without a recorded entry touch
    terminal = _terminal_event_type(record)
    if terminal == _TERMINAL_STOP:
        return BUCKET_CLOSED_STOP  # a stop close is claimed only with SL_HIT evidence
    if terminal == _TERMINAL_FINAL:
        # FINAL_CLOSE without recorded hits for every target is a manual/other close, named as
        # such; it is never labeled a stop close.
        return BUCKET_CLOSED_TARGETS if _all_targets_hit(record) else BUCKET_CLOSED_MANUAL
    return BUCKET_OTHER  # activated and closed with no terminal event recorded: named, not hidden


def summarize_records(
    records: Iterable[Any],
    *,
    scope: Mapping[str, Any],
    received: Optional[int] = None,
    intake: Optional[Mapping[str, int]] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """Build the C summary contract over stored records.

    scope: {"kind": "batch"|"channel"|"analyst", ...} carried verbatim for the renderer.
    received: the declared input count the buckets must reconcile to (defaults to the number of
    classified records plus the intake buckets).
    intake: batch-stage counters {"duplicate": n, "extraction_failed": n, "incomplete": n}; those
    inputs never became recommendations, so they are counted in their own buckets.
    """
    from capitalguard.application.services.result_card_service import recommendation_recorded_result

    records = list(records)
    intake_counts = {
        BUCKET_DUPLICATE: int((intake or {}).get(BUCKET_DUPLICATE, 0) or 0),
        BUCKET_EXTRACTION_FAILED: int((intake or {}).get(BUCKET_EXTRACTION_FAILED, 0) or 0),
        BUCKET_INCOMPLETE: int((intake or {}).get(BUCKET_INCOMPLETE, 0) or 0),
    }

    buckets: dict[str, int] = {name: 0 for name in LIFECYCLE_BUCKETS}
    buckets.update(intake_counts)
    active_partial = 0
    measurable = {"win": 0, "loss": 0, "breakeven": 0, "count": 0, "basis_mix": {}}
    not_measurable: dict[str, int] = {}
    target_hits = 0
    target_total = 0
    target_unjudgeable = 0

    for record in records:
        bucket = classify_record(record)
        buckets[bucket] = buckets.get(bucket, 0) + 1
        if bucket == BUCKET_ACTIVE and _has_partial_exit(record):
            active_partial += 1

        at_risk = bucket in (BUCKET_ACTIVE, BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL)
        if at_risk:
            # Only actually activated records enter the target-hit basis; pending, cancelled and
            # expired-before-entry targets were never at risk and never inflate the denominator.
            targets = getattr(record, "targets", None)
            t_list = list(targets.values if hasattr(targets, "values") else (targets or []))
            hits = {
                str(getattr(e, "event_type", "") or "").upper()
                for e in _events_of(record)
                if str(getattr(e, "event_type", "") or "").upper().endswith(_TP_HIT_SUFFIX)
            }
            if not t_list:
                target_unjudgeable += 1
            else:
                target_total += len(t_list)
                target_hits += sum(1 for i in range(1, len(t_list) + 1) if f"TP{i}_HIT" in hits)

        if bucket in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL):
            result = recommendation_recorded_result(record)
            value = result.get("value")
            basis = result.get("basis")
            if value is None and result.get("derive_allowed"):
                # A plain legacy row carries no stored result: derive it in Core from entry/exit
                # with the declared LEGACY_LAST_EXIT basis (same rule as the B card model).
                from capitalguard.domain.financial_metrics import effective_entry, price_return_pct

                exit_price = getattr(record, "exit_price", None)
                base = effective_entry(record)
                if exit_price is not None and base is not None:
                    value = price_return_pct(base, exit_price, getattr(record, "side", "LONG"))
                    basis = "LEGACY_LAST_EXIT"
            if value is None:
                reason = str(basis or "NO_RESULT")
                not_measurable[reason] = not_measurable.get(reason, 0) + 1
                continue
            try:
                from decimal import Decimal

                sign = Decimal(str(value))
            except Exception:
                not_measurable["UNPARSABLE_VALUE"] = not_measurable.get("UNPARSABLE_VALUE", 0) + 1
                continue
            measurable["count"] += 1
            basis_key = str(basis or "UNKNOWN")
            measurable["basis_mix"][basis_key] = measurable["basis_mix"].get(basis_key, 0) + 1
            if sign > 0:
                measurable["win"] += 1
            elif sign < 0:
                measurable["loss"] += 1
            else:
                measurable["breakeven"] += 1  # a true tie is never a loss

    return _build_contract(
        scope=scope, received=received, buckets=buckets, measurable=measurable,
        not_measurable=not_measurable, target_hits=target_hits, target_total=target_total,
        target_unjudgeable=target_unjudgeable, active_partial=active_partial, min_sample=min_sample,
    )


def _build_contract(
    *,
    scope: Mapping[str, Any],
    received: Optional[int],
    buckets: dict[str, int],
    measurable: dict[str, int],
    not_measurable: dict[str, int],
    target_hits: int,
    target_total: int,
    target_unjudgeable: int,
    active_partial: int,
    min_sample: int,
) -> dict[str, Any]:
    # The settled 10 gate applies to the monitored-channel scope; batch/analyst ratios are shown
    # with their declared denominator. Enforced here so no caller can forget or misuse it.
    is_channel = str(scope.get("kind") or "") == "channel"
    # A monitored channel always enforces the settled 10, whatever a caller passes.
    effective_min = max(int(min_sample), DEFAULT_MIN_SAMPLE) if is_channel else 1
    gate = "MONITORED_CHANNEL_MIN" if is_channel else "DECLARED_DENOMINATOR"
    accounted = sum(buckets.values())
    declared_received = received if received is not None else accounted
    unaccounted = int(declared_received) - accounted

    closed_count = (buckets.get(BUCKET_CLOSED_TARGETS, 0) + buckets.get(BUCKET_CLOSED_STOP, 0)
                    + buckets.get(BUCKET_CLOSED_MANUAL, 0))
    ratios_eligible = measurable["count"] >= effective_min
    eligibility = {
        "min_sample": effective_min,
        "gate": gate,
        "measurable_count": measurable["count"],
        "ratios_shown": ratios_eligible,
        "reason": None if ratios_eligible else "SAMPLE_BELOW_MINIMUM",
    }

    outcome: dict[str, Any] = {
        "measurable": {
            **measurable,
            "closed_records": closed_count,
            "win_rate_pct": None,  # only computed when eligible; never a bare number
            "sum_price_return_pct": None,  # sum of trade price returns is NOT a capital return
        },
        "not_measurable": not_measurable,
        "target_hits": {"hit": target_hits, "of": target_total, "unjudgeable": target_unjudgeable,
                        "basis": "ACTIVATED_RECORDS"},
    }
    if ratios_eligible and measurable["count"]:
        # Win rate over measurable closed only, with its denominator declared next to it.
        outcome["measurable"]["win_rate_pct"] = round(100.0 * measurable["win"] / measurable["count"], 2)

    # Overall R is shown only when every closed record is measurable and shares one basis;
    # anything else is declared NOT_ELIGIBLE with its reason, never a partial-looking total.
    if closed_count == 0 or measurable["count"] == 0:
        r_block = {"availability": "NOT_ELIGIBLE", "reason": "NO_MEASURABLE_CLOSED"}
    elif measurable["count"] != closed_count or not_measurable:
        r_block = {"availability": "NOT_ELIGIBLE", "reason": "INCOMPLETE_RESULTS"}
    else:
        # C v1: no comparable initial-risk series is aggregated here, so an honest total R
        # cannot be computed; the reason is named instead of showing a partial R.
        r_block = {"availability": "NOT_ELIGIBLE", "reason": "RISK_SERIES_NOT_STORED"}

    return {
        "contract": "summary_c_v1",
        "scope": dict(scope),
        "inputs": {
            "received": int(declared_received),
            "accounted": accounted,
            "reconciled": unaccounted == 0,
            "unaccounted": unaccounted,
            "breakdown": buckets,
        },
        "active_partial": active_partial,
        "outcome": outcome,
        "eligibility": eligibility,
        "r_multiple": r_block,
    }


_MEASUREMENT_BUCKET = {
    "CLOSED_TARGETS": BUCKET_CLOSED_TARGETS,
    "CLOSED_STOP": BUCKET_CLOSED_STOP,
    "NOT_ENTERED": BUCKET_EXPIRED_BEFORE_ENTRY,
    "OPEN": BUCKET_ACTIVE,
}


def classify_measurement(measurement: Mapping[str, Any]) -> str:
    """Classify one replay measurement dict by its recorded lifecycle status; an unrecognized
    status lands in other_unclassified, never dropped."""
    status = str(measurement.get("status") or "").upper()
    return _MEASUREMENT_BUCKET.get(status, BUCKET_OTHER)


def summarize_measurements(
    measurements: Iterable[Mapping[str, Any]],
    *,
    scope: Mapping[str, Any],
    received: Optional[int] = None,
    intake: Optional[Mapping[str, int]] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """Build the C contract over replay measurement dicts (the batch/simulation track).

    Each measurement carries the A result contract (result_contract) or is passed through
    measurement_contract here; availability decides measurability, never a bare pnl field.
    """
    from decimal import Decimal, InvalidOperation

    from capitalguard.domain.result_contract import measurement_contract

    measurements = list(measurements)
    intake_counts = {
        BUCKET_DUPLICATE: int((intake or {}).get(BUCKET_DUPLICATE, 0) or 0),
        BUCKET_EXTRACTION_FAILED: int((intake or {}).get(BUCKET_EXTRACTION_FAILED, 0) or 0),
        BUCKET_INCOMPLETE: int((intake or {}).get(BUCKET_INCOMPLETE, 0) or 0),
    }
    buckets: dict[str, int] = {name: 0 for name in LIFECYCLE_BUCKETS}
    buckets.update(intake_counts)
    active_partial = 0
    measurable = {"win": 0, "loss": 0, "breakeven": 0, "count": 0, "basis_mix": {}}
    not_measurable: dict[str, int] = {}
    target_hits = 0
    target_total = 0
    target_unjudgeable = 0

    for measurement in measurements:
        bucket = classify_measurement(measurement)
        buckets[bucket] = buckets.get(bucket, 0) + 1

        at_risk = bucket in (BUCKET_ACTIVE, BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP)
        if at_risk:
            targets = list(measurement.get("targets") or [])
            if not targets:
                target_unjudgeable += 1
            else:
                target_total += len(targets)
                target_hits += sum(1 for t in targets if isinstance(t, Mapping) and t.get("hit"))

        contract = measurement.get("result_contract")
        if not isinstance(contract, Mapping) or "availability" not in contract:
            contract = measurement_contract(measurement)
        availability = str(contract.get("availability") or "")
        raw_value = contract.get("value_exact") or contract.get("value")

        if bucket == BUCKET_ACTIVE:
            realized = measurement.get("realized_pct")
            try:
                if realized is not None and Decimal(str(realized)) > 0:
                    active_partial += 1
            except (InvalidOperation, ValueError):
                pass
            continue
        if bucket not in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP):
            continue  # replay vocabulary has no manual-close status
        if availability not in ("MEASURED", "PARTIAL_REALIZED_ONLY") or raw_value in (None, ""):
            not_measurable[availability or "NO_RESULT"] = not_measurable.get(availability or "NO_RESULT", 0) + 1
            continue
        try:
            sign = Decimal(str(raw_value))
        except (InvalidOperation, ValueError):
            not_measurable["UNPARSABLE_VALUE"] = not_measurable.get("UNPARSABLE_VALUE", 0) + 1
            continue
        measurable["count"] += 1
        basis_key = str(contract.get("basis") or "MEASURED")
        measurable["basis_mix"][basis_key] = measurable["basis_mix"].get(basis_key, 0) + 1
        if sign > 0:
            measurable["win"] += 1
        elif sign < 0:
            measurable["loss"] += 1
        else:
            measurable["breakeven"] += 1  # a true tie is never a loss

    return _build_contract(
        scope=scope, received=received, buckets=buckets, measurable=measurable,
        not_measurable=not_measurable, target_hits=target_hits, target_total=target_total,
        target_unjudgeable=target_unjudgeable, active_partial=active_partial, min_sample=min_sample,
    )


def summarize_batch(session: Any, batch_id: int, *, min_sample: int = DEFAULT_MIN_SAMPLE) -> dict[str, Any]:
    """The C contract for one historical import batch, read-only from stored rows.

    Intake buckets come from the receipts' validation_status; outcome buckets and values come
    from each ingested receipt's newest replay run, reusing the A measurement contract. The
    declared received count is the batch's receipt total, so duplicates, extraction failures and
    in-progress items reconcile against the source instead of disappearing.
    """
    from sqlalchemy import select

    from capitalguard.infrastructure.db.models.historical_forwarding import (
        HistoricalForwardReceipt, HistoricalMessageRevision, HistoricalSignalMaterialization,
        HistoricalReplayRun,
    )

    receipts = list(
        session.execute(
            select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
        ).scalars().all()
    )
    intake = {BUCKET_DUPLICATE: 0, BUCKET_EXTRACTION_FAILED: 0, BUCKET_INCOMPLETE: 0}
    buckets_extra: dict[str, int] = {}
    measurements: list[Mapping[str, Any]] = []
    pending = 0
    failed = 0
    for receipt in receipts:
        status = str(receipt.validation_status or "").upper()
        if status == "DUPLICATE":
            intake[BUCKET_DUPLICATE] += 1
            continue
        if status.startswith("REJECTED"):
            intake[BUCKET_EXTRACTION_FAILED] += 1
            continue
        if status != "INGESTED":
            intake[BUCKET_INCOMPLETE] += 1  # staged/unknown intake state: needs completion, named
            continue
        revision = session.execute(
            select(HistoricalMessageRevision)
            .where(HistoricalMessageRevision.receipt_id == receipt.id)
            .order_by(HistoricalMessageRevision.revision_number.desc())
        ).scalars().first()
        materialization = None
        if revision is not None:
            materialization = session.execute(
                select(HistoricalSignalMaterialization).where(
                    HistoricalSignalMaterialization.revision_id == revision.id)
            ).scalars().first()
        if materialization is None:
            pending += 1  # ingested but nothing materialized yet: awaiting, not a failure
            continue
        run = session.execute(
            select(HistoricalReplayRun)
            .where(HistoricalReplayRun.materialization_id == materialization.id)
            .order_by(HistoricalReplayRun.id.desc())
        ).scalars().first()
        if run is None:
            pending += 1
            continue
        if str(run.status) in ("FAILED", "REPLAY_FAILED"):
            failed += 1
            continue
        measurements.append(dict(run.result_json or {}))

    contract = summarize_measurements(
        measurements,
        scope={"kind": "batch", "id": int(batch_id)},
        received=len(receipts),
        intake=intake,
        min_sample=min_sample,
    )
    contract["inputs"]["breakdown"][BUCKET_PENDING] += pending
    contract["inputs"]["breakdown"][BUCKET_MEASUREMENT_FAILED] += failed
    contract["inputs"]["accounted"] += pending + failed
    contract["inputs"]["unaccounted"] = contract["inputs"]["received"] - contract["inputs"]["accounted"]
    contract["inputs"]["reconciled"] = contract["inputs"]["unaccounted"] == 0
    return contract


def summarize_analyst(
    session: Any,
    analyst_id: int,
    *,
    window_days: Optional[int] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """The C contract for one analyst's recommendations (read-only). The ratio is shown with its
    declared denominator (analyst scope); the count reconciles every stored record."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection

    query = (
        select(Recommendation)
        .where(
            Recommendation.analyst_id == analyst_id,
            Recommendation.is_shadow.is_(False),
            scalar_recommendation_projection(),
        )
        .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
    )
    if window_days:
        since = datetime.now(timezone.utc) - timedelta(days=max(1, int(window_days)))
        query = query.where(Recommendation.created_at >= since)
    records = session.execute(query).scalars().all()
    return summarize_records(
        records,
        scope={"kind": "analyst", "id": int(analyst_id), "window_days": window_days},
        min_sample=min_sample,
    )


def summarize_channel(
    session: Any,
    channel_catalog_id: int,
    *,
    analyst_id: Optional[int] = None,
    asset: Optional[str] = None,
    market: Optional[str] = None,
    window_days: Optional[int] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """The C contract for one monitored channel's recommendations (read-only). The channel scope
    always enforces the settled 10 gate inside the contract."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import RecommendationChannelRef

    query = (
        select(Recommendation)
        .join(RecommendationChannelRef, RecommendationChannelRef.recommendation_id == Recommendation.id)
        .where(
            RecommendationChannelRef.channel_catalog_id == channel_catalog_id,
            Recommendation.is_shadow.is_(False),
            scalar_recommendation_projection(),
        )
        .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
    )
    if analyst_id is not None:
        query = query.where(Recommendation.analyst_id == analyst_id)
    if asset:
        query = query.where(Recommendation.asset == asset.strip().upper())
    if market:
        query = query.where(Recommendation.market == market.strip())
    if window_days:
        since = datetime.now(timezone.utc) - timedelta(days=max(1, int(window_days)))
        query = query.where(Recommendation.created_at >= since)
    records = session.execute(query).scalars().all()
    return summarize_records(
        records,
        scope={"kind": "channel", "id": int(channel_catalog_id), "analyst_id": analyst_id,
               "asset": asset, "market": market, "window_days": window_days},
        min_sample=min_sample,
    )
