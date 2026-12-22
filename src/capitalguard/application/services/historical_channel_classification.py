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
ANALYSIS = "ANALYSIS"
# The one unified message-kind vocabulary (text, image, single-truth):
MESSAGE_KINDS = frozenset({"SIGNAL", ANALYSIS, "UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE", "TARGET_HIT"})
# claim_kind is separate from message_kind/event truth: what a post CLAIMS,
# never proof that it happened.
CLAIM_KINDS = frozenset({"NONE", "TARGET_HIT", "PROFIT_CLAIM", "CLOSED_RESULT", "PARTIAL_PROFIT"})
# Proven aggregate indices: not tradable assets. A numbered analysis of one
# is analysis outside the denominator; USDT is never appended to it and no
# asset/direction/market is invented for it. Narrow by construction: a real
# trade plan that merely mentions one as context is not gated.
AGGREGATE_INDICES = frozenset({"TOTAL", "TOTAL2", "TOTAL3", "OTHERS", "BTC.D", "ETH.D", "BTCD", "ETHD"})
_AGGREGATE_TOKEN = re.compile(r"(?<![A-Z0-9.])(TOTAL3|TOTAL2|TOTAL|OTHERS|BTC\.D|ETH\.D)(?![A-Z0-9])")


def aggregate_index_of(asset: object) -> str | None:
    """The aggregate index an asset string names, or None. TOTAL3USDT (an
    invented pair) still names TOTAL3; a real pair (BTCUSDT) names none."""
    text = str(asset or "").strip().upper().replace("/", "").replace("-", "").replace(" ", "")
    for suffix in ("USDT", "USDC", "USD"):
        if text.endswith(suffix) and text[:-len(suffix)] in AGGREGATE_INDICES:
            return text[:-len(suffix)]
    return text if text in AGGREGATE_INDICES else None


def aggregate_analysis_gate(raw_text: str | None, reading: dict | None = None) -> dict | None:
    """Deterministic narrow gate: returns the analysis verdict when the post
    is about an aggregate index with no tradable plan for a distinct real
    asset, else None. Numbered analysis counts: numbers alone never make
    it a recommendation."""
    data = reading if isinstance(reading, dict) else {}
    asset_index = aggregate_index_of(data.get("asset"))
    text = str(raw_text or "").upper()
    mentioned = _AGGREGATE_TOKEN.search(text)
    if asset_index is None and not mentioned:
        return None
    if asset_index is None:
        # Mentioned as context only: a plan for a distinct real asset passes.
        asset = str(data.get("asset") or "").strip()
        if asset:
            return None
        # No asset read at all and the index is the subject: analysis.
    index = asset_index or mentioned.group(1)
    return {"kind": ANALYSIS, "aggregate_index": index,
            "excluded_reason": "AGGREGATE_INDEX_ANALYSIS", "in_denominator": False}
UPDATE = "UPDATE"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
CLASSIFIED_ONLY = "CLASSIFIED_ONLY"
TARGET_STUDY = "TARGET_STUDY"
_MISSING = object()
_ANALYSIS = re.compile(r"^\s*(?:market\s+|technical\s+)?(?:analysis|outlook|تحليل|نظرة)(?!\w)", re.I)
# A target-hit follow-up line, optionally asset-tagged and trailed by the
# symbols/percent such posts carry ("TP1 hit ✅ +12%", "BTC TP2 hit").
# The audit claim veto still returns any written plan/condition/question
# to the reader, so this label alone never deletes a real signal.
_CLAIM = re.compile(
    r"^\s*(?:[#$\w]{2,15}\s+)?(?:tp\s*\d*\s*hit|target\s+(?:hit|reached)|(?:تم\s+تحقيق|تحقق)\s+الهدف)"
    r"(?:\s*[✅✔️🎯🚀.!]*\s*[+-]?\d+(?:[.,]\d+)?\s*[%٪]?)?\s*[.!]?\s*$", re.I | re.M)
