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

from datetime import datetime, timedelta, timezone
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
BUCKET_CLOSED_MANUAL = "closed_manual"  # any recorded close that is neither a stop close nor all-targets
BUCKET_ADMINISTRATIVE = "administratively_closed"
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
    BUCKET_ADMINISTRATIVE,
    BUCKET_OTHER,
)

# The settled minimum sample before a monitored channel's ratios may be shown (owner-approved
# plan "المحافظ 1/3": نحافظ على حد 10 محسومة قبل إظهار نسب القناة المراقبة).
DEFAULT_MIN_SAMPLE = 10

_TERMINAL_STOP = "SL_HIT"
_TERMINAL_FINAL = "FINAL_CLOSE"
_ACTIVATED = "ACTIVATED"
# MARKET creation is born ACTIVE: it stamps activated_at and records CREATED_ACTIVE, and no
# later path writes ACTIVATED for it (creation_service). Both are recorded activation evidence
# equivalent to ACTIVATED; without them a closed MARKET record fell into expired_before_entry
# and out of the performance denominator (reviewer item 19).
_CREATED_ACTIVE = "CREATED_ACTIVE"
_ACTIVATION_EVENT_TYPES = (_ACTIVATED, _CREATED_ACTIVE)
# A manual cancel of a never-activated PENDING record writes status=CLOSED with this event
# (lifecycle E-M2); it is a cancellation, not an expiry before entry.
_PENDING_CANCELLED = "PENDING_CANCELLED"
# Every recommendation close writes FINAL_CLOSE with the cause in event_data.reason
# (lifecycle _stage_recommendation_close); a stop close - the trailing stop included, whose
# reason is SL_HIT - is claimed from that recorded reason, never guessed from the exit price.
_STOP_CLOSE_REASONS = frozenset({"SL_HIT", "PROFIT_STOP_HIT"})
_TP_HIT_SUFFIX = "_HIT"
_TARGET_STATUSES = {"PENDING", "ACTIVE", "CLOSED", "CANCELLED"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


def _event_types(record: Any) -> list[str]:
    return [str(getattr(e, "event_type", "") or "").upper() for e in _events_of(record)]


def has_activation_evidence(record: Any) -> bool:
    """Recorded activation evidence: an ACTIVATED event, a CREATED_ACTIVE event (MARKET born
    active), or the stamped activated_at. The one definition every denominator consumer uses."""
    if getattr(record, "activated_at", None) is not None:
        return True
    return any(etype in _ACTIVATION_EVENT_TYPES for etype in _event_types(record))


def _terminal_close_reason(record: Any) -> Optional[str]:
    """The recorded cause of the last FINAL_CLOSE (event_data.reason), or None when the stored
    payload carries no readable reason - an unreadable cause is never invented."""
    reason = None
    for event in _events_of(record):
        if str(getattr(event, "event_type", "") or "").upper() != _TERMINAL_FINAL:
            continue
        data = getattr(event, "event_data", None)
        raw = data.get("reason") if isinstance(data, Mapping) else None
        reason = str(raw).strip().upper() if raw else None
    return reason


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
    from capitalguard.domain.administrative_closure import is_administratively_closed
    if is_administratively_closed(record):
        return BUCKET_ADMINISTRATIVE
    # CLOSED: classify by the recorded terminal evidence only.
    if _PENDING_CANCELLED in _event_types(record):
        return BUCKET_CANCELLED  # cancelled before activation: no entry, no market result
    if not has_activation_evidence(record):
        return BUCKET_EXPIRED_BEFORE_ENTRY  # closed without a recorded entry touch
    terminal = _terminal_event_type(record)
    if terminal == _TERMINAL_STOP:
        return BUCKET_CLOSED_STOP  # a stop close is claimed only with SL_HIT evidence
    if terminal == _TERMINAL_FINAL:
        if _terminal_close_reason(record) in _STOP_CLOSE_REASONS:
            # The recorded close cause is the stop (SL_HIT, trailing included) or the profit
            # stop; naming it manual would mislabel a system stop close.
            return BUCKET_CLOSED_STOP
        # FINAL_CLOSE without recorded hits for every target is a manual/other close, named as
        # such; it is never labeled a stop close.
        return BUCKET_CLOSED_TARGETS if _all_targets_hit(record) else BUCKET_CLOSED_MANUAL
    return BUCKET_OTHER  # activated and closed with no terminal event recorded: named, not hidden


def _record_result(record: Any, bucket: str) -> tuple[Any, Optional[str], Optional[str]]:
    """Measured value, basis and named absence for one C record, shared by summaries and ledgers."""
    from decimal import Decimal
    from capitalguard.application.services.result_card_service import recommendation_recorded_result

    if bucket not in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL):
        return None, None, bucket.upper()
    result = recommendation_recorded_result(record)
    value = result.get("value")
    basis = result.get("basis")
    invalid_inputs = False  # per record: never inherited from a previous row
    if value is None and result.get("derive_allowed"):
        # A plain legacy row carries no stored result: derive it in Core from entry/exit
        # with the declared LEGACY_LAST_EXIT basis (same rule as the B card model).
        from capitalguard.domain.financial_metrics import effective_entry, price_return_pct

        exit_price = getattr(record, "exit_price", None)
        base = effective_entry(record)
        side = str(getattr(record, "side", "") or "").upper()
        if exit_price is not None:
            try:
                _base = Decimal(str(getattr(base, "value", base)))
                _exit = Decimal(str(getattr(exit_price, "value", exit_price)))
                values_ok = _base.is_finite() and _exit.is_finite() and _base > 0 and _exit > 0
            except Exception:
                values_ok = False
            # Strict validated inputs: an unknown side or a malformed value must never
            # become a measured zero - the exclusion is named, not hidden.
            invalid_inputs = not (values_ok and side in ("LONG", "SHORT"))
        derivable = exit_price is not None and not invalid_inputs
        if derivable:
            # The strict derivation consumes the validated, unwrapped prices only.
            value = price_return_pct(_base, _exit, side)
            basis = "LEGACY_LAST_EXIT"
    if value is None:
        return None, basis, "INVALID_DERIVATION_INPUT" if invalid_inputs else str(basis or "NO_RESULT")
    try:
        value = Decimal(str(value))
    except Exception:
        return None, basis, "UNPARSABLE_VALUE"
    if not value.is_finite():
        return None, basis, "INVALID_VALUE"
    return value, str(basis or "UNKNOWN"), None


