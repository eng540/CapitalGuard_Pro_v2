"""READ-ONLY dry-run: which historical_replay_runs rows a null-only backfill WOULD fill. It never writes.

Rule (Waffar's scope, owner item 5), null-only and idempotent:
  run.provider_endpoint == 'ADAPTIVE_DAILY_1M', run.status in (COMPLETED, COMPLETED_UNVERIFIABLE), coverage_ratio >= 1.0,
  provider_metadata.macro_chunks empty/missing:
    actual_end IS NULL                       -> would set actual_end = the last 1m grid candle of [window_start, window_end] by the SAME rule the
                                                live writer's coverage uses (domain/coverage._expected_market_grid: its last expected candle open
                                                time, which can be up to one minute before window_end); it feeds the live tracking boundary
    result_json.termination_reason starts with HORIZON_REACHED and result_json.exit_timestamp is null
                                             -> would set result_json.exit_timestamp = window_end as isoformat (the live writer stores run.exit_timestamp.isoformat())
Rows already filled are never touched (second run reports 0). There is NO apply mode here: the migration is not in the repository.

Usage: DATABASE_URL=... python scripts/backfill_replay_run_ends_dry_run.py [--ids 592,593] [--json]
The connection is opened and rolled back; only SELECT is issued."""
from __future__ import annotations

import argparse
import json
import os
import sys

from datetime import datetime, timezone

from sqlalchemy import create_engine, text

from capitalguard.domain.coverage import _expected_market_grid, interval_delta

def _obj(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _dt(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def grid_end(window_start, window_end):
    """The actual_end the live writer would store for a fully covered 1m window (its last expected candle's open time)."""
    return _expected_market_grid(requested_start=_dt(window_start), requested_end=_dt(window_end), interval=interval_delta("1m"))[1]


def plan(conn, ids=None) -> dict:
    rows = conn.execute(text(
        "SELECT id, status, coverage_ratio, window_start, window_end, actual_end, provider_metadata, result_json FROM historical_replay_runs "
        "WHERE provider_endpoint = 'ADAPTIVE_DAILY_1M' AND status IN ('COMPLETED','COMPLETED_UNVERIFIABLE') ORDER BY id")).mappings().all()
    want = set(ids) if ids else None
    out = {"considered": 0, "actual_end": [], "exit_timestamp": [], "skipped": {"coverage_below_1": 0, "has_macro_chunks": 0, "already_filled": 0}}
    for r in rows:
        if want is not None and r["id"] not in want:
            continue
        out["considered"] += 1
        if r["coverage_ratio"] is None or float(r["coverage_ratio"]) < 1.0:
            out["skipped"]["coverage_below_1"] += 1
            continue
        meta = _obj(r["provider_metadata"]) or {}
        if meta.get("macro_chunks"):
            out["skipped"]["has_macro_chunks"] += 1
            continue
        res = _obj(r["result_json"]) or {}
        filled = True
        if r["actual_end"] is None and r["window_end"] is not None:
            out["actual_end"].append({"id": r["id"], "to": str(grid_end(r["window_start"], r["window_end"]))}); filled = False
        if str(res.get("termination_reason") or "").startswith("HORIZON_REACHED") and res.get("exit_timestamp") is None and r["window_end"] is not None:
            out["exit_timestamp"].append({"id": r["id"], "to": _dt(r["window_end"]).isoformat()}); filled = False
        if filled:
            out["skipped"]["already_filled"] += 1
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is required", file=sys.stderr)
        return 2
    ids = [int(x) for x in a.ids.split(",") if x.strip()] or None
    engine = create_engine(url)
    with engine.connect() as conn:
        res = plan(conn, ids)
        conn.rollback()
    if a.json:
        print(json.dumps(res, indent=2, default=str))
    else:
        print(f"considered={res['considered']} would_set_actual_end={len(res['actual_end'])} would_set_exit_timestamp={len(res['exit_timestamp'])} skipped={res['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
