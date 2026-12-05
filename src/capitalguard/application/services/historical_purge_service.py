"""Owner-approved purge of forwarded / historical-ingested recommendations (owner 59674055, via main).

Scope: the forwarded receipts and everything that derives only from them. NOT users, channels (channel_catalog,
historical_shadow_channels), settings, schema. Two steps: a dry run that only counts, then an execute that copies every
target row into backup tables (bk_YYYYMMDD_<table>, same database) and deletes in ONE transaction. The execute must be given
the total the dry run printed; any difference aborts with nothing changed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

# Children first (foreign keys). Names are fixed constants: never built from outside input.
TARGET_TABLES = (
    "historical_market_evidence",
    "historical_signal_events",
    "historical_replay_runs",
    "historical_signal_attributions",
    "historical_signal_materializations",
    "historical_signals",
    "historical_recommendation_drafts",
    "historical_financial_candidates",
    "historical_content_interpretations",
    "historical_message_relationships",
    "historical_message_revisions",
    "historical_canonical_messages",
    "historical_forward_receipts",
    "historical_signal_evidence",
    "historical_import_batches",
    "ai_retry_jobs",
)
# Self-references with RESTRICT must be cleared before the rows go.
_SELF_REFS = (
    ("historical_replay_runs", "reprocess_of_run_id"),
    ("historical_signal_materializations", "related_materialization_id"),
    ("historical_recommendation_drafts", "related_draft_id"),
)


class PurgeAborted(Exception):
    pass


def _exists(session: Session, table: str) -> bool:
    from sqlalchemy import inspect
    return bool(inspect(session.connection()).has_table(table))


def count_targets(session: Session) -> dict:
    return {t: int(session.execute(text(f"SELECT count(*) FROM {t}")).scalar() or 0) for t in TARGET_TABLES}


def dry_run(session: Session) -> dict:
    counts = count_targets(session)
    return {"counts": counts, "total": sum(counts.values())}


def execute(session: Session, expected_total: int, *, stamp: Optional[str] = None) -> dict:
    """One transaction (the caller's session): count check, backup copies, deletes, zero check. Raises PurgeAborted."""
    try:
        _pg = session.get_bind().dialect.name == "postgresql"
    except Exception:  # noqa: BLE001
        _pg = False
    if _pg:
        # Writers (in-flight jobs) wait while the purge counts, copies and deletes: no row can appear between the
        # count and the backup. Waits at most 10 s for the locks, then aborts with nothing changed.
        session.execute(text("SET LOCAL lock_timeout = '10s'"))
        for _t in TARGET_TABLES:
            session.execute(text(f"LOCK TABLE {_t} IN SHARE ROW EXCLUSIVE MODE"))
    before = count_targets(session)
    total = sum(before.values())
    if total != int(expected_total):
        raise PurgeAborted(f"COUNT_CHANGED: dry run {expected_total}, now {total}")
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backups = {}
    for t in TARGET_TABLES:
        name = f"bk_{stamp}_{t}"[:63]
        if _exists(session, name):
            raise PurgeAborted(f"BACKUP_EXISTS: {name}")
        session.execute(text(f"CREATE TABLE {name} AS SELECT * FROM {t}"))
        backups[t] = int(session.execute(text(f"SELECT count(*) FROM {name}")).scalar() or 0)
        if backups[t] != before[t]:
            raise PurgeAborted(f"BACKUP_COUNT_MISMATCH: {t}")
    for t, col in _SELF_REFS:
        session.execute(text(f"UPDATE {t} SET {col} = NULL"))
    for t in TARGET_TABLES:
        session.execute(text(f"DELETE FROM {t}"))
    after = count_targets(session)
    if any(after.values()):
        raise PurgeAborted("NOT_ZERO_AFTER_DELETE")
    return {"deleted": before, "total": total, "backup_counts": backups, "after": after, "stamp": stamp}


def format_counts(counts: dict) -> str:
    return "\n".join(f"{t}: {n}" for t, n in counts.items())
