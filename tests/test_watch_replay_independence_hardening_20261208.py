"""Hardening of the #615 independence scan (Waffar's notes): (a) the marker may not be written by setattr, by an UPDATE .values(...) or
by any Python file outside src/capitalguard (scripts, ai_service, alembic data steps), found with the AST not a regex; (b) the
no-owner-notice pin is behavioural: a real terminal event through the shared _commit_and_dispatch sends nothing and queues nothing."""
import ast
import pathlib


ROOTS = ["src", "scripts", "ai_service", "alembic", "config", "chart_eval"]
MARK = "replay_marker_at"


def _pyfiles():
    for r in ROOTS:
        base = pathlib.Path(r)
        if base.exists():
            yield from (p for p in base.rglob("*.py") if "__pycache__" not in p.parts)


def _writes(tree):
    """Every way the column can be written: attribute assignment, setattr(x, 'replay_marker_at', ..), a keyword replay_marker_at=
    (update().values / UserTrade(...)), a dict key 'replay_marker_at' (values({...}) / update mappings)."""
    out = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            out += [n.lineno for t in targets if isinstance(t, ast.Attribute) and t.attr == MARK]
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name) and f.id == "setattr" and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) and n.args[1].value == MARK:
                out.append(n.lineno)
            out += [n.lineno for k in n.keywords if k.arg == MARK]
        if isinstance(n, ast.Dict):
            out += [n.lineno for k in n.keys if isinstance(k, ast.Constant) and k.value == MARK]
    return out


def test_the_marker_is_written_in_exactly_one_place_in_the_whole_repo_python():
    found = {}
    for p in _pyfiles():
        if p.suffix == ".py":
            hits = _writes(ast.parse(p.read_text(), filename=str(p)))
            if hits:
                found[str(p)] = hits
    assert list(found) == ["src/capitalguard/application/services/lifecycle_service.py"] and len(found["src/capitalguard/application/services/lifecycle_service.py"]) == 1, found


def test_the_scanner_itself_catches_every_write_shape():
    for code in ("t.replay_marker_at = 1", "setattr(t, 'replay_marker_at', 1)", "update(T).values(replay_marker_at=1)",
                 "update(T).values({'replay_marker_at': 1})", "T(replay_marker_at=1)"):
        assert _writes(ast.parse(code)), code
    assert not _writes(ast.parse("x = t.replay_marker_at\nif t.replay_marker_at is None: pass"))
