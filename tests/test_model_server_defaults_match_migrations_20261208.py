"""A model column that is NOT NULL and declares a server_default while the migrated schema has none (dropped by a migration) passes
every test (test DBs are built from the model) and fails live at INSERT (user_trades.open_size_percent, found 2026-12-08). This
static check reads the alembic revisions in order and compares the final state per (table, column) with the model."""
import ast
import glob
from pathlib import Path

import capitalguard.infrastructure.db.models  # noqa: F401  (registers every table)
from capitalguard.infrastructure.db.models.base import Base

ROOT = Path(__file__).resolve().parents[1]


def _s(n):
    return n.value if isinstance(n, ast.Constant) else None


def migrated_defaults():
    state = {}

    def col_of(c, table, f):
        if isinstance(c, ast.Call) and getattr(c.func, "attr", getattr(c.func, "id", "")) == "Column" and c.args and _s(c.args[0]):
            kw = {k.arg: k.value for k in c.keywords}
            state[(table, _s(c.args[0]))] = {"sd": "server_default" in kw, "f": f}

    for path in sorted(glob.glob(str(ROOT / "alembic" / "versions" / "*.py"))):
        f = Path(path).name
        for n in ast.walk(ast.parse(Path(path).read_text())):
            if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Attribute):
                continue
            a = n.func.attr
            if a == "create_table" and n.args and _s(n.args[0]):
                for c in n.args[1:]:
                    col_of(c, _s(n.args[0]), f)
            elif a == "add_column" and len(n.args) >= 2 and _s(n.args[0]):
                col_of(n.args[1], _s(n.args[0]), f)
            elif a == "alter_column" and len(n.args) >= 2 and _s(n.args[0]):
                kw = {k.arg: k.value for k in n.keywords}
                if "server_default" in kw:
                    dropped = isinstance(kw["server_default"], ast.Constant) and kw["server_default"].value is None
                    state.setdefault((_s(n.args[0]), _s(n.args[1])), {"sd": False, "f": "?"})["sd"] = not dropped
    return state


def offenders():
    state = migrated_defaults()
    bad = []
    for t in Base.metadata.sorted_tables:
        for c in t.columns:
            if c.nullable or c.primary_key or c.default is not None:
                continue
            st = state.get((t.name, c.name))
            if st is not None and not st["sd"] and c.server_default is not None:
                bad.append(f"{t.name}.{c.name} (migration {st['f']} leaves no default, the model declares one)")
    return bad


def test_no_model_server_default_that_a_migration_dropped():
    assert offenders() == []


def test_the_check_sees_the_known_dropped_default():
    st = migrated_defaults()[("user_trades", "open_size_percent")]
    assert st["sd"] is False and st["f"].startswith("20251208")


def test_user_trade_open_size_is_supplied_by_the_orm_not_the_database():
    from capitalguard.infrastructure.db.models import UserTrade
    col = UserTrade.__table__.c.open_size_percent
    assert col.server_default is None and str(col.default.arg) == "100.00"
