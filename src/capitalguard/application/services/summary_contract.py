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
BUCKET_OTHER = "other_unclassified"

LIFECYCLE_BUCKETS = (
    BUCKET_PENDING,
    BUCKET_ACTIVE,
    BUCKET_CLOSED_TARGETS,
    BUCKET_CLOSED_STOP,
    BUCKET_EXPIRED_BEFORE_ENTRY,
    BUCKET_CANCELLED,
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
        return BUCKET_CLOSED_STOP
    if terminal == _TERMINAL_FINAL:
        return BUCKET_CLOSED_TARGETS if _all_targets_hit(record) else BUCKET_CLOSED_STOP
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
    measurable = {"win": 0, "loss": 0, "breakeven": 0, "count": 0}
    not_measurable: dict[str, int] = {}
    bases: set[str] = set()
    target_hits = 0
    target_total = 0
    target_unjudgeable = 0

    for record in records:
        bucket = classify_record(record)
        buckets[bucket] = buckets.get(bucket, 0) + 1
        if bucket == BUCKET_ACTIVE and _has_partial_exit(record):
            active_partial += 1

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

        if bucket in (BUCKET_CLOSED_TARGETS, BUCKET_CLOSED_STOP):
            result = recommendation_recorded_result(record)
            value = result.get("value")
            basis = result.get("basis")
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
            bases.add(str(basis or "UNKNOWN"))
            if sign > 0:
                measurable["win"] += 1
            elif sign < 0:
                measurable["loss"] += 1
            else:
                measurable["breakeven"] += 1  # a true tie is never a loss

    accounted = sum(buckets.values())
    declared_received = received if received is not None else accounted
    unaccounted = int(declared_received) - accounted

    closed_count = buckets[BUCKET_CLOSED_TARGETS] + buckets[BUCKET_CLOSED_STOP]
    ratios_eligible = measurable["count"] >= min_sample
    eligibility = {
        "min_sample": int(min_sample),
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
        "target_hits": {"hit": target_hits, "of": target_total, "unjudgeable": target_unjudgeable},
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
    elif len(bases) != 1:
        r_block = {"availability": "NOT_ELIGIBLE", "reason": "MIXED_BASES"}
    else:
        # C v1: stored records carry no comparable initial-risk series, so an honest total R
        # cannot be computed here; the reason is named instead of showing a partial R.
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