# A percent target is proven only when the wording states what the percent
# measures: an explicit price move, or a signed percent labelled profit.
# A bare "TP1: 10%" is ambiguous (move, profit, share) and never proven.
_TARGET_PERCENT = re.compile(
    r"^\s*(?:[-•]\s*)?(?:(?:target\s+price\s+(?:move|change)|حركة\s+سعر\s+الهدف)\s*[:：]?\s*\+?\d+(?:[.٫]\d+)?\s*[%٪]"
    r"|(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]?\s*\+\d+(?:[.٫]\d+)?\s*[%٪]\s*(?:profit|ربح)"
    r"|(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]\s*\d+(?:[.٫]\d+)?\s*[%٪]\s+(?:profit|ربح))\s*$", re.I | re.M,
)
# Any target-labelled percent that is not explicit wording is ambiguous,
# wherever it sits on the line ("TP1: 10% 🚀", "Targets: 10%, 20%"). A price
# target with a parenthetical share ("TP1: 120 (30%)") does not match: the
# percent there does not immediately follow the target label.
_TARGET_PERCENT_AMBIGUOUS = re.compile(
    r"(?:tp|targets?|(?:ال)?هدف)(?:\s*\d{1,2})?\s*[:：]?\s*[+]?\d+(?:[.٫]\d+)?\s*[%٪]", re.I,
)
_UPDATE = re.compile(
    r"(?:^\s*(?:update|تحديث)(?!\w)|(?:\b(?:close|cancel(?:led)?|move\s+(?:sl|stop)|adjust)\b|إغلاق|اغلاق|إلغاء|الغاء|نقل\s+(?:ال)?وقف|تعديل\s+(?:ال)?هدف)"
    r"[^\n]{0,40}?(?:\b(?:sl|stop|target|position|recommendation)\b|وقف|هدف|صفقة|توصية))", re.I | re.M,
)
_STOP = re.compile(r"(?:\b(?:sl|stop(?:\s+loss)?)\b|(?<!\w)(?:ال)?وقف(?!\w)|ستوب)", re.I)
_CATEGORIES = frozenset({ANALYSIS_WITHOUT_NUMBERS, ANALYSIS, REVIEW_REQUIRED, UPDATE, "COMPLETE", "ENTRY_ZONE", "NO_STATED_STOP", "PERCENT_TARGET", "SUCCESS_CLAIM"})
_ELIGIBLE_RECEIPTS = frozenset({"STAGED", "INGESTED", "DUPLICATE", "AWAITING_AI_READ", CLASSIFIED_ONLY, TARGET_STUDY})


