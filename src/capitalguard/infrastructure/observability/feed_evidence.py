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
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional

NAMESPACE = "ops_feed"
KEY = "feed_evidence"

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
    for field in ("symbol", "outcome", "error_type", "reason_code", "phase"):
        value = record.get(field)
        if isinstance(value, str) and value and len(value) <= 64:
            out[field] = value
    for field in ("http_status", "close_code", "venue_code", "attempts"):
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
            # post-restart price and erase the gap (2026-12-30).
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
        "clients": clients,
    }


def _row(session):
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    return (session.query(TelegramPersistenceEntry)
            .filter_by(namespace=NAMESPACE, entry_key=KEY).one_or_none())


def load_evidence(session) -> Optional[Dict[str, Any]]:
    row = _row(session)
    if row is None:
        return None
    try:
        data = json.loads(row.payload)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save(session, data: Dict[str, Any]) -> None:
    from capitalguard.infrastructure.db.models.telegram_persistence import (
        TelegramPersistenceEntry,
    )
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    row = _row(session)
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
    previous = load_evidence(session)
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
    _save(session, data)
    return data


def persist_snapshot(session, feed: Any,
                     now: Optional[datetime] = None) -> None:
    """Store the latest degradation snapshot; restart facts survive."""
    data = load_evidence(session) or {
        "restart_reason": REASON_FIRST,
        "current_process": {"started_at": (now or _now()).isoformat()},
        "graceful_shutdown": False,
    }
    data["snapshot"] = sanitize_snapshot(feed)
    data["snapshot_at"] = (now or _now()).isoformat()
    _save(session, data)


def mark_graceful_shutdown(session) -> None:
    data = load_evidence(session)
    if data is None:
        return
    data["graceful_shutdown"] = True
    data["shutdown_at"] = _now().isoformat()
    _save(session, data)
