"""Dry-run for the replay-run end backfill (owner item 5): selects exactly Waffar's null-only scope and never writes."""
import importlib.util
import json
from pathlib import Path

from sqlalchemy import create_engine, text

_spec = importlib.util.spec_from_file_location("bf", Path(__file__).resolve().parents[1] / "scripts" / "backfill_replay_run_ends_dry_run.py")
bf = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(bf)

W = "2026-01-10 00:00:00"


def _db():
    e = create_engine("sqlite://")
    with e.begin() as c:
        c.execute(text("CREATE TABLE historical_replay_runs (id INTEGER PRIMARY KEY, status TEXT, coverage_ratio REAL, window_end TEXT, actual_end TEXT, "
                       "provider_endpoint TEXT, provider_metadata TEXT, result_json TEXT)"))
        def add(i, status="COMPLETED", ratio=1.0, actual=None, endpoint="ADAPTIVE_DAILY_1M", meta=None, res=None):
            c.execute(text("INSERT INTO historical_replay_runs VALUES (:i,:s,:r,:w,:a,:p,:m,:j)"), dict(
                i=i, s=status, r=ratio, w=W, a=actual, p=endpoint, m=json.dumps(meta if meta is not None else {"macro_chunks": []}), j=json.dumps(res or {})))
        add(1, res={"termination_reason": "HORIZON_REACHED_ACTIVE", "exit_timestamp": None})   # both fields
        add(2, status="COMPLETED_UNVERIFIABLE", res={"termination_reason": "LIFECYCLE_COMPLETED", "exit_timestamp": "x"})  # actual_end only
        add(3, ratio=0.99)                                                       # coverage below 1
        add(4, meta={"macro_chunks": [{"a": 1}]})                                # has macro chunks
        add(5, endpoint="OTHER")                                                 # other endpoint
        add(6, status="REPLAY_PARTIAL")                                          # other status
        add(7, actual="2026-01-09 00:00:00", res={"termination_reason": "HORIZON_REACHED_UNTRIGGERED", "exit_timestamp": "2026-01-09"})  # filled
    return e


def test_plan_selects_only_the_null_only_scope():
    e = _db()
    with e.connect() as c:
        p = bf.plan(c)
    assert [x["id"] for x in p["actual_end"]] == [1, 2]
    assert [x["id"] for x in p["exit_timestamp"]] == [1]
    assert p["skipped"] == {"coverage_below_1": 1, "has_macro_chunks": 1, "already_filled": 1}
    assert all(x["to"] == W for x in p["actual_end"] + p["exit_timestamp"])


def test_ids_filter_and_no_write():
    e = _db()
    with e.connect() as c:
        before = c.execute(text("SELECT * FROM historical_replay_runs ORDER BY id")).all()
        p = bf.plan(c, [2, 7])
        after = c.execute(text("SELECT * FROM historical_replay_runs ORDER BY id")).all()
    assert p["considered"] == 2 and [x["id"] for x in p["actual_end"]] == [2]
    assert before == after


def test_script_issues_only_select():
    src = Path(bf.__file__).read_text()
    for word in ("UPDATE ", "INSERT ", "DELETE ", "ALTER ", "DROP "):
        assert word not in src.split('"""', 2)[2].replace("'UPDATE", "")
