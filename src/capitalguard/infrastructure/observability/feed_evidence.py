"""Durable feed-degradation evidence across process restarts.

Degradation state lives in process memory, so an unexplained restart
(host recycle, crash, external deploy) wiped the very evidence needed
to name the failure layer (2026-12-29 ~11:19 Aden). This module keeps
one small JSON record in the existing telegram_persistence_entries
table (namespace ``ops_feed``): the current process start, whether the
previous process ended gracefully, and the last degradation snapshot.
Only bounded type/code/count/time facts are stored -- never raw error
text, URLs or secrets.
"""
from __future__ import annotations

import json
import threading
import weakref
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

NAMESPACE = "ops_feed"
KEY = "feed_evidence"
# Declared-gap holds live under their own key in the same owner-only
# namespace: the once-a-minute snapshot overwrite must never clobber
# them, and no user surface ever reads this namespace (owner decision
# 2026-12-30 08:04: system gaps are owner-only).
HOLDS_KEY = "evidence_gap_holds"
# Settlement debt for hold writes that did not land (stuck/failed at
# shutdown): its own key in the same owner-only namespace, so the
# debt itself survives the restart it was settled at and the next
# process recovers the holds instead of forgetting them.
HOLD_DEBT_KEY = "evidence_hold_write_debt"
_MAX_HOLDS = 512
_MAX_DEBT_ENTRIES = 512


class HoldStoreError(RuntimeError):
    """Durable holds unreadable or over capacity: fail closed, never
    silently drop a hold (reviewer HOLD 2026-12-30, blocker 3)."""

# Restart reasons named honestly from inside the process: a graceful
# shutdown marker proves a planned stop; its absence cannot separate
# host recycle from crash from external deploy, and says so.
REASON_FIRST = "first_record"
REASON_GRACEFUL = "graceful_shutdown"
REASON_UNGRACEFUL = "ungraceful_end_host_crash_or_deploy"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> Optional[str]:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str) and value:
        return value
    return None


def _clean_record(record: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(record, Mapping):
        return None
    out: Dict[str, Any] = {}
    for field in ("symbol", "market", "outcome", "error_type",
                  "reason_code", "phase"):
        value = record.get(field)
        if isinstance(value, str) and value and len(value) <= 64:
            out[field] = value
    for field in ("http_status", "close_code", "venue_code", "attempts",
                  "watermark_agg_id", "observed_head_agg_id"):
        value = record.get(field)
        if type(value) is int:
            out[field] = value
    at = _iso(record.get("at"))
    if at:
        out["at"] = at
    return out or None


def _clean_counts(value: Any) -> Dict[str, int]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k)[:32]: int(v) for k, v in list(value.items())[:32]
            if type(v) is int}


# ── Write serialization (reviewer HOLD 19030, blocker 2) ─────────────
# Both rows in this namespace are single JSON documents updated
# read-modify-write. Without serialization two writers interleaved
# (replace of identity A reading [A], add of identity B committing
# [A, B], replace then writing [A']) silently lose B's durable
# hold. Every writer therefore takes one lock before its read and
# holds it until the caller's transaction ends -- releasing at
# function return would reopen the window between flush and
# commit. In-process writers (asyncio.to_thread) serialize on the
# threading lock; a second process serializes on a PostgreSQL
# advisory transaction lock plus SELECT ... FOR UPDATE on the row.
# Re-entrant per session: one session may write both rows, or one
# row repeatedly, before committing. The in-process lock is keyed
# by engine: writers on one database serialize, while a session
# abandoned without commit/rollback/close (its transaction never
# ends) can only ever stall its own database, never every later
# writer in the process.
_WRITE_LOCKS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_WRITE_LOCKS_GUARD = threading.Lock()
_WRITE_LOCK_FALLBACK = threading.Lock()
_WRITE_LOCK_HELD = "capitalguard_feed_evidence_write_lock_held"
_WRITE_LOCK_LISTENER = "capitalguard_feed_evidence_write_lock_listener"
_WRITE_LOCK_ADVISORY_KEY = "capitalguard:ops_feed:feed_evidence_writes"


