"""Persistable record of one AI-first routing decision for historical TEXT (pure, unwired).

Why: the routing decision (historical_ai_routing.RoutingDecision) carries the model's candidate reading, the names of
the conflicting fields and the parser's allocation provenance, but nothing persists them today: staging keeps the raw
message and re-extracts candidates separately. This module turns a decision into one JSON-safe dict that can live in
existing JSON metadata (no schema change) so review, display and reprocessing see both readings with provenance.

Rules:
- Values only. No provider text, no exception text, no raw message text (the raw message already lives on the staged
  revision; a sha256 links the record to it so reprocessing can verify it is the same source).
- A conflict, an unbound allocation or any fallback is UNRESOLVED: it must never be presented or consumed as a clean
  reading. Only an AI_PARSED decision with no conflicts is RESOLVED.
- Per-target allocation provenance is explicit: SOURCE_MARKER ("@ N" in the source), SOURCE_BARE_TOKEN (the value is
  stated by a bare "N%" in the source), PARSER_DEFAULT (parser convention, not read from the source) or MODEL_INFERRED
  (the model supplied a value the source does not state) or SOURCE_REMAINDER (the final target is exactly 100
minus allocations the source states). The code only compares values with source text.
- Model identity (model, provider, version) is recorded exactly as given so readings can be compared and rebuilt when
  models or vendors change; nothing here depends on a particular model or vendor.
"""
from __future__ import annotations

import hashlib
from collections import Counter
from decimal import Decimal
from typing import Any, Optional

from capitalguard.application.services.historical_ai_routing import (
    AI_PARSED,
    RoutingDecision,
)

ROUTING_RECORD_VERSION = "g6-ai-routing-record-v1"
RESOLVED = "RESOLVED"
UNRESOLVED = "UNRESOLVED"

SOURCE_MARKER = "SOURCE_MARKER"
SOURCE_BARE_TOKEN = "SOURCE_BARE_TOKEN"
PARSER_DEFAULT = "PARSER_DEFAULT"
MODEL_INFERRED = "MODEL_INFERRED"
SOURCE_REMAINDER = "SOURCE_REMAINDER"  # final target = 100 minus allocations the source states
UNKNOWN_PROVENANCE = "UNKNOWN_PROVENANCE"  # no pct_observed marker: never presumed a safe default

_DROP_KEYS = frozenset({"raw_text"})


def _plain(value: Any) -> Any:
    """JSON-safe copy: Decimal -> str, tuples -> lists, raw message text dropped."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items() if k not in _DROP_KEYS}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def raw_text_sha256(raw_text: str) -> str:
    return hashlib.sha256((raw_text or "").encode("utf-8")).hexdigest()


# Failure classes that mean the model never produced a usable answer: provider failures (transport/quota/deadline,
# same set the receipt-retry sweeper uses, duplicated here because the application layer must not import the
# telegram layer), an empty read, and a malformed answer. Everything else (AI_NO_SIGNAL, AI_NON_TRADE_*,
# AI_UNUSABLE_DATA, or no failure_class) is a real model answer.
NO_READ_FAILURE_CLASSES = frozenset({
    "AiProviderError", "AI_DEADLINE", "BAD_REPLY", "AI_PROVIDER_RATE_LIMITED",
    "AI_PROVIDER_UNAVAILABLE", "AI_AI_UNREACHABLE", "AI_LLM_UNEXPECTED",
    "AI_EMPTY_READ", "AI_MALFORMED_OUTPUT",
})

# Content-level failure classes: retrying is bounded by a low attempt cap (the answer itself failed, not the
# provider). Provider classes above stay retryable for the long provider-outage window.
CONTENT_FAILURE_CLASSES = frozenset({"AI_EMPTY_READ", "AI_MALFORMED_OUTPUT"})


def has_usable_read(metadata: Any, raw_text: str) -> bool:
    """D1 (oversight 2026-12-05): a receipt 'has a read' when an ai_routing record exists for THIS exact text
    (same sha256) and it is not a provider failure, not an empty read, not a malformed answer. NON_SIGNAL and an
    UNRESOLVED record with a model answer both count as reads."""
    rec = (metadata or {}).get("ai_routing")
    if not isinstance(rec, dict) or not rec:
        return False
    if rec.get("failure_class") in NO_READ_FAILURE_CLASSES:
        return False
    return same_source(rec, raw_text)


def _tokens(local_data: dict[str, Any]) -> Counter:
    try:
        return Counter(float(x) for x in (local_data.get("unbound_pct_tokens") or []))
    except (TypeError, ValueError):
        return Counter()


def allocation_provenance(local_data: dict[str, Any], final_targets: list[dict[str, Any]]) -> list[str]:
    """Provenance of each final target's allocation, by comparing against what the source states."""
    local_by_price: dict[str, dict[str, Any]] = {}
    for t in (local_data.get("targets") or []):
        if isinstance(t, dict):
            local_by_price[str(t.get("price"))] = t
    remaining = _tokens(local_data)
    out: list[str] = []
    for t in final_targets:
        local_t = local_by_price.get(str(t.get("price")))
        value = float(t.get("close_percent") or 0.0)
        if local_t is not None and local_t.get("pct_observed") is True:
            out.append(SOURCE_MARKER)
        elif remaining[value] > 0:
            remaining[value] -= 1
            out.append(SOURCE_BARE_TOKEN)
        elif local_t is not None and "pct_observed" not in local_t:
            out.append(UNKNOWN_PROVENANCE)
        elif local_t is not None and float(local_t.get("close_percent") or 0.0) == value:
            out.append(PARSER_DEFAULT)
        else:
            out.append(MODEL_INFERRED)
    if len(out) >= 2 and out[-1] == MODEL_INFERRED and all(p in (SOURCE_MARKER, SOURCE_BARE_TOKEN) for p in out[:-1]):
        values = [float(t.get("close_percent") or 0.0) for t in final_targets]
        if abs(sum(values) - 100.0) < 1e-9:
            out[-1] = SOURCE_REMAINDER
    return out


