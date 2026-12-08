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
