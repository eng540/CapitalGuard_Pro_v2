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


# ---------------------------------------------------------------------------------------------------------------------
# Partial purge (owner 60079588 scope, via main): only the receipts of the given source message ids and the rows that
# derive only from them. Same safeguards: dry run first, execute must repeat the dry-run total, locks, backup copies
# (bk_p_<stamp>_<table>) and all deletes in ONE transaction. Batches, users, channels and shared evidence stay.
# ---------------------------------------------------------------------------------------------------------------------
from sqlalchemy import bindparam  # noqa: E402

PARTIAL_ORDER = (
    "historical_market_evidence", "historical_signal_events", "historical_signal_attributions",
    "historical_replay_runs", "historical_signal_materializations", "historical_signals",
    "historical_recommendation_drafts", "historical_financial_candidates", "historical_content_interpretations",
    "historical_message_relationships", "historical_message_revisions", "historical_canonical_messages",
    "historical_forward_receipts", "historical_signal_evidence",
)


def _ids(session: Session, sql: str, **params) -> list:
    stmt = text(sql)
    for k, v in params.items():
        stmt = stmt.bindparams(bindparam(k, expanding=True)) if isinstance(v, (list, tuple, set)) else stmt
    rows = session.execute(stmt, {k: (sorted(v) if isinstance(v, (set, tuple)) else v) for k, v in params.items()}).fetchall()
    return sorted({int(r[0]) for r in rows if r[0] is not None})


def partial_scope(session: Session, source_message_ids) -> dict:
    """Row ids per table for the receipts of these source message ids. Pure reads."""
    src = sorted({int(x) for x in source_message_ids})
    if not src:
        return {t: [] for t in PARTIAL_ORDER}
    R = _ids(session, "SELECT id FROM historical_forward_receipts WHERE source_message_id IN :v", v=src)
    S: dict = {t: [] for t in PARTIAL_ORDER}
    S["historical_forward_receipts"] = R
    if not R:
        return S
    V = _ids(session, "SELECT id FROM historical_message_revisions WHERE receipt_id IN :v", v=R)
    S["historical_message_revisions"] = V
    if V:
        cand_m = _ids(session, "SELECT message_id FROM historical_message_revisions WHERE id IN :v", v=V)
        # a canonical message is removed only when every revision of it is in the target set
        S["historical_canonical_messages"] = [m for m in cand_m if not _ids(
            session, "SELECT id FROM historical_message_revisions WHERE message_id = :m AND id NOT IN :v", m=m, v=V)]
        S["historical_recommendation_drafts"] = _ids(session, "SELECT id FROM historical_recommendation_drafts WHERE revision_id IN :v", v=V)
        S["historical_content_interpretations"] = _ids(session, "SELECT id FROM historical_content_interpretations WHERE revision_id IN :v", v=V)
    I = S["historical_content_interpretations"]
    if I:
        S["historical_financial_candidates"] = _ids(session, "SELECT id FROM historical_financial_candidates WHERE interpretation_id IN :v", v=I)
    D = S["historical_recommendation_drafts"]
    Z = _ids(session, "SELECT id FROM historical_signal_materializations WHERE revision_id IN :v", v=V) if V else []
    if D:
        Z = sorted(set(Z) | set(_ids(session, "SELECT id FROM historical_signal_materializations WHERE draft_id IN :v", v=D)))
    S["historical_signal_materializations"] = Z
    sig = _ids(session, "SELECT signal_id FROM historical_signal_materializations WHERE id IN :v", v=Z) if Z else []
    S["historical_signals"] = sig
    if sig:
        S["historical_replay_runs"] = _ids(session, "SELECT id FROM historical_replay_runs WHERE signal_id IN :v", v=sig)
        S["historical_market_evidence"] = _ids(session, "SELECT id FROM historical_market_evidence WHERE signal_id IN :v", v=sig)
        S["historical_signal_events"] = _ids(session, "SELECT id FROM historical_signal_events WHERE signal_id IN :v", v=sig)
        S["historical_signal_attributions"] = _ids(session, "SELECT id FROM historical_signal_attributions WHERE signal_id IN :v", v=sig)
    if S["historical_canonical_messages"]:
        M = S["historical_canonical_messages"]
        S["historical_message_relationships"] = sorted(set(
            _ids(session, "SELECT id FROM historical_message_relationships WHERE source_message_id IN :v", v=M)
            + _ids(session, "SELECT id FROM historical_message_relationships WHERE target_message_id IN :v", v=M)))
    ev = set(_ids(session, "SELECT evidence_id FROM historical_forward_receipts WHERE id IN :v", v=R))
    if V:
        ev |= set(_ids(session, "SELECT evidence_id FROM historical_message_revisions WHERE id IN :v", v=V))
    if sig:
        ev |= set(_ids(session, "SELECT evidence_id FROM historical_signals WHERE id IN :v", v=sig))
    if Z:
        ev |= set(_ids(session, "SELECT evidence_id FROM historical_signal_materializations WHERE id IN :v", v=Z))
    keep = set()
    if ev:
        e = sorted(ev)
        keep |= set(_ids(session, "SELECT evidence_id FROM historical_forward_receipts WHERE evidence_id IN :v AND id NOT IN :r", v=e, r=R))
        keep |= set(_ids(session, "SELECT evidence_id FROM historical_signals WHERE evidence_id IN :v AND id NOT IN :r", v=e, r=sig or [0]))
        keep |= set(_ids(session, "SELECT evidence_id FROM historical_signal_materializations WHERE evidence_id IN :v AND id NOT IN :r", v=e, r=Z or [0]))
        keep |= set(_ids(session, "SELECT evidence_id FROM historical_message_revisions WHERE evidence_id IN :v AND id NOT IN :r", v=e, r=V or [0]))
    S["historical_signal_evidence"] = sorted(ev - keep)
    return S