# The closed buckets that enter the measurable performance denominator.
MEASURABLE_CLOSED_BUCKETS = (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL)


def measurable_closed_result(record: Any) -> tuple[str, Any, Optional[str], Optional[str]]:
    """One record's bucket plus its measurable result under this contract - the single
    denominator definition. A consumer ranking analysts by closed results reads exactly the
    population and values the summary contract declares, never a second denominator."""
    bucket = classify_record(record)
    value, basis, reason = _record_result(record, bucket)
    return bucket, value, basis, reason


def summarize_records(
    records: Iterable[Any],
    *,
    scope: Mapping[str, Any],
    received: Optional[int] = None,
    intake: Optional[Mapping[str, int]] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    result_rows: Optional[list] = None,
) -> dict[str, Any]:
    """Build the C summary contract over stored records.

    scope: {"kind": "batch"|"channel"|"analyst", ...} carried verbatim for the renderer.
    received: the declared input count the buckets must reconcile to (defaults to the number of
    classified records plus the intake buckets).
    intake: batch-stage counters {"duplicate": n, "extraction_failed": n, "incomplete": n}; those
    inputs never became recommendations, so they are counted in their own buckets.
    """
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
        # Activation evidence decides the target-hit basis consistently: a record counts only
        # when its activation is recorded, not merely claimed by its status.
        activation_evidence = has_activation_evidence(record)

        at_risk = bucket in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL) or (
            bucket in (BUCKET_ACTIVE, BUCKET_OTHER) and activation_evidence
        )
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

        sign, basis, reason = _record_result(record, bucket)
        if result_rows is not None:
            result_rows.append((bucket, sign, basis, reason))
        if bucket in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL):
            if sign is None:
                not_measurable[reason] = not_measurable.get(reason, 0) + 1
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
    equal_split_scenario: Optional[Mapping[str, Any]] = None,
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
                        "basis": "ACTIVATED_RECORDS", "unit": "TARGETS_OF_ACTIVATED_RECORDS"},
    }
    excluded_admin = buckets.get(BUCKET_ADMINISTRATIVE, 0)
    if excluded_admin:
        outcome["denominator"] = {"count": measurable["count"], "excluded": {BUCKET_ADMINISTRATIVE: excluded_admin}}
    if equal_split_scenario:
        # F: visible, separate, outside the official denominator.
        outcome["equal_split_scenario"] = dict(equal_split_scenario)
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

    if excluded_admin:
        r_block["denominator_exclusions"] = {BUCKET_ADMINISTRATIVE: excluded_admin}
    # Preserve existing zero-count response shape for consumers of the fixed buckets.
    if not excluded_admin:
        buckets.pop(BUCKET_ADMINISTRATIVE, None)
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


