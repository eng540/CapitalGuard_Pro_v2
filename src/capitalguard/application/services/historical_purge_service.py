"""Owner-approved purge of forwarded / historical-ingested recommendations (owner 59674055, via main).

Scope: the forwarded receipts and everything that derives only from them. NOT users, channels (channel_catalog,
historical_shadow_channels), settings, schema. Two steps: a dry run that only counts, then an execute that copies every
target row into backup tables (bk_YYYYMMDD_<table>, same database) and deletes in ONE transaction. The execute must be given
the total the dry run printed; any difference aborts with nothing changed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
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
# Partial purge: only receipts of the selected source posts and rows that derive only from them. The admin execute
# repeats the preview's exact channel/post pairs, row-set fingerprint and total before creating any backup tables.
# The existing locks, backup copies and deletes stay in one transaction. Batches and shared evidence stay.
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


def _partial_selectors(values) -> list[tuple[int | None, int]]:
    """An exact selector identifies a source post, not an individual forward of it."""
    selectors = set()
    for value in values:
        channel, post = (int(value[0]), int(value[1])) if isinstance(value, tuple) else (None, int(value))
        if not 0 < post < 2**63 or (channel is not None and not -(2**63) <= channel < 0):
            raise PurgeAborted("INVALID_SOURCE_POST")
        selectors.add((channel, post))
    return sorted(selectors, key=lambda item: (item[1], item[0] or 0))


def _partial_receipts(session: Session, selectors) -> list:
    if not selectors:
        return []
    stmt = text("SELECT r.id, r.source_chat_id, r.source_message_id, r.batch_id, r.forwarding_user_id, "
                "b.requested_by_user_id FROM historical_forward_receipts r "
                "JOIN historical_import_batches b ON b.id = r.batch_id "
                "WHERE r.source_message_id IN :posts ORDER BY r.id").bindparams(bindparam("posts", expanding=True))
    raw = session.execute(stmt, {"posts": sorted({post for _, post in selectors})}).fetchall()
    matching = set(selectors)
    channels_by_post = {}
    for row in raw:
        channel, post = row[1:3]
        if (None, post) in matching:
            channels_by_post.setdefault(post, set()).add(channel)
    if any(len(channels) != 1 or None in channels for channels in channels_by_post.values()):
        raise PurgeAborted("AMBIGUOUS_SOURCE_MESSAGE_ID: use exact channel:message")
    receipts = [row for row in raw if (row[1], row[2]) in matching or (None, row[2]) in matching]
    # No implicit selection across owners or studies. In particular, an exact source post
    # can have a receipt in more than one study; the pair alone cannot tell which to delete.
    if len({(r[1], r[3], r[4]) for r in receipts}) > 1 or any(r[4] is None or r[4] != r[5] for r in receipts):
        raise PurgeAborted("AMBIGUOUS_STUDY_SCOPE")
    if len({r[2] for r in receipts}) != len(receipts):
        raise PurgeAborted("MULTIPLE_RECEIPTS_FOR_SOURCE_POST")
    return receipts


def partial_scope(session: Session, source_message_ids) -> dict:
    """Row ids per table for the selected receipts. Pure reads."""
    return _partial_scope_from_receipts(session, _partial_receipts(session, _partial_selectors(source_message_ids)))


def _partial_scope_from_receipts(session: Session, receipts) -> dict:
    R = [int(row[0]) for row in receipts]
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


def _partial_preview_token(selectors, receipts, row_ids) -> str:
    payload = json.dumps(["historical-partial-purge-v1", selectors, [list(row) for row in receipts], row_ids],
                         sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def partial_dry_run(session: Session, source_message_ids) -> dict:
    selectors = _partial_selectors(source_message_ids)
    receipts = _partial_receipts(session, selectors)
    sc = _partial_scope_from_receipts(session, receipts)
    counts = {t: len(v) for t, v in sc.items()}
    # Resolve unambiguous bare numbers to explicit pairs; an old command is never an executable preview.
    exact = _partial_selectors({(r[1], r[2]) for r in receipts} | {(ch, post) for ch, post in selectors if ch is not None})
    recs = [f"{r[0]}:{r[1]}/{r[2]}" for r in receipts]
    return {"counts": counts, "total": sum(counts.values()), "receipts": recs,
            "exact_posts": exact, "scope_token": _partial_preview_token(exact, receipts, sc)}


def partial_execute(session: Session, source_message_ids, expected_total: int, *, stamp: Optional[str] = None,
                    expected_scope: Optional[str] = None) -> dict:
    selectors = _partial_selectors(source_message_ids)
    exact = bool(selectors) and all(ch is not None for ch, _ in selectors)
    if exact != (expected_scope is not None):
        raise PurgeAborted("EXACT_PREVIEW_REQUIRED")
    try:
        _pg = session.get_bind().dialect.name == "postgresql"
    except Exception:  # noqa: BLE001
        _pg = False
    if _pg:
        session.execute(text("SET LOCAL lock_timeout = '10s'"))
        # Ownership from the study row is part of the preview identity; freeze it with the receipts.
        session.execute(text("LOCK TABLE historical_import_batches IN SHARE ROW EXCLUSIVE MODE"))
        for _t in PARTIAL_ORDER:
            session.execute(text(f"LOCK TABLE {_t} IN SHARE ROW EXCLUSIVE MODE"))
    receipts = _partial_receipts(session, selectors)
    sc = _partial_scope_from_receipts(session, receipts)
    before = {t: len(v) for t, v in sc.items()}
    total = sum(before.values())
    if exact and _partial_preview_token(selectors, receipts, sc) != expected_scope:
        raise PurgeAborted("SCOPE_CHANGED: run an exact dry run again")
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