def partial_dry_run(session: Session, source_message_ids) -> dict:
    sc = partial_scope(session, source_message_ids)
    counts = {t: len(v) for t, v in sc.items()}
    R = sc["historical_forward_receipts"]
    recs = []
    if R:
        rows = session.execute(text("SELECT id, source_chat_id, source_message_id FROM historical_forward_receipts WHERE id IN :v").bindparams(bindparam("v", expanding=True)), {"v": R}).fetchall()
        recs = [f"{r[0]}:{r[1]}/{r[2]}" for r in rows]
    return {"counts": counts, "total": sum(counts.values()), "receipts": recs}


def partial_execute(session: Session, source_message_ids, expected_total: int, *, stamp: Optional[str] = None) -> dict:
    try:
        _pg = session.get_bind().dialect.name == "postgresql"
    except Exception:  # noqa: BLE001
        _pg = False
    if _pg:
        session.execute(text("SET LOCAL lock_timeout = '10s'"))
        for _t in PARTIAL_ORDER:
            session.execute(text(f"LOCK TABLE {_t} IN SHARE ROW EXCLUSIVE MODE"))
    sc = partial_scope(session, source_message_ids)
    before = {t: len(v) for t, v in sc.items()}
    total = sum(before.values())
    if total != int(expected_total):
        raise PurgeAborted(f"COUNT_CHANGED: dry run {expected_total}, now {total}")
    if not sc["historical_forward_receipts"]:
        raise PurgeAborted("NOTHING_TO_PURGE")
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backups = {}
    for t in PARTIAL_ORDER:
        ids = sc[t]
        name = f"bk_p_{stamp}_{t}"[:63]
        if _exists(session, name):
            raise PurgeAborted(f"BACKUP_EXISTS: {name}")
        if ids:
            lit = ",".join(str(int(i)) for i in ids)   # integers only, produced by this module
            session.execute(text(f"CREATE TABLE {name} AS SELECT * FROM {t} WHERE id IN ({lit})"))
        else:
            session.execute(text(f"CREATE TABLE {name} AS SELECT * FROM {t} WHERE 1 = 0"))
        backups[t] = int(session.execute(text(f"SELECT count(*) FROM {name}")).scalar() or 0)
        if backups[t] != before[t]:
            raise PurgeAborted(f"BACKUP_COUNT_MISMATCH: {t}")
    for t, col in _SELF_REFS:
        if sc.get(t):
            lit = ",".join(str(int(i)) for i in sc[t])
            session.execute(text(f"UPDATE {t} SET {col} = NULL WHERE id IN ({lit})"))
    # rows outside the set that point at rows inside it through a self reference
    for t, col in _SELF_REFS:
        if sc.get(t):
            lit = ",".join(str(int(i)) for i in sc[t])
            session.execute(text(f"UPDATE {t} SET {col} = NULL WHERE {col} IN ({lit})"))
    for t in PARTIAL_ORDER:
        if sc[t]:
            lit = ",".join(str(int(i)) for i in sc[t])
            session.execute(text(f"DELETE FROM {t} WHERE id IN ({lit})"))
    after = partial_scope(session, source_message_ids)
    if any(after.values()):
        raise PurgeAborted("NOT_ZERO_AFTER_DELETE")
    return {"deleted": before, "total": total, "backup_counts": backups, "stamp": stamp}