_ACTIVATION_EVENTS = ("ACTIVATED", "ENTRY", "ENTRY_HIT")
_STOP_EVENTS = ("SL_HIT", "STOP_HIT", "STOP", "SL", "STOP_LOSS")


def _timeline_types(measurement: Mapping[str, Any]) -> list[str]:
    # One authoritative ordered stream: the engine's timeline. A raw events list is only a
    # fallback when no timeline exists - concatenating both would invent a cross-list order,
    # and the fallback itself is ordered by comparable normalized timestamps, never supplied order.
    stream = list(measurement.get("timeline") or [])
    if not stream:
        from datetime import datetime as _dt, timezone as _tz

        def _event_key(entry: Any) -> tuple:
            parsed = _event_dt(entry)
            return (0, parsed) if parsed is not None else (1, _dt.max.replace(tzinfo=_tz.utc))

        stream = sorted(list(measurement.get("events") or []), key=_event_key)
    types: list[str] = []
    for entry in stream:
        if isinstance(entry, Mapping):
            types.append(str(entry.get("type") or entry.get("event_type") or entry.get("event") or "").upper())
        else:
            types.append(str(entry or "").upper())
    return types


def _event_dt(entry: Any):
    """A comparable normalized timestamp for one event entry, or None when it cannot be proven."""
    from datetime import datetime as _dt, timezone as _tz

    raw = (entry.get("timestamp") or entry.get("event_timestamp")) if isinstance(entry, Mapping) else None
    if not raw:
        return None
    try:
        parsed = _dt.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_tz.utc)


def _has_activation_evidence(measurement: Mapping[str, Any]) -> bool:
    """Recorded activation/entry evidence in the measurement's own timeline: the same rule the
    records path applies, so the target basis is derived consistently from activation evidence."""
    return any(etype in _ACTIVATION_EVENTS for etype in _timeline_types(measurement))


def _has_recorded_stop(measurement: Mapping[str, Any]) -> bool:
    """Recorded SL evidence inside the measurement's own stream; a status label alone never proves
    a stop close (reviewer, same rule as stored records), and the stop must be PROVEN to follow
    the entry: the authoritative engine timeline by position, the raw fallback only by distinct
    comparable timestamps. Missing or tied times withhold the stop claim, never invent it.
    Canonical engine evidence is never altered by this check."""
    timeline = list(measurement.get("timeline") or [])
    if timeline:
        types: list[str] = []
        for entry in timeline:
            if isinstance(entry, Mapping):
                types.append(str(entry.get("type") or entry.get("event_type") or entry.get("event") or "").upper())
            else:
                types.append(str(entry or "").upper())
        entry_at = next((i for i, etype in enumerate(types) if etype in _ACTIVATION_EVENTS), None)
        return entry_at is not None and any(etype in _STOP_EVENTS for etype in types[entry_at + 1:])
    events = list(measurement.get("events") or [])
    relevant = [
        (_event_dt(e), str((e.get("type") or e.get("event_type") or e.get("event") or "") if isinstance(e, Mapping) else (e or "")).upper())
        for e in events
    ]
    relevant = [(dt, etype) for dt, etype in relevant if etype in _ACTIVATION_EVENTS or etype in _STOP_EVENTS]
    activation_times = [dt for dt, etype in relevant if etype in _ACTIVATION_EVENTS]
    stop_times = [dt for dt, etype in relevant if etype in _STOP_EVENTS]
    if not activation_times or not stop_times:
        return False
    if any(dt is None for dt, _ in relevant):
        return False  # EVERY sequence-relevant marker must be readable; a dropped one can fake order
    # Unambiguous terminal order: the latest relevant marker is a stop strictly after the latest
    # activation. A later or tied activation makes the order unproven and the claim is withheld.
    return max(stop_times) > max(activation_times)