def _release_abandoned_lock(lock, info) -> None:
    if info.pop(_WRITE_LOCK_HELD, None) is lock:
        lock.release()


def _write_lock_for(session) -> threading.Lock:
    bind = None
    try:
        bind = session.get_bind()
    except Exception:
        bind = None
    engine = getattr(bind, "engine", bind)
    if engine is None:
        return _WRITE_LOCK_FALLBACK
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(engine)
        if lock is None:
            lock = threading.Lock()
            _WRITE_LOCKS[engine] = lock
        return lock


def _release_write_lock(session, transaction) -> None:
    # Root transaction end only: commit, rollback and close all end
    # it; a savepoint (nested) end must not release while the outer
    # transaction still carries the write.
    if transaction.parent is not None:
        return
    lock = session.info.pop(_WRITE_LOCK_HELD, None)
    if lock is not None:
        lock.release()


def _acquire_write_lock(session) -> None:
    if session.info.get(_WRITE_LOCK_HELD) is not None:
        return
    lock = _write_lock_for(session)
    lock.acquire()
    session.info[_WRITE_LOCK_HELD] = lock
    # Backstop for a session abandoned and later collected without
    # its transaction ever ending: releasing then cannot reopen a
    # live interleaving, the writer itself is gone.
    weakref.finalize(session, _release_abandoned_lock, lock,
                     session.info)
    if not session.info.get(_WRITE_LOCK_LISTENER):
        from sqlalchemy import event
        event.listen(session, "after_transaction_end",
                     _release_write_lock)
        session.info[_WRITE_LOCK_LISTENER] = True
    bind = None
    try:
        bind = session.get_bind()
    except Exception:
        bind = None
    if bind is not None and bind.dialect.name == "postgresql":
        from sqlalchemy import text
        # Covers the row-absent case a row lock cannot, and any
        # writer in another process; released by the database at
        # transaction end, exactly like the in-process lock.
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": _WRITE_LOCK_ADVISORY_KEY})


def _entry_query(session, entry_key):
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    # populate_existing: a session that read the row before taking
    # the write lock must re-read the committed payload after
    # waiting, never write back its identity-map copy.
    return (session.query(TelegramPersistenceEntry)
            .filter_by(namespace=NAMESPACE, entry_key=entry_key)
            .populate_existing())


def _locked_entry_row(session, entry_key):
    """Take the write lock, then read the row FOR UPDATE."""
    _acquire_write_lock(session)
    return _entry_query(session, entry_key).with_for_update() \
        .one_or_none()


def sanitize_snapshot(feed: Any) -> Dict[str, Any]:
    """Bounded degradation facts from a feed_diagnostics snapshot."""
    if not isinstance(feed, Mapping):
        return {}
    clients = []
    streamer = feed.get("streamer")
    raw_clients = streamer.get("clients") if isinstance(streamer, Mapping) else None
    for client in list(raw_clients or [])[:4]:
        if not isinstance(client, Mapping):
            continue
        clients.append({
            "market": str(client.get("market") or "")[:16],
            "connected": bool(client.get("connected")),
            "reconnect_attempts": int(client.get("reconnect_attempts") or 0),
            "degraded_symbols": [str(s)[:32] for s in
                                 list(client.get("degraded_symbols") or [])[:16]],
            # Durable watermarks: a restart during an outage must resume
            # recovery from the covered agg id, not seed from the
            # post-restart price and erase the gap (2026-12-30). The
            # producer caps these at the EVALUATED frontier (HOLD
            # 19065); transport_watermarks are never persisted here.
            "watermarks": {str(k)[:32]: int(v) for k, v in
                           list((client.get("watermarks") or {}).items())[:64]
                           if type(v) is int},
            "observed_heads": {str(k)[:32]: int(v) for k, v in
                               list((client.get("observed_heads") or {}).items())[:64]
                               if type(v) is int},
            "backfill_running": [str(s)[:32] for s in
                                 list(client.get("backfill_running") or [])[:16]],
            "backfill_failures": _clean_counts(client.get("backfill_failures")),
            "resync_total_failures": _clean_counts(
                client.get("resync_total_failures")),
            "last_ws_error": _clean_record(client.get("last_ws_error")),
            "last_backfill": _clean_record(client.get("last_backfill")),
            "last_unrecovered_gap": _clean_record(
                client.get("last_unrecovered_gap")),
        })
    return {
        "degraded_symbols": [str(s)[:40] for s in
                             list(feed.get("degraded_symbols") or [])[:16]],
        "evidence_gap_held": [str(s)[:64] for s in
                              list(feed.get("evidence_gap_held") or [])[:64]],
        "stop_edit_history": {
            str(k)[:64]: [[int(pt[0]), str(pt[1])[:32]]
                           for pt in list(v or [])[:64]
                           if isinstance(pt, (list, tuple)) and len(pt) == 2
                           and type(pt[0]) is int]
            for k, v in list((feed.get("stop_edit_history") or {}).items())[:512]
            if isinstance(v, (list, tuple))},
        "clients": clients,
    }