def build_routing_record(
    decision: RoutingDecision,
    *,
    raw_text: str,
    local_data: Optional[dict[str, Any]] = None,
    model_info: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """One JSON-safe record for a routing decision. `local_data` is the deterministic parser's data for the same
    text (the source of provenance); `model_info` is optional {model, provider, version} recorded as given."""
    local = local_data if local_data is not None else {}
    resolved_clean = decision.outcome == AI_PARSED and not decision.conflicts and decision.failure_class is None
    from capitalguard.application.services.range_top_targets import drop_range_tops

    _all_targets = [t for t in ((decision.data or {}).get("targets") or []) if isinstance(t, dict)]
    _kept = drop_range_tops([t.get("price") for t in _all_targets], raw_text)
    final_targets = [t for t in _all_targets if t.get("price") in _kept] if len(_kept) != len(_all_targets) else _all_targets
    record: dict[str, Any] = {
        "version": ROUTING_RECORD_VERSION,
        "resolution": RESOLVED if resolved_clean else UNRESOLVED,
        "outcome": decision.outcome,
        "failure_class": decision.failure_class,
        "parser_path": decision.parser_path,
        "conflicts": list(decision.conflicts),
        "raw_text_sha256": raw_text_sha256(raw_text),
        "local_reading": _plain({k: local.get(k) for k in ("asset", "side", "entry", "stop_loss", "targets", "unbound_pct_tokens")}),
        "ai_candidate": _plain(decision.ai_candidate) if decision.ai_candidate is not None else None,
        "final_reading": _plain({**{k: (decision.data or {}).get(k) for k in ("asset", "side", "entry", "entry_high", "entry_levels", "entry_kind", "stop_loss", "stop_close", "market", "leverage")}, "targets": final_targets if final_targets is not _all_targets else (decision.data or {}).get("targets")}),
        "allocation_provenance": [SOURCE_MARKER if t.get("pct_observed") is True else PARSER_DEFAULT for t in final_targets],
        "model_info": {str(k): str(v) for k, v in (model_info or {}).items()} or None,
        # Stage 9: historical reader-version tag; tagging only, the
        # record and its denominator are unchanged by it.
        "reader_version": "ai" if decision.outcome == AI_PARSED else "unknown",
    }
    if decision.retry_after_seconds is not None:
        record["retry_after_seconds"] = decision.retry_after_seconds
    if not resolved_clean:
        record["unresolved_reasons"] = [decision.failure_class or decision.outcome]
    else:
        record["unresolved_reasons"] = []
    return record


def same_source(record: dict[str, Any], raw_text: str) -> bool:
    """Reprocessing guard: True only when `raw_text` is byte-identical to the source the record was built from."""
    return isinstance(record, dict) and record.get("raw_text_sha256") == raw_text_sha256(raw_text)


def needs_review(record: Optional[dict[str, Any]]) -> bool:
    """Fail closed: a missing, malformed, or non-RESOLVED record is treated as needing review."""
    return not (isinstance(record, dict) and record.get("version") == ROUTING_RECORD_VERSION and record.get("resolution") == RESOLVED)
