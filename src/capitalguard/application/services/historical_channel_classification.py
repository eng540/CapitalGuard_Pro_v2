"""Read-only policy labels for the existing historical-forwarding study.

The AI extraction is a proposal. These labels use the existing semantic projection
and narrow source-text evidence; neither a label nor a model-supplied outcome is
an authorization to simulate, link a claim, calculate a result, or write effects.
"""
from __future__ import annotations

from collections import Counter
from datetime import timezone
from decimal import Decimal, InvalidOperation
import re

from .closed_result import classify_closed_result

ANALYSIS_WITHOUT_NUMBERS = "ANALYSIS_WITHOUT_NUMBERS"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
CLASSIFIED_ONLY = "CLASSIFIED_ONLY"
TARGET_STUDY = "TARGET_STUDY"
_MISSING = object()
_ANALYSIS = re.compile(r"^\s*(?:market\s+|technical\s+)?(?:analysis|outlook|تحليل|نظرة)(?!\w)", re.I)
_CLAIM = re.compile(r"^\s*(?:tp\s*\d*\s*hit|target\s+(?:hit|reached)|(?:تم\s+تحقيق|تحقق)\s+الهدف)\s*[.!]?\s*$", re.I | re.M)
_TARGET_PERCENT = re.compile(
    r"^\s*(?:[-•]\s*)?(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]\s*[+]?\d+(?:[.٫]\d+)?\s*[%٪]\s*$", re.I | re.M,
)
_STOP = re.compile(r"(?:\b(?:sl|stop(?:\s+loss)?)\b|(?<!\w)(?:ال)?وقف(?!\w)|ستوب)", re.I)
_CATEGORIES = frozenset({ANALYSIS_WITHOUT_NUMBERS, REVIEW_REQUIRED, "COMPLETE", "ENTRY_ZONE", "NO_STATED_STOP", "PERCENT_TARGET", "SUCCESS_CLAIM"})
_ELIGIBLE_RECEIPTS = frozenset({"STAGED", "INGESTED", "DUPLICATE", "AWAITING_AI_READ", CLASSIFIED_ONLY, TARGET_STUDY})


def _positive(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def classify_message(raw_text: str | None, projection: dict | None = None, *, has_media: bool = False) -> dict:
    """Return bounded enum labels only: no text, model scores, IDs or calculated outcomes."""
    text = raw_text or ""
    proposal = projection if isinstance(projection, dict) else {}
    terms = proposal.get("canonical")
    terms = terms if isinstance(terms, dict) else {}
    side = terms.get("side") or terms.get("direction")
    conflicted = bool(proposal.get("conflicting_fields") or proposal.get("semantic_issues"))
    needs_review = bool(proposal.get("reading_needs_review") or proposal.get("reading_provisional"))
    entry = _positive(terms.get("entry"))
    stop = _positive(terms.get("stop_loss"))
    bound = _positive(terms.get("entry_high"))
    targets = terms.get("targets") or []
    prices = [_positive(t.get("price") if isinstance(t, dict) else t) for t in targets] if isinstance(targets, list) else []
    complete_targets = bool(prices) and all(p is not None for p in prices)
    structure = bool(terms.get("asset") and side in ("LONG", "SHORT") and entry is not None)
    limit_prices = [entry] if bound is None else [entry, bound]
    zone = structure and bound is not None and bound != entry
    valid_targets = structure and complete_targets and (
        all(p > max(limit_prices) for p in prices) if side == "LONG" else all(p < min(limit_prices) for p in prices)
    )
    valid_stop = structure and stop is not None and (stop < min(limit_prices) if side == "LONG" else stop > max(limit_prices))
    percent_target = bool(_TARGET_PERCENT.search(text))
    missing = proposal.get("missing_fields") or []
    no_stop = bool(structure and (valid_targets or percent_target) and terms.get("stop_loss") in (None, "")
                   and not has_media and not conflicted and not needs_review and not _STOP.search(text)
                   and isinstance(missing, (list, tuple)) and all(field == "stop_loss" for field in missing))
    claim = bool(classify_closed_result(text) or _CLAIM.search(text))

    if claim:
        kind = "SUCCESS_CLAIM"
    elif not has_media and not structure and not any(ch.isnumeric() for ch in text) and _ANALYSIS.match(text):
        kind = ANALYSIS_WITHOUT_NUMBERS
    elif not conflicted and not needs_review and structure and percent_target:
        kind = "PERCENT_TARGET"
    elif no_stop:
        kind = "NO_STATED_STOP"
    elif (not conflicted and not needs_review and proposal.get("status") == "SUCCESS"
          and valid_targets and valid_stop):
        kind = "ENTRY_ZONE" if zone else "COMPLETE"
    else:
        kind = REVIEW_REQUIRED

    return {
        "kind": kind,
        "entry_zone": zone,
        "percent_target": percent_target,
        "risk": "UNDEFINED" if no_stop else ("STOP_STATED" if valid_stop and not needs_review and not conflicted else "UNRESOLVED"),
        "full_hit_cohort_candidate": kind in {"COMPLETE", "ENTRY_ZONE"},
        "claim_comparison": "ORIGINAL_NOT_VERIFIED" if claim else None,
    }


def summarize_observed_receipts(receipts, *, source_chat_id, owner_id) -> dict:
    """Count one original source message, not forward copies, scenarios, or edits.

    Use only admitted observations in this batch. A newer, unclassified edit
    supersedes an older label. Inconsistent equal-revision content stays unknown.
    """
    newest = {}
    for receipt in receipts:
        if (source_chat_id is None or owner_id is None or receipt.forwarding_user_id != owner_id
                or receipt.source_chat_id != source_chat_id or receipt.source_message_id is None
                or receipt.source_origin_type != "CHANNEL" or receipt.source_message_timestamp is None
                or receipt.validation_status not in _ELIGIBLE_RECEIPTS):
            continue
        classification = (receipt.metadata_json or {}).get("channel_message_classification")
        label = classification.get("kind", _MISSING) if isinstance(classification, dict) else _MISSING
        if not isinstance(label, str) or label not in _CATEGORIES:
            label = _MISSING
        # Compare source instants, never database insert order or provider arrival.
        source_time = receipt.source_edit_date or receipt.source_message_timestamp
        utc_time = source_time.astimezone(timezone.utc) if source_time.tzinfo else source_time.replace(tzinfo=timezone.utc)
        observed_version = (utc_time, receipt.source_message_revision or 0)
        prior = newest.get(receipt.source_message_id)
        if prior is None or observed_version > prior[0]:
            newest[receipt.source_message_id] = observed_version, {receipt.content_hash: {label}}
        elif observed_version == prior[0]:
            prior[1].setdefault(receipt.content_hash, set()).add(label)
    counts = Counter()
    for _, revisions in newest.values():
        labels = next(iter(revisions.values())) - {_MISSING} if len(revisions) == 1 else set()
        counts[next(iter(labels)) if len(labels) == 1 else "UNCLASSIFIED"] += 1
    total = sum(counts.values())
    analysis_count = counts[ANALYSIS_WITHOUT_NUMBERS]
    return {
        "scope": "OBSERVED_AUTHORIZED_BATCH_ONLY",
        "observed_messages": total,
        "counts": dict(sorted(counts.items())),
        "analysis_without_numbers_count": analysis_count,
        "observed_analysis_without_numbers_pct": (
            str((Decimal(analysis_count) * 100 / total).quantize(Decimal("0.0001"))) if total else None
        ),
        "complete_channel_history": False,
    }