def _row(session):
    return _entry_query(session, KEY).one_or_none()


def _parse_evidence_row(row) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    try:
        data = json.loads(row.payload)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_evidence(session) -> Optional[Dict[str, Any]]:
    return _parse_evidence_row(_row(session))


def _save(session, data: Dict[str, Any], row=None) -> None:
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if row is None:
        row = _locked_entry_row(session, KEY)
    else:
        _acquire_write_lock(session)
    if row is None:
        session.add(TelegramPersistenceEntry(
            namespace=NAMESPACE, entry_key=KEY, payload=payload))
    else:
        row.payload = payload
    session.flush()


def record_process_start(session, *, build_commit: Optional[str] = None,
                         now: Optional[datetime] = None) -> Dict[str, Any]:
    """Name why this process replaced the previous one, preserving the
    previous process's last degradation snapshot as evidence."""
    now = now or _now()
    row = _locked_entry_row(session, KEY)
    previous = _parse_evidence_row(row)
    if not previous:
        reason = REASON_FIRST
        previous_process = None
    elif previous.get("graceful_shutdown"):
        reason = REASON_GRACEFUL
        previous_process = previous.get("current_process")
    else:
        reason = REASON_UNGRACEFUL
        previous_process = previous.get("current_process")
    data = {
        "restart_reason": reason,
        "restarted_at": now.isoformat(),
        "previous_process": previous_process,
        "previous_snapshot": (previous or {}).get("snapshot"),
        "previous_snapshot_at": (previous or {}).get("snapshot_at"),
        "current_process": {
            "started_at": now.isoformat(),
            "build_commit": (build_commit or "")[:64] or None,
        },
        "graceful_shutdown": False,
        "snapshot": None,
        "snapshot_at": None,
    }
    _save(session, data, row=row)
    return data


def persist_snapshot(session, feed: Any,
                     now: Optional[datetime] = None) -> None:
    """Store the latest degradation snapshot; restart facts survive."""
    row = _locked_entry_row(session, KEY)
    data = _parse_evidence_row(row) or {
        "restart_reason": REASON_FIRST,
        "current_process": {"started_at": (now or _now()).isoformat()},
        "graceful_shutdown": False,
    }
    data["snapshot"] = sanitize_snapshot(feed)
    data["snapshot_at"] = (now or _now()).isoformat()
    _save(session, data, row=row)


def mark_graceful_shutdown(session) -> None:
    row = _locked_entry_row(session, KEY)
    data = _parse_evidence_row(row)
    if data is None:
        return
    data["graceful_shutdown"] = True
    data["shutdown_at"] = _now().isoformat()
    _save(session, data, row=row)


# ── Declared-gap holds (durable, owner-only) ─────────────────────────
# A recommendation held after a declared evidence gap must stay held
# across a process restart/deploy: the in-memory set alone let a
# post-restart live price close a recommendation whose outage period
# was never proven (reviewer HOLD 2026-12-30, blocker 1). Holds are
# written synchronously at declaration and restored while the trigger
# index is built, before the streamer starts, so no live evaluation
# can precede the restore.

