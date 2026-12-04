"""One-shot SELECT-only production audit (owner yes 58545040). Runs inside a READ ONLY transaction, prints ids,
statuses, counts and timestamps only (never raw post text, never secrets). Enabled by CG_READONLY_AUDIT=1 in the entrypoint."""
import json
import sys

from sqlalchemy import text

from capitalguard.infrastructure.db.base import engine  # noqa: E402

QUERIES = {
    "signals": """SELECT s.id, s.public_ref, s.asset, s.side, s.entry, s.stop_loss, s.decision_timestamp, s.status,
        m.id AS mat_id, r.id AS rev_id, r.revision_number, cm.source_chat_id, cm.external_message_id, left(r.content_hash,10) AS h,
        rr.id AS run_id, rr.status AS run_status, rr."interval" AS iv, rr.coverage_ratio
        FROM historical_signals s
        LEFT JOIN historical_signal_materializations m ON m.signal_id = s.id
        LEFT JOIN historical_message_revisions r ON r.id = m.revision_id
        LEFT JOIN historical_canonical_messages cm ON cm.id = r.message_id
        LEFT JOIN historical_replay_runs rr ON rr.materialization_id = m.id
        ORDER BY s.id DESC LIMIT 80""",
    "receipts_300_325": """SELECT id, validation_status, created_at, source_chat_id, source_message_id, source_message_revision,
        left(content_hash,10) AS h, metadata_json::text AS meta FROM historical_forward_receipts WHERE id BETWEEN 300 AND 325 ORDER BY id""",
    "messages_multi_revision": """SELECT cm.id, cm.source_chat_id, cm.external_message_id, count(r.id) AS revisions
        FROM historical_canonical_messages cm JOIN historical_message_revisions r ON r.message_id = cm.id
        GROUP BY cm.id HAVING count(r.id) > 1 ORDER BY cm.id DESC LIMIT 20""",
    "duplicate_trade_events": """SELECT user_trade_id, event_type, count(*) AS n FROM user_trade_events
        GROUP BY user_trade_id, event_type HAVING count(*) > 1 AND event_type NOT IN ('SL_UPDATED','TP_UPDATED','DATA_UPDATED','PARTIAL','MANUAL_PARTIAL_CLOSE','SOURCE_PARTIAL')
        ORDER BY n DESC LIMIT 30""",
    "alembic_version": "SELECT version_num FROM alembic_version",
}


def _meta(raw):
    try:
        d = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        return {}
    keep = ("intake_mode", "ai_routing", "ai_retry")
    out = {k: d.get(k) for k in keep if k in d}
    if isinstance(out.get("ai_retry"), dict):
        out["ai_retry"] = {k: v for k, v in out["ai_retry"].items() if k in ("notified", "attempts", "next_at", "last_error_type")}
    if isinstance(out.get("ai_routing"), dict):
        out["ai_routing"] = {k: v for k, v in out["ai_routing"].items() if k in ("mode", "status", "route", "reason")}
    return out


def main() -> int:
    with engine.connect() as conn:
        tx = conn.begin()
        if conn.dialect.name == "postgresql":
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL statement_timeout = 15000"))
        for name, sql in QUERIES.items():
            try:
                rows = conn.execute(text(sql)).mappings().all()
            except Exception as exc:  # report and continue with the next query
                print(f"RO_AUDIT {name} ERROR {type(exc).__name__}", flush=True)
                tx.rollback()
                tx = conn.begin()
                if conn.dialect.name == "postgresql":
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                continue
            print(f"RO_AUDIT {name} rows={len(rows)}", flush=True)
            for r in rows:
                d = {k: (str(v) if v is not None else None) for k, v in r.items() if k != "meta"}
                if "meta" in r:
                    d["meta"] = _meta(r["meta"])
                print("RO_AUDIT " + name + " " + json.dumps(d, ensure_ascii=False, default=str), flush=True)
        tx.rollback()
    print("RO_AUDIT done", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