def classify_measurement(measurement: Mapping[str, Any]) -> str:
    """Classify one replay measurement dict by its recorded lifecycle status; an unrecognized
    status lands in other_unclassified, never dropped. A stop close additionally requires
    recorded stop evidence, else the close is manual/other, named as such."""
    status = str(measurement.get("status") or "").upper()
    if status == "CLOSED_STOP" and not _has_recorded_stop(measurement):
        return BUCKET_CLOSED_MANUAL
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
    _scenario_values: list = []

    for measurement in measurements:
        _sc = measurement.get("equal_split_scenario")
        if not isinstance(_sc, Mapping):
            _rc = measurement.get("result_contract")
            _sc = _rc.get("equal_split_scenario") if isinstance(_rc, Mapping) else None
        if isinstance(_sc, Mapping) and _sc.get("pnl_pct") is not None:
            try:
                _v = Decimal(str(_sc["pnl_pct"]))
            except Exception:
                _v = None
            if _v is not None and _v.is_finite():
                _scenario_values.append(_v)
        bucket = classify_measurement(measurement)
        buckets[bucket] = buckets.get(bucket, 0) + 1

        at_risk = bucket in (BUCKET_ACTIVE, BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL,
                             BUCKET_OTHER) and _has_activation_evidence(measurement)
        if at_risk:
            targets = list(measurement.get("targets") or [])
            if not targets:
                target_unjudgeable += 1
            else:
                target_total += len(targets)
                target_hits += sum(1 for t in targets if isinstance(t, Mapping) and t.get("hit"))

        # A nonfinite realized share is invalid evidence, screened BEFORE the contract derivation
        # (the derivation itself refuses to carry it) and before any comparison.
        realized_raw = measurement.get("realized_pct")
        nonfinite_share = False
        if realized_raw is not None:
            try:
                nonfinite_share = not Decimal(str(realized_raw)).is_finite()
            except (InvalidOperation, ValueError):
                nonfinite_share = True
        contract = measurement.get("result_contract")
        if not isinstance(contract, Mapping) or "availability" not in contract:
            contract = None if nonfinite_share else measurement_contract(measurement)
        availability = "INVALID_VALUE" if nonfinite_share else str((contract or {}).get("availability") or "")
        raw_value = (contract or {}).get("value_exact") or (contract or {}).get("value")
        # Only complete, finite MEASURED outcomes count (reviewer): partial realized-only results
        # and incomplete allocations are named exclusions, never inside the measured total.
        if availability == "MEASURED" and contract.get("complete") is not True:
            realized = contract.get("realized_exact") or measurement.get("realized_pct")
            try:
                from decimal import Decimal as _D
                availability = "PARTIAL_REALIZED_ONLY" if realized is not None and _D(str(realized)) < 100 else "INCOMPLETE_ALLOCATION"
            except (InvalidOperation, ValueError):
                availability = "INCOMPLETE_ALLOCATION"

        if bucket == BUCKET_ACTIVE:
            realized = measurement.get("realized_pct")
            try:
                realized_value = Decimal(str(realized)) if realized is not None else None
            except (InvalidOperation, ValueError):
                realized_value = None  # malformed realized share: not partial, never a crash
            if realized_value is not None and realized_value.is_finite() and realized_value > 0:
                # a nonfinite share is invalid evidence, screened before any comparison
                active_partial += 1
            continue
        if bucket not in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL):
            # A non-closed record with an explicit non-measured availability is still named
            # (e.g. NO_MEASUREMENT): visible as an exclusion, never silently dropped.
            if bucket == BUCKET_OTHER and availability and availability != "MEASURED":
                not_measurable[availability] = not_measurable.get(availability, 0) + 1
            continue
        if availability != "MEASURED" or raw_value in (None, ""):
            not_measurable[availability or "NO_RESULT"] = not_measurable.get(availability or "NO_RESULT", 0) + 1
            continue
        try:
            sign = Decimal(str(raw_value))
        except (InvalidOperation, ValueError):
            not_measurable["UNPARSABLE_VALUE"] = not_measurable.get("UNPARSABLE_VALUE", 0) + 1
            continue
        if not sign.is_finite():
            not_measurable["INVALID_VALUE"] = not_measurable.get("INVALID_VALUE", 0) + 1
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

    _scenario = None
    if _scenario_values:
        _scenario = {"pnl_pct": str((sum(_scenario_values) / len(_scenario_values)).quantize(Decimal("0.01"))),
                     "count": len(_scenario_values), "basis": "EQUAL_SPLIT_ASSUMED_MEAN",
                     "outside_denominator": True}
    return _build_contract(
        scope=scope, received=received, buckets=buckets, measurable=measurable,
        not_measurable=not_measurable, target_hits=target_hits, target_total=target_total,
        target_unjudgeable=target_unjudgeable, active_partial=active_partial, min_sample=min_sample,
        equal_split_scenario=_scenario,
    )