def _clean_hold(record: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(record, Mapping):
        return None
    key = record.get("key")
    item_type = record.get("item_type")
    item_id = record.get("id")
    if not isinstance(key, str) or not key or len(key) > 64:
        return None
    if item_type not in ("recommendation", "user_trade"):
        return None
    if type(item_id) is not int:
        return None
    out: Dict[str, Any] = {"key": key, "item_type": item_type, "id": item_id}
    for field in ("symbol", "market", "reason"):
        value = record.get(field)
        if isinstance(value, str) and value and len(value) <= 64:
            out[field] = value
    for field in ("watermark_agg_id", "observed_head_agg_id",
                  "cancel_stamp_ms", "window_start_ms", "window_end_ms",
                  "declared_at_ms", "replay_from_ms"):
        value = record.get(field)
        if type(value) is int:
            out[field] = value
    declared = _iso(record.get("declared_at"))
    if declared:
        out["declared_at"] = declared
    return out


def _holds_row(session):
    return _entry_query(session, HOLDS_KEY).one_or_none()


def load_holds(session) -> list:
    """Durable declared-gap holds; [] only when none were ever stored.

    An unreadable/corrupt/over-capacity payload raises HoldStoreError:
    the caller must not evaluate live prices until holds are read
    (fail closed), never treat corruption as "no holds"."""
    return _parse_holds_row(_holds_row(session))


def _parse_holds_row(row) -> list:
    if row is None:
        return []
    try:
        data = json.loads(row.payload)
    except (TypeError, ValueError) as exc:
        raise HoldStoreError("evidence-gap holds payload unreadable") from exc
    if not isinstance(data, list):
        raise HoldStoreError("evidence-gap holds payload is not a list")
    if len(data) > _MAX_HOLDS:
        raise HoldStoreError("evidence-gap holds over capacity")
    holds, seen = [], set()
    for record in data:
        clean = _clean_hold(record)
        if clean is None:
            raise HoldStoreError("evidence-gap hold record invalid")
        identity = (clean["key"], clean["item_type"], clean["id"])
        if identity in seen:
            for index, existing in enumerate(holds):
                if (existing["key"], existing["item_type"],
                        existing["id"]) == identity:
                    holds[index] = merge_hold(existing, clean)
                    break
            continue
        seen.add(identity)
        holds.append(clean)
    return holds


def merge_hold(existing: Dict[str, Any],
               record: Dict[str, Any]) -> Dict[str, Any]:
    """Union of two holds for one identity (reviewer HOLD 2026-12-30
    10:44, blocker 1): a second gap on an already-held item extends
    the marker, never replaces it -- earliest cursor/window start,
    latest head/window end -- so clearing requires re-simulating the
    union of both periods, not only the first."""
    merged = dict(existing)
    for field in ("symbol", "market", "reason"):
        if not merged.get(field) and record.get(field):
            merged[field] = record[field]
    for field in ("watermark_agg_id", "window_start_ms",
                  "declared_at_ms", "replay_from_ms"):
        values = [v for v in (existing.get(field), record.get(field))
                  if type(v) is int]
        if values:
            merged[field] = min(values)
    for field in ("observed_head_agg_id", "window_end_ms",
                  "cancel_stamp_ms"):
        values = [v for v in (existing.get(field), record.get(field))
                  if type(v) is int]
        if values:
            merged[field] = max(values)
    return merged


def _save_holds(session, holds, row=None) -> list:
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    payload = json.dumps(holds, ensure_ascii=False, sort_keys=True)
    if row is None:
        row = _locked_entry_row(session, HOLDS_KEY)
    else:
        _acquire_write_lock(session)
    if row is None:
        session.add(TelegramPersistenceEntry(
            namespace=NAMESPACE, entry_key=HOLDS_KEY, payload=payload))
    else:
        row.payload = payload
    session.flush()
    return holds


def ensure_holds_store(session) -> list:
    """Create the durable hold row if absent; never rewrite it.

    The legacy-migration marker must not load-modify-write the
    list: a marker write racing a clear could write the loaded
    list back after the remove committed and resurrect cleared
    holds. Serialized like every holds-row write (HOLD 19030):
    the existence check itself must not race a concurrent add."""
    row = _locked_entry_row(session, HOLDS_KEY)
    if row is None:
        return _save_holds(session, [], row=row)
    return _parse_holds_row(row)


def add_holds(session, new_holds) -> list:
    """Merge new holds into the durable set (idempotent per identity).

    Returns the full durable list. The caller owns the transaction;
    the write is flushed here so a commit failure is visible to the
    caller instead of silently losing the hold. Over capacity or an
    invalid record raises HoldStoreError and writes nothing -- holds
    are never silently truncated away. An empty write only ensures
    the store exists (see ensure_holds_store)."""
    if not new_holds:
        return ensure_holds_store(session)
    cleaned = []
    for record in new_holds or ():
        clean = _clean_hold(record)
        if clean is None:
            raise HoldStoreError("evidence-gap hold record invalid")
        cleaned.append(clean)
    row = _locked_entry_row(session, HOLDS_KEY)
    holds = _parse_holds_row(row)
    seen = {(h["key"], h["item_type"], h["id"]) for h in holds}
    for clean in cleaned:
        identity = (clean["key"], clean["item_type"], clean["id"])
        if identity in seen:
            # Union cursor/window facts: a second gap extends the
            # existing hold, it never narrows it.
            for index, existing in enumerate(holds):
                if (existing["key"], existing["item_type"],
                        existing["id"]) == identity:
                    holds[index] = merge_hold(existing, clean)
                    break
            continue
        seen.add(identity)
        holds.append(clean)
    if len(holds) > _MAX_HOLDS:
        raise HoldStoreError("evidence-gap holds over capacity")
    return _save_holds(session, holds, row=row)


def remove_holds(session, identities) -> list:
    """Drop holds whose replay completed (or whose item ended).

    Only ever called after the held period was re-simulated in true
    event order, or the item is no longer active. Returns the
    remaining durable list."""
    drop = {tuple(i) for i in (identities or ())}
    row = _locked_entry_row(session, HOLDS_KEY)
    holds = [h for h in _parse_holds_row(row)
             if (h["key"], h["item_type"], h["id"]) not in drop]
    return _save_holds(session, holds, row=row)


def replace_holds(session, records) -> list:
    """Set the durable record for each identity to exactly the
    standing hold, in one transaction.

    Compensates a stale write that merged a previous episode's
    bounds into a successor's row (reviewer HOLD 19026): merging
    can only widen, so shrinking back to the standing hold needs
    an atomic replace -- never a remove-then-add window in which
    a crash would lose the standing hold entirely."""
    by_identity = {}
    for record in records or ():
        clean = _clean_hold(record)
        if clean is None:
            raise HoldStoreError("evidence-gap hold record invalid")
        by_identity[(clean["key"], clean["item_type"],
                     clean["id"])] = clean
    cleaned = list(by_identity.values())
    replace = {(h["key"], h["item_type"], h["id"]) for h in cleaned}
    row = _locked_entry_row(session, HOLDS_KEY)
    holds = [h for h in _parse_holds_row(row)
             if (h["key"], h["item_type"], h["id"]) not in replace]
    holds.extend(cleaned)
    if len(holds) > _MAX_HOLDS:
        raise HoldStoreError("evidence-gap holds over capacity")
    return _save_holds(session, holds, row=row)


def holds_store_exists(session) -> bool:
    """True once any build with the durable hold store has run."""
    return _holds_row(session) is not None


# ── Hold-write settlement debt (durable, owner-only) ─────────────────
# A hold write that sticks or fails during shutdown is settled by
# name as outstanding debt. That settlement must itself be durable:
# in memory alone it died with the process, so the next start never
# learned the hold existed and a live price could judge the very
# period the hold was declared for. Entries carry the full hold
# records (union-merged per identity), the settlement reason and
# the bounded error type; startup re-holds and re-persists them,
# and a landed hold write clears its debt in the same transaction.

def _clean_debt_entry(entry: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(entry, Mapping):
        return None
    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason or len(reason) > 64:
        return None
    records = []
    seen = set()
    for record in entry.get("records") or ():
        clean = _clean_hold(record)
        if clean is None:
            return None
        identity = (clean["key"], clean["item_type"], clean["id"])
        if identity in seen:
            for index, existing in enumerate(records):
                if (existing["key"], existing["item_type"],
                        existing["id"]) == identity:
                    records[index] = merge_hold(existing, clean)
                    break
            continue
        seen.add(identity)
        records.append(clean)
    if not records:
        return None
    out: Dict[str, Any] = {"reason": reason, "records": records}
    error = entry.get("error")
    if isinstance(error, str) and error and len(error) <= 64:
        out["error"] = error
    settled = _iso(entry.get("settled_at"))
    if settled:
        out["settled_at"] = settled
    return out


def _debt_identities(entry) -> tuple:
    return tuple(sorted(
        (r["key"], r["item_type"], r["id"])
        for r in entry.get("records") or ()))


def _parse_debt_row(row) -> list:
    if row is None:
        return []
    try:
        data = json.loads(row.payload)
    except (TypeError, ValueError) as exc:
        raise HoldStoreError(
            "evidence hold-write debt payload unreadable") from exc
    if not isinstance(data, list):
        raise HoldStoreError(
            "evidence hold-write debt payload is not a list")
    if len(data) > _MAX_DEBT_ENTRIES:
        raise HoldStoreError("evidence hold-write debt over capacity")
    entries = []
    for entry in data:
        clean = _clean_debt_entry(entry)
        if clean is None:
            raise HoldStoreError(
                "evidence hold-write debt entry invalid")
        entries.append(clean)
    return entries


def load_hold_write_debt(session) -> list:
    """Durable settlement debt; [] only when none was ever stored.

    Corrupt/over-capacity payloads raise HoldStoreError (fail
    closed): unreadable debt is never read as \"no debt\"."""
    return _parse_debt_row(_entry_query(session, HOLD_DEBT_KEY)
                           .one_or_none())


def _save_debt(session, entries, row=None) -> list:
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    payload = json.dumps(entries, ensure_ascii=False, sort_keys=True)
    if row is None:
        row = _locked_entry_row(session, HOLD_DEBT_KEY)
    else:
        _acquire_write_lock(session)
    if row is None:
        session.add(TelegramPersistenceEntry(
            namespace=NAMESPACE, entry_key=HOLD_DEBT_KEY,
            payload=payload))
    else:
        row.payload = payload
    session.flush()
    return entries


def record_hold_write_debt(session, new_entries) -> list:
    """Merge settlement entries into the durable debt (idempotent
    per reason+identities, records union-merged per identity).

    Over capacity or an invalid entry raises HoldStoreError and
    writes nothing -- debt is never silently truncated away."""
    cleaned = []
    for entry in new_entries or ():
        clean = _clean_debt_entry(entry)
        if clean is None:
            raise HoldStoreError(
                "evidence hold-write debt entry invalid")
        cleaned.append(clean)
    if not cleaned:
        return load_hold_write_debt(session)
    row = _locked_entry_row(session, HOLD_DEBT_KEY)
    entries = _parse_debt_row(row)
    for clean in cleaned:
        key = (clean["reason"], _debt_identities(clean))
        for index, existing in enumerate(entries):
            if (existing["reason"],
                    _debt_identities(existing)) == key:
                merged = dict(existing)
                by_identity = {
                    (r["key"], r["item_type"], r["id"]): r
                    for r in existing["records"]}
                for record in clean["records"]:
                    identity = (record["key"], record["item_type"],
                                record["id"])
                    prior = by_identity.get(identity)
                    by_identity[identity] = merge_hold(
                        prior, record) if prior is not None else record
                merged["records"] = list(by_identity.values())
                if clean.get("error"):
                    merged["error"] = clean["error"]
                if clean.get("settled_at"):
                    merged["settled_at"] = clean["settled_at"]
                entries[index] = merged
                break
        else:
            entries.append(clean)
    if len(entries) > _MAX_DEBT_ENTRIES:
        raise HoldStoreError("evidence hold-write debt over capacity")
    return _save_debt(session, entries, row=row)


def clear_hold_write_debt(session, identities) -> list:
    """Drop debt records whose hold landed (or was cleared durably).

    Called inside the same transaction as the landed hold write,
    so debt and hold can never disagree across a crash. Absent
    debt row is a no-op and never creates one."""
    drop = {tuple(i) for i in (identities or ())}
    if not drop:
        return load_hold_write_debt(session)
    row = _locked_entry_row(session, HOLD_DEBT_KEY)
    if row is None:
        return []
    entries = []
    for entry in _parse_debt_row(row):
        kept = [r for r in entry["records"]
                if (r["key"], r["item_type"], r["id"]) not in drop]
        if kept:
            entries.append({**entry, "records": kept})
    return _save_debt(session, entries, row=row)


def legacy_gap_scopes(data) -> list:
    """Declared-gap scopes a pre-durable (d2e) build left behind.

    Reviewer HOLD 2026-12-30 10:44, blocker 5: d2e holds lived in
    memory only -- its snapshot never wrote an ``evidence_gap_held``
    field, so reading one migrates nothing. What d2e did persist is
    the declared gap itself (``last_unrecovered_gap`` per client).
    When that evidence exists and the durable hold store was never
    written, the held identities are unknowable: fail closed by
    holding every active trigger on the gap scope and re-simulating
    it from its recorded history. Exact ``KEY#id`` strings, when a
    later diagnostic snapshot carries them, name held items directly
    and are returned as records too."""
    snap = _snapshot_of(data)
    scopes = []
    for client in snap.get("clients") or []:
        if not isinstance(client, Mapping):
            continue
        gap = client.get("last_unrecovered_gap")
        if not isinstance(gap, Mapping):
            continue
        symbol = gap.get("symbol")
        if not isinstance(symbol, str) or not symbol:
            continue
        market = gap.get("market") or client.get("market") or "Futures"
        scope = {"symbol": symbol.upper(), "market": str(market)}
        for field in ("watermark_agg_id", "observed_head_agg_id"):
            if type(gap.get(field)) is int:
                scope[field] = gap[field]
        if scope not in scopes:
            scopes.append(scope)
    records = []
    for entry in snap.get("evidence_gap_held") or []:
        if not isinstance(entry, str) or "#" not in entry:
            continue
        key, _, tid = entry.rpartition("#")
        if not key or not tid.isdigit():
            continue
        records.append({
            "key": key, "item_type": "recommendation", "id": int(tid),
            "symbol": key.partition(":")[0],
            "market": key.partition(":")[2] or "Futures",
            "reason": "LEGACY_EVIDENCE_GAP",
        })
    return scopes, records


def _snapshot_of(data):
    if not isinstance(data, dict):
        return {}
    snap = data.get("snapshot")
    if isinstance(snap, dict) and snap:
        return snap
    prev = data.get("previous_snapshot")
    return prev if isinstance(prev, dict) else {}



def stop_history_from_evidence(data) -> dict:
    hist = _snapshot_of(data).get("stop_edit_history")
    return hist if isinstance(hist, dict) else {}


def save_stop_history(session, stop_history) -> None:
    """Persist stop-edit history immediately (not only on the 60s
    snapshot): a crash right after a stop edit must not lose it.
    Holds have their own single durable path (add_holds/load_holds)."""
    row = _locked_entry_row(session, KEY)
    data = _parse_evidence_row(row) or {
        "restart_reason": REASON_FIRST,
        "current_process": {"started_at": _now().isoformat()},
        "graceful_shutdown": False,
    }
    snap = data.get("snapshot")
    if not isinstance(snap, dict):
        snap = dict(_snapshot_of(data))
        data["snapshot"] = snap
    snap["stop_edit_history"] = {
        str(k)[:64]: [[int(pt[0]), str(pt[1])[:32]]
                       for pt in list(v or [])[:64]
                       if isinstance(pt, (list, tuple)) and len(pt) == 2
                       and type(pt[0]) is int]
        for k, v in list((stop_history or {}).items())[:512]
        if isinstance(v, (list, tuple))}
    data["snapshot_at"] = _now().isoformat()
    _save(session, data, row=row)
