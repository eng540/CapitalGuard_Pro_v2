"""Historical reader-version tagging (plan stages 0/8/9).

Every reading record declares which reader produced its values:
``ai`` (the AI reader is the record), ``local`` (a historical local
reading, tagged as-is and never reprocessed or silently upgraded),
``user_corrected`` (documented human correction) or ``unknown`` (no
proven source — declared, never guessed). Tagging changes no text, no
result and no denominator; summaries disclose the denominator's
composition by reader version so a mixed historical sample is never
presented as one reader's work.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping, Optional

AI = "ai"
LOCAL = "local"
USER_CORRECTED = "user_corrected"
UNKNOWN = "unknown"
READER_VERSIONS = (AI, LOCAL, USER_CORRECTED, UNKNOWN)


def reader_version_of(record: Optional[Mapping[str, Any]]) -> str:
    """Classify one stored reading/projection record by proven source."""
    if not isinstance(record, Mapping):
        return UNKNOWN
    declared = str(record.get("reader_version") or "").strip().lower()
    if declared in READER_VERSIONS:
        return declared
    source = str(record.get("reading_source") or "").strip().lower()
    if source == "user_corrected":
        return USER_CORRECTED
    if source in ("local", "local_fallback", "local_parser"):
        return LOCAL
    if source == "ai":
        return AI
    mode = str(record.get("mode") or "").strip().upper()
    if mode == "LOCAL_FALLBACK":
        return LOCAL
    if mode in ("AI_FIRST", "SINGLE_TRUTH", "SHADOW"):
        return AI
    if record.get("provenance") and any(
            isinstance(p, Mapping) and p.get("source") == "user_corrected"
            for p in record.get("provenance") or []):
        return USER_CORRECTED
    outcome = str(record.get("outcome") or "").strip().upper()
    if outcome == "AI_PARSED":
        return AI
    return UNKNOWN


def tag_reader_version(record: dict[str, Any], version: Optional[str] = None) -> dict[str, Any]:
    """Stamp ``reader_version`` in place; an explicit proven version wins,
    otherwise the record's own source fields decide (unknown stays)."""
    record["reader_version"] = version if version in READER_VERSIONS else reader_version_of(record)
    return record


def denominator_composition(records: Iterable[Optional[Mapping[str, Any]]]) -> dict[str, int]:
    """Denominator composition by reader version, all four keys always
    present so an absent version is a declared zero, not a hidden gap."""
    counts = Counter(reader_version_of(r) for r in records)
    return {version: int(counts.get(version, 0)) for version in READER_VERSIONS}
