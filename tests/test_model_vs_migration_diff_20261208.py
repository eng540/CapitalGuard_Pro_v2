"""CI item (b): the model-vs-migration diff script. The comparison logic is tested here with real Alembic diffs on SQLite (no server
needed); the Postgres run itself happens in the CI fresh-postgres-migration job."""
import importlib.util
import json
import pathlib

import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

_spec = importlib.util.spec_from_file_location("vmd", pathlib.Path("scripts/verify_model_vs_migration_diff.py"))
vmd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vmd)


def _diff(db_ddl, model_md):
    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        for ddl in db_ddl:
            c.exec_driver_sql(ddl)
    with eng.connect() as c:
        ctx = MigrationContext.configure(c, opts={"compare_type": False, "compare_server_default": True})
        return vmd.summarize(compare_metadata(ctx, model_md))


def _md(**cols):
    md = sa.MetaData()
    sa.Table("t", md, sa.Column("id", sa.Integer, primary_key=True), *[sa.Column(n, *a, **k) for n, (a, k) in cols.items()])
    return md


def test_identical_schema_has_no_difference():
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, x NUMERIC NOT NULL DEFAULT 100)"],
                 _md(x=((sa.Numeric,), dict(nullable=False, server_default="100")))) == []


def test_a_dropped_server_default_is_reported():  # the open_size_percent shape: model default, migration none (or the reverse)
    out = _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, x NUMERIC NOT NULL)"],
                _md(x=((sa.Numeric,), dict(nullable=False, server_default="100"))))
    assert out == ["modify_default t.x"]


def test_a_nullability_difference_is_reported():
    out = _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, x NUMERIC)"], _md(x=((sa.Numeric,), dict(nullable=False))))
    assert out == ["modify_nullable t.x"]


def test_missing_and_extra_columns_and_tables_are_reported():
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY)"], _md(x=((sa.Numeric,), dict(nullable=True)))) == ["add_column t.x"]
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, y NUMERIC)"], _md()) == ["remove_column t.y"]
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY)", "CREATE TABLE u (id INTEGER NOT NULL PRIMARY KEY)"], _md()) == ["remove_table u"]
    md = _md()
    sa.Table("w", md, sa.Column("id", sa.Integer, primary_key=True))
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY)"], md) == ["add_table w"]


def test_index_and_type_spelling_differences_are_out_of_scope():
    assert _diff(["CREATE TABLE t (id INTEGER NOT NULL PRIMARY KEY, x VARCHAR(10))", "CREATE INDEX ix_x ON t (x)"],
                 _md(x=((sa.String(20),), dict(nullable=True)))) == []


def test_baseline_subtraction_only_lets_new_differences_through():
    assert vmd.new_differences(["modify_default t.x", "add_column t.y"], ["modify_default t.x"]) == ["add_column t.y"]
    assert vmd.new_differences([], ["modify_default t.x"]) == []
    assert vmd.new_differences(["a"], []) == ["a"]


def test_exit_code_enforce_fails_on_new_differences_report_never_fails():
    assert vmd.exit_code(["a"], [], "enforce") == 1 and vmd.exit_code(["a"], ["a"], "enforce") == 0 and vmd.exit_code([], [], "enforce") == 0
    assert vmd.exit_code(["a"], [], "report") == 0


def test_baseline_file_is_a_json_list_of_known_difference_keys():
    data = json.loads(vmd.BASELINE.read_text())
    assert isinstance(data, list) and all(isinstance(x, str) and x.split(" ")[0] in vmd.KEPT for x in data)


def test_ci_runs_the_script_in_the_fresh_postgres_job_after_alembic_head():
    ci = pathlib.Path(".github/workflows/ci.yml").read_text()
    i = ci.index("fresh-postgres-migration:"); j = ci.index("postgres-integration-tests:")
    job = ci[i:j]
    assert job.index("alembic upgrade head") < job.index("verify_model_vs_migration_diff.py")


def test_the_script_is_read_only():
    src = pathlib.Path("scripts/verify_model_vs_migration_diff.py").read_text()
    for bad in ("create_all", "drop_all", ".execute(", "commit(", "upgrade(", "INSERT", "UPDATE ", "DELETE", "ALTER "):
        assert bad not in src, bad


def test_report_mode_prints_the_baseline_json_line_and_enforce_does_not():
    rep = vmd.render(["modify_default t.x"], [], "report")
    assert rep[-1] == 'BASELINE_JSON=["modify_default t.x"]' and rep[0].endswith("mode=report")
    assert not any(l.startswith("BASELINE_JSON=") for l in vmd.render(["modify_default t.x"], [], "enforce"))
    assert vmd.render(["a", "b"], ["a"], "enforce")[1:] == ["base a", "NEW  b"]


def test_the_pinned_baseline_is_exactly_the_nine_reviewed_differences():
    assert json.loads(vmd.BASELINE.read_text()) == [
        "modify_default ai_retry_jobs.kind", "modify_default channel_catalog.is_active", "modify_default dedup_ledger.outcome",
        "modify_default scoped_identity_counters.next_value", "modify_default scoped_identity_counters.scope_id",
        "modify_default user_trades.status", "modify_default watched_channels.is_active",
        "remove_table migration_audit_orphan_channel_refs", "remove_table migration_audit_reconcile_log"]


def test_the_workflow_sets_enforce_explicitly_and_the_script_default_is_enforce_too():
    ci = pathlib.Path(".github/workflows/ci.yml").read_text()
    job = ci[ci.index("fresh-postgres-migration:"):ci.index("postgres-integration-tests:")]
    assert "MODEL_DIFF_MODE: enforce" in job and "MODEL_DIFF_MODE: report" not in job
    assert 'os.getenv("MODEL_DIFF_MODE", "enforce")' in pathlib.Path("scripts/verify_model_vs_migration_diff.py").read_text()


def test_no_pinned_difference_hides_a_missing_column_or_a_nullability_change():
    kinds = {x.split(" ")[0] for x in json.loads(vmd.BASELINE.read_text())}
    assert kinds <= {"modify_default", "remove_table"}  # add_column / remove_column / modify_nullable are never baselined