def summarize_batch(
    session: Any,
    batch_id: int,
    *,
    items: Iterable[Mapping[str, Any]],
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """The C contract for one historical import batch, read-only from stored rows and the
    canonical progression items (auto_progression), whose item["measurement"] is the Phase A
    engine measurement attached by the forwarding service - never raw replay JSON.

    Intake buckets come from the receipts' validation_status; outcome buckets and values come
    from the canonical measurements. The declared received count is the batch's receipt total,
    so duplicates, extraction failures and in-progress items reconcile against the source
    instead of disappearing.
    """
    from sqlalchemy import select

    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt

    receipts = list(
        session.execute(
            select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch_id)
        ).scalars().all()
    )
    intake = {BUCKET_DUPLICATE: 0, BUCKET_EXTRACTION_FAILED: 0, BUCKET_INCOMPLETE: 0}
    for receipt in receipts:
        status = str(receipt.validation_status or "").upper()
        if status == "DUPLICATE":
            intake[BUCKET_DUPLICATE] += 1
        elif status.startswith("REJECTED"):
            intake[BUCKET_EXTRACTION_FAILED] += 1
        elif status != "INGESTED":
            intake[BUCKET_INCOMPLETE] += 1  # staged/unknown intake state: needs completion, named

    receipt_status = {r.id: str(r.validation_status or "").upper() for r in receipts}
    measurements: list[Mapping[str, Any]] = []
    pending = 0
    failed = 0
    target_study = 0
    other_items = 0
    unavailable = 0
    item_duplicates = 0
    seen_receipt_ids: set[int] = set()
    for item in items or []:
        rid = item.get("receipt_id")
        # The valid identity is an int alone (bool excluded): every other form - a numeric string
        # included - is a malformed identity and its item enters no bucket, whatever it matches.
        if isinstance(rid, bool) or not isinstance(rid, int):
            continue  # unbound progression (missing/malformed receipt id) never counts
        rstatus = receipt_status.get(rid)
        if rstatus is None:
            continue  # an item naming a receipt outside this batch is never counted here
        if rid in seen_receipt_ids:
            continue  # exactly one outcome per receipt: a repeated item never counts again
        seen_receipt_ids.add(rid)
        # Intake state first: duplicate/rejected/staged receipts were already counted in the
        # intake buckets, so their items never count again - in any marker combination.
        if rstatus != "INGESTED":
            continue
        if item.get("duplicate"):
            # The receipt ingested, but the progression proved it a duplicate of an earlier
            # message: the duplicate bucket is its one bucket.
            item_duplicates += 1
            continue
        status = str(item.get("status") or "").upper()
        measurement = item.get("measurement")
        if isinstance(measurement, Mapping) and measurement.get("status"):
            measurements.append(measurement)
        elif status == "TARGET_STUDY":
            target_study += 1
        elif status in ("REPLAY_FAILED",):
            failed += 1
        elif status in ("REPLAY_PENDING", "REPLAY_NOT_RUN", "NOT_MATERIALIZED", "REPLAY_PARTIAL"):
            pending += 1  # awaiting or partially measured: named as pending, never a failure claim
        elif status in ("FINAL", "REPLAYED", "COMPLETED"):
            unavailable += 1  # finished yet no measurement attached: explicitly unavailable
        else:
            other_items += 1  # unknown item state: visible, never dropped
    # Recovered ingested rows with no progression item at all: explicitly unavailable, named.
    unavailable += sum(
        1 for rid, rstatus in receipt_status.items()
        if rstatus == "INGESTED" and rid not in seen_receipt_ids
    )

    contract = summarize_measurements(
        measurements,
        scope={"kind": "batch", "id": int(batch_id)},
        received=len(receipts),
        intake=intake,
        min_sample=min_sample,
    )
    breakdown = contract["inputs"]["breakdown"]
    if item_duplicates:
        breakdown[BUCKET_DUPLICATE] = breakdown.get(BUCKET_DUPLICATE, 0) + item_duplicates
    breakdown[BUCKET_PENDING] = breakdown.get(BUCKET_PENDING, 0) + pending
    breakdown[BUCKET_MEASUREMENT_FAILED] = breakdown.get(BUCKET_MEASUREMENT_FAILED, 0) + failed
    breakdown[BUCKET_OTHER] = breakdown.get(BUCKET_OTHER, 0) + other_items
    if unavailable:
        breakdown["unavailable"] = breakdown.get("unavailable", 0) + unavailable
    if target_study:
        breakdown["target_study"] = breakdown.get("target_study", 0) + target_study
    contract["inputs"]["accounted"] = sum(breakdown.values())
    contract["inputs"]["unaccounted"] = contract["inputs"]["received"] - contract["inputs"]["accounted"]
    contract["inputs"]["reconciled"] = contract["inputs"]["unaccounted"] == 0
    # Disjoint reasons for the received records excluded from the win-rate denominator.
    # The separate outcome.not_measurable preserves engine reasons where available.
    closed_buckets = {BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL}
    excluded = {bucket: count for bucket, count in breakdown.items() if bucket not in closed_buckets and count}
    measured = contract["outcome"]["measurable"]
    unmeasurable_closed = measured["closed_records"] - measured["count"]
    if unmeasurable_closed:
        excluded["closed_without_measurement"] = unmeasurable_closed
    if contract["inputs"]["unaccounted"] > 0:
        excluded["other_unclassified"] = excluded.get("other_unclassified", 0) + contract["inputs"]["unaccounted"]
    contract["outcome"]["denominator"] = {"count": measured["count"], "excluded": excluded}
    return contract

