"""Model-vs-migration diff on a migrated PostgreSQL database (CI, fresh-postgres-migration job).

The unit tests build their database from the ORM models, so a column, a NOT NULL or a server default that the migrations
define differently is invisible to them (the UserTrade.open_size_percent incident). This script migrates nothing: it compares
`Base.metadata` with the database that `alembic upgrade head` just built, using Alembic's own compare_metadata, and keeps only
the differences that change runtime behaviour: tables, columns, nullability and server defaults. Index, constraint-name and type
spelling differences are out of scope on purpose (noisy, not behavioural).

Modes (env MODEL_DIFF_MODE): "enforce" (default) exits 1 on any difference that is not in the committed baseline
(scripts/model_migration_diff_baseline.json); "report" prints every difference and exits 0 (used to pin the first baseline).
Read-only: it only reads catalog tables of the throw-away CI database."""
from __future__ import annotations

import json
import os
import pathlib
import sys

BASELINE = pathlib.Path(__file__).with_name("model_migration_diff_baseline.json")
KEPT = {"add_table", "remove_table", "add_column", "remove_column", "modify_nullable", "modify_default"}


def _flatten(diffs):
    for d in diffs:
        if isinstance(d, list):  # alembic nests the per-column modify_* ops in a list
            yield from _flatten(d)
        else:
            yield d


def summarize(diffs) -> list[str]:
    """Stable one-line keys, e.g. 'modify_default user_trades.open_size_percent'. Pure function: unit-tested without a database."""
    out = set()
    for d in _flatten(diffs):
        kind = d[0]
        if kind not in KEPT:
            continue
        if kind in ("add_table", "remove_table"):
            out.add(f"{kind} {d[1].name}")
        elif kind in ("add_column", "remove_column"):
            out.add(f"{kind} {d[2]}.{d[3].name}")
        else:  # modify_nullable / modify_default: (kind, schema, table, column, info, existing, new)
            out.add(f"{kind} {d[2]}.{d[3]}")
    return sorted(out)


def new_differences(found: list[str], baseline: list[str]) -> list[str]:
    allowed = set(baseline)
    return [x for x in found if x not in allowed]


def exit_code(found: list[str], baseline: list[str], mode: str) -> int:
    """report: always 0 (prints only). enforce: 1 when there is any difference outside the baseline."""
    return 0 if mode == "report" else (1 if new_differences(found, baseline) else 0)


def render(found: list[str], baseline: list[str], mode: str) -> list[str]:
    """The log lines. In report mode the last line is BASELINE_JSON=<list>, ready to paste into the baseline file."""
    fresh = new_differences(found, baseline)
    lines = [f"model-vs-migration differences: total={len(found)} baseline={len(baseline)} new={len(fresh)} mode={mode}"]
    lines += [("NEW  " if x in fresh else "base ") + x for x in found]
    if mode == "report":
        lines.append("BASELINE_JSON=" + json.dumps(found))
    return lines


def main() -> int:
    from sqlalchemy import create_engine
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from capitalguard.infrastructure.db import models  # noqa: F401  (registers every model on Base.metadata)
    from capitalguard.infrastructure.db.models.base import Base

    url = os.environ["DATABASE_URL"]
    engine = create_engine(url)
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": False, "compare_server_default": True})
        found = summarize(compare_metadata(ctx, Base.metadata))
    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else []
    mode = os.getenv("MODEL_DIFF_MODE", "enforce")
    print("\n".join(render(found, baseline, mode)))
    return exit_code(found, baseline, mode)


if __name__ == "__main__":
    sys.exit(main())
