"""Dry-run for the replay-run end backfill (owner item 5): selects exactly Waffar's null-only scope and never writes."""
import importlib.util
import json
from pathlib import Path

from sqlalchemy import create_engine, text

_spec = importlib.util.spec_from_file_location("bf", Path(__file__).resolve().parents[1] / "scripts" / "backfill_replay_run_ends_dry_run.py")
bf = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(bf)

WS = "2026-01-09 23:55:30"      # unaligned start: the last 1m grid candle is NOT window_end
W = "2026-01-10 00:00:30"


def _db():
    e = create_engine("sqlite://")
    with e.begin() as c:
        c.execute(text("CREATE TABLE historical_replay_runs (id INTEGER PRIMARY KEY, status TEXT, coverage_ratio REAL, window_start TEXT, window_end TEXT, actual_end TEXT, "
                       "provider_endpoint TEXT, provider_metadata TEXT, result_json TEXT)"))
        def add(i, status="COMPLETED", ratio=1.0, actual=None, endpoint="ADAPTIVE_DAILY_1M", meta=None, res=None):
            c.execute(text("INSERT INTO historical_replay_runs VALUES (:i,:s,:r,:ws,:w,:a,:p,:m,:j)"), dict(
                i=i, s=status, r=ratio, ws=WS, w=W, a=actual, p=endpoint, m=json.dumps(meta if meta is not None else {"macro_chunks": []}), j=json.dumps(res or {})))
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
    assert all(x["to"] == "2026-01-10 00:00:00+00:00" for x in p["actual_end"])     # last 1m grid candle open time (window_end is 00:00:30)
    assert all(x["to"] == "2026-01-10T00:00:30+00:00" for x in p["exit_timestamp"])   # window_end as isoformat, exactly as the live writer stores run.exit_timestamp.isoformat()


def test_actual_end_follows_the_live_coverage_grid_rule_not_window_end():
    from datetime import datetime, timedelta, timezone
    from capitalguard.domain.coverage import calculate_historical_coverage
    ws, we = datetime(2026, 1, 9, 23, 55, 30, tzinfo=timezone.utc), datetime(2026, 1, 10, 0, 0, 30, tzinfo=timezone.utc)
    opens, t = [], datetime(2026, 1, 9, 23, 56, tzinfo=timezone.utc)
    while t <= we:
        opens.append(t); t += timedelta(minutes=1)
    live = calculate_historical_coverage(requested_start=ws, requested_end=we, candle_times=opens, interval=timedelta(minutes=1))
    assert bf.grid_end(ws, we) == live.actual_end != we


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


def test_main_changes_nothing_in_the_table(tmp_path, monkeypatch, capsys):
    dbfile = tmp_path / "runs.db"
    e = create_engine(f"sqlite:///{dbfile}")
    with e.begin() as c:
        c.execute(text("CREATE TABLE historical_replay_runs (id INTEGER PRIMARY KEY, status TEXT, coverage_ratio REAL, window_start TEXT, window_end TEXT, actual_end TEXT, "
                       "provider_endpoint TEXT, provider_metadata TEXT, result_json TEXT)"))
        c.execute(text("INSERT INTO historical_replay_runs VALUES (1,'COMPLETED',1.0,:ws,:w,NULL,'ADAPTIVE_DAILY_1M','{}',:j)"),
                  dict(ws=WS, w=W, j=json.dumps({"termination_reason": "HORIZON_REACHED_ACTIVE", "exit_timestamp": None})))
    def dump():
        with e.connect() as c:
            return c.execute(text("SELECT * FROM historical_replay_runs ORDER BY id")).all()
    before = dump()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{dbfile}")
    assert bf.main([]) == 0 and bf.main(["--json"]) == 0
    out = capsys.readouterr().out
    assert "would_set_actual_end=1" in out and "would_set_exit_timestamp=1" in out
    assert dump() == before