def analyst_record_scope(
    analyst_id: int, *, window_days: Optional[int] = None, as_of: Optional[datetime] = None,
) -> tuple[Any, dict[str, Any]]:
    """One scoped Recommendation query for C and the private analyst ledger."""
    from sqlalchemy import select

    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection

    query = (
        select(Recommendation)
        .where(
            Recommendation.analyst_id == analyst_id,
            Recommendation.is_shadow.is_(False),
            scalar_recommendation_projection(),
            (Recommendation.native_acceptance_revision.is_(None)
             | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
        )
        .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
    )
    applied_window_days = max(1, int(window_days)) if window_days else None
    created_from = None
    if applied_window_days:
        created_from = (as_of or _utc_now()) - timedelta(days=applied_window_days)
        query = query.where(Recommendation.created_at >= created_from)
    return query, {"kind": "analyst", "id": int(analyst_id), "window_days": window_days,
                   "window_days_applied": applied_window_days,
                   "created_from": created_from.isoformat() if created_from else None}


def summarize_analyst(
    session: Any,
    analyst_id: int,
    *,
    window_days: Optional[int] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
) -> dict[str, Any]:
    """The C contract for an analyst's recommendations; every stored record in scope is counted."""
    query, scope = analyst_record_scope(analyst_id, window_days=window_days)
    return summarize_records(session.execute(query).scalars().all(), scope=scope, min_sample=min_sample)


def list_population_channels(
    session: Any,
    analyst_id: int,
    *,
    asset: Optional[str] = None,
    market: Optional[str] = None,
    window_days: Optional[int] = None,
    as_of: Optional[Any] = None,
) -> list[Any]:
    """The monitored channels linked to an analyst's C contract population - the ONE population
    definition (shadow/projection/native-paper excluded, same normalized filters and cutoff the
    per-channel summary applies), consumed by command selection and summary alike."""
    from sqlalchemy import select

    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection
    from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
    from capitalguard.infrastructure.db.models.recommendation_channel_ref import RecommendationChannelRef

    norm_asset = asset.strip().upper() if asset else None
    norm_market = market.strip() if market else None
    applied_window_days = max(1, int(window_days)) if window_days else None
    effective_as_of = as_of or _utc_now()
    query = (
        select(ChannelCatalog)
        .join(RecommendationChannelRef, RecommendationChannelRef.channel_catalog_id == ChannelCatalog.id)
        .join(Recommendation, Recommendation.id == RecommendationChannelRef.recommendation_id)
        .where(
            Recommendation.analyst_id == analyst_id,
            Recommendation.is_shadow.is_(False),
            scalar_recommendation_projection(),
            (Recommendation.native_acceptance_revision.is_(None)
             | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
        )
        .distinct()
        .order_by(ChannelCatalog.channel_code)
    )
    if norm_asset:
        query = query.where(Recommendation.asset == norm_asset)
    if norm_market:
        query = query.where(Recommendation.market == norm_market)
    if applied_window_days:
        created_from = effective_as_of - timedelta(days=applied_window_days)
        query = query.where(Recommendation.created_at >= created_from)
    return list(session.execute(query).scalars().all())


def summarize_channel(
    session: Any,
    channel_catalog_id: int,
    *,
    analyst_id: Optional[int] = None,
    asset: Optional[str] = None,
    market: Optional[str] = None,
    window_days: Optional[int] = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    as_of: Optional[Any] = None,
) -> dict[str, Any]:
    """The C contract for one monitored channel's recommendations (read-only). The channel scope
    always enforces the settled 10 gate inside the contract."""
    from sqlalchemy import select

    from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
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
            # The same native-paper exclusion the analyst scope and the command selection apply.
            (Recommendation.native_acceptance_revision.is_(None)
             | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
        )
        .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
    )
    # Normalize once, query and declare the same values: the scope echoes the applied filters,
    # never the raw inputs, plus the effective cutoff actually used.
    norm_asset = asset.strip().upper() if asset else None
    norm_market = market.strip() if market else None
    # The requested window and the clamped window actually applied are declared separately:
    # max(1, int(window_days)) decides the cutoff, and the scope shows both.
    applied_window_days = max(1, int(window_days)) if window_days else None
    created_from = None
    if analyst_id is not None:
        query = query.where(Recommendation.analyst_id == analyst_id)
    if norm_asset:
        query = query.where(Recommendation.asset == norm_asset)
    if norm_market:
        query = query.where(Recommendation.market == norm_market)
    if applied_window_days:
        created_from = (as_of or _utc_now()) - timedelta(days=applied_window_days)
        query = query.where(Recommendation.created_at >= created_from)
    records = session.execute(query).scalars().all()
    return summarize_records(
        records,
        scope={"kind": "channel", "id": int(channel_catalog_id), "analyst_id": analyst_id,
               "asset": norm_asset, "market": norm_market, "window_days": window_days,
               "window_days_applied": applied_window_days,
               "created_from": created_from.isoformat() if created_from else None},
        min_sample=min_sample,
    )