def _positive(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def classify_message(raw_text: str | None, projection: dict | None = None, *, has_media: bool = False,
                     suppress_claim: bool = False, suppress_update: bool = False,
                     suppress_analysis: bool = False) -> dict:
    """Return bounded enum labels only: no text, model scores, IDs or calculated outcomes.

    suppress_claim drops only the success-claim precedence (and its claimed
    target/comparison) so a caller that has vetoed the claim label -- e.g. a
    target-hit line inside a condition, question or written plan -- gets the
    ordinary label the same text/projection would otherwise carry.
    suppress_update likewise drops only the update wording, so the same
    vetoed condition/question cannot re-enter as an excluded UPDATE linked
    to the original. suppress_analysis likewise drops only the
    analysis-without-numbers label. Default behaviour for every existing caller is
    unchanged.
    """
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
    # Ambiguity is per percent, not per post: one explicit percent target
    # never proves a second bare one in the same post ("Target price move:
    # 10%" beside "TP2: 20%" stays ambiguous), so an ambiguous match counts
    # unless an explicit match covers that very percent.
    explicit_spans = [match.span() for match in _TARGET_PERCENT.finditer(text)]
    percent_target_explicit = bool(explicit_spans)
    percent_target_ambiguous = any(
        not any(start <= match.start() and match.end() <= end for start, end in explicit_spans)
        for match in _TARGET_PERCENT_AMBIGUOUS.finditer(text))
    # The PERCENT_TARGET label names the form, proven or not (existing
    # contract); percent_target_ambiguous is what bars simulation.
    percent_target = percent_target_explicit or percent_target_ambiguous
    missing = proposal.get("missing_fields") or []
    no_stop = bool(structure and (valid_targets or percent_target) and terms.get("stop_loss") in (None, "")
                   and not has_media and not conflicted and not needs_review and not _STOP.search(text)
                   and isinstance(missing, (list, tuple)) and all(field == "stop_loss" for field in missing))
    claim = not suppress_claim and bool(classify_closed_result(text) or _CLAIM.search(text))
    claimed = re.search(r"(?i)\btp\s*(\d{1,2})\s*hit\b|(?:الهدف|هدف)\s*(\d{1,2})", text) if claim else None
    claimed_target_index = int(next(g for g in claimed.groups() if g)) if claimed else None

    gate = aggregate_analysis_gate(text, terms)
    if gate is not None and not claim:
        kind = ANALYSIS
    elif claim:
        kind = "SUCCESS_CLAIM"
    elif not suppress_analysis and not has_media and not structure and not any(ch.isnumeric() for ch in text) and _ANALYSIS.match(text):
        kind = ANALYSIS_WITHOUT_NUMBERS
    elif not suppress_update and _UPDATE.search(text) and not (not conflicted and not needs_review
                                       and proposal.get("status") == "SUCCESS" and valid_targets and valid_stop):
        # An update references an earlier recommendation; it is never a new
        # standalone recommendation and never modifies the original.
        kind = UPDATE
    elif not conflicted and not needs_review and structure and percent_target:
        kind = "PERCENT_TARGET"
    elif no_stop:
        kind = "NO_STATED_STOP"
    elif (not conflicted and not needs_review and proposal.get("status") == "SUCCESS"
          and valid_targets and valid_stop):
        kind = "ENTRY_ZONE" if zone else "COMPLETE"
    else:
        kind = REVIEW_REQUIRED

    zone_bounds = None
    if zone:
        low, high = min(limit_prices), max(limit_prices)
        zone_bounds = {"first": format(low, "f"), "middle": format((low + high) / 2, "f"),
                       "last": format(high, "f")}
    # Unified message-kind vocabulary and its behaviour, one place:
    # SIGNAL simulates; ANALYSIS/TEST/SHOWCASE never simulate and stay out
    # of the denominator; UPDATE links to an earlier trade or goes to
    # review; CLOSED_REPORT/TARGET_HIT are claim events, never a new
    # recommendation. The AI reading owns the kind; this label only marks
    # and blocks, it never fills a value the reading did not carry.
    if kind == ANALYSIS or kind == ANALYSIS_WITHOUT_NUMBERS:
        message_kind = ANALYSIS
    elif kind == "SUCCESS_CLAIM":
        message_kind = "TARGET_HIT" if claimed_target_index is not None else "CLOSED_REPORT"
    elif kind == UPDATE:
        message_kind = UPDATE
    else:
        message_kind = "SIGNAL"
    return {
        "kind": kind,
        "message_kind": message_kind,
        "simulate": message_kind == "SIGNAL" and kind in {"COMPLETE", "ENTRY_ZONE", "PERCENT_TARGET", "NO_STATED_STOP"},
        "claim_kind": ("TARGET_HIT" if message_kind == "TARGET_HIT"
                       else "CLOSED_RESULT" if message_kind == "CLOSED_REPORT" else "NONE"),
        "aggregate_index": (gate or {}).get("aggregate_index") if 'gate' in dir() else None,
        "in_denominator": message_kind == "SIGNAL",
        "entry_zone": zone,
        "entry_zone_bounds": zone_bounds,
        "update_of": None,
        "percent_target": percent_target,
        "percent_target_explicit": percent_target_explicit,
        "percent_target_ambiguous": percent_target_ambiguous,
        "risk": "UNDEFINED" if no_stop else ("STOP_STATED" if valid_stop and not needs_review and not conflicted else "UNRESOLVED"),
        "full_hit_cohort_candidate": kind in {"COMPLETE", "ENTRY_ZONE"},
        "claim_comparison": "ORIGINAL_NOT_VERIFIED" if claim else None,
        "claimed_target_index": claimed_target_index,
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
