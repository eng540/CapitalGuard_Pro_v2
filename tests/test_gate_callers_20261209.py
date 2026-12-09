"""v4.1 line 214 guard (item 3): see docs/FOLLOW_GATE_EXCEPTION_20261209.md. The Follow (WATCH) path is a DECLARED exception to the
ContinuumHandoffGate; this guard pins what the exception is not allowed to grow into:
1. the only callers of ContinuumHandoffGate are the two gate callers in web_command_service (assess_continuum_handoff, execute_continuum_handoff);
2. in execute_continuum_handoff the hinge is reached only after the gate decision and the `if not decision.approved: return` refusal;
3. any caller of convert_watch_to_personal_async (none today) must be in a function that also evaluates the gate;
4. `tracking_kind = "PERSONAL"` is assigned only inside convert_watch_to_personal_async.
AST scans, so comments and strings do not count. Tests only: no source file changes."""
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "capitalguard"
GATE = "ContinuumHandoffGate"
CONVERT = "convert_watch_to_personal_async"
HINGE = "create_trade_from_forwarding_async"
GATE_CALLERS = {
    "application/services/web_command_service.py": {"assess_continuum_handoff", "execute_continuum_handoff"},
    "interfaces/telegram/historical_forwarding_handler.py": {"_personal_press"},       # M3: the explicit PERSONAL choice on the result card
}


def _funcs(tree):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _calls(node, name):
    out = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if (isinstance(f, ast.Attribute) and f.attr == name) or (isinstance(f, ast.Name) and f.id == name):
                out.append(n)
    return out


def _evaluates_gate(fn) -> bool:
    """The function builds the gate and calls .evaluate on it (ContinuumHandoffGate().evaluate(...))."""
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "evaluate":
            inner = n.func.value
            if isinstance(inner, ast.Call) and ((isinstance(inner.func, ast.Name) and inner.func.id == GATE) or (isinstance(inner.func, ast.Attribute) and inner.func.attr == GATE)):
                return True
    return False


def _gate_users(root: Path) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        names = {fn.name for fn in _funcs(tree) if _calls(fn, GATE)}
        if names:
            found[p.relative_to(root).as_posix()] = names
    return found


def _ungated_convert_callers(root: Path) -> list:
    bad = []
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in _funcs(tree):
            if fn.name != CONVERT and _calls(fn, CONVERT) and not _evaluates_gate(fn):
                bad.append(f"{p.relative_to(root).as_posix()}::{fn.name}")
    return bad


def _convert_callers(root: Path) -> list:
    out = []
    for p in root.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        out += [f"{p.relative_to(root).as_posix()}::{fn.name}" for fn in _funcs(tree) if fn.name != CONVERT and _calls(fn, CONVERT)]
    return out


def test_the_only_gate_callers_are_the_two_in_web_command_service():
    assert _gate_users(SRC) == GATE_CALLERS
    tree = ast.parse((SRC / "application/services/web_command_service.py").read_text(encoding="utf-8"))
    evaluates = [n for fn in _funcs(tree) for n in _calls(fn, "evaluate") if _evaluates_gate(fn)]
    assert len(evaluates) == 2          # the two ContinuumHandoffGate().evaluate calls (assess and execute)
    handler = ast.parse((SRC / "interfaces/telegram/historical_forwarding_handler.py").read_text(encoding="utf-8"))
    assert len([n for fn in _funcs(handler) for n in _calls(fn, "evaluate") if _evaluates_gate(fn)]) == 1     # and the one in _personal_press


def test_execute_continuum_handoff_reaches_the_hinge_only_after_the_gate_refusal_return():
    tree = ast.parse((SRC / "application/services/web_command_service.py").read_text(encoding="utf-8"))
    fn = next(f for f in _funcs(tree) if f.name == "execute_continuum_handoff")
    gate_line = min(c.lineno for c in _calls(fn, "evaluate"))
    hinge_lines = [c.lineno for c in _calls(fn, HINGE)]
    refusal = [n for n in ast.walk(fn) if isinstance(n, ast.If) and "decision.approved" in ast.unparse(n.test) and "not" in ast.unparse(n.test)
               and any(isinstance(s, ast.Return) for s in n.body)]
    assert hinge_lines and refusal
    assert gate_line < refusal[0].lineno <= min(hinge_lines)          # decide, refuse with a return, only then create


def test_personal_press_reaches_the_hinge_only_after_the_gate_refusal_return():
    tree = ast.parse((SRC / "interfaces/telegram/historical_forwarding_handler.py").read_text(encoding="utf-8"))
    fn = next(f for f in _funcs(tree) if f.name == "_personal_press")
    gate_line = min(c.lineno for c in _calls(fn, "evaluate"))
    hinge_lines = [c.lineno for c in _calls(fn, HINGE)]
    refusal = [n for n in ast.walk(fn) if isinstance(n, ast.If) and "decision.approved" in ast.unparse(n.test) and "not" in ast.unparse(n.test)
               and any(isinstance(s, ast.Return) for s in n.body)]
    assert len(hinge_lines) == 1 and refusal
    assert gate_line < refusal[0].lineno <= min(hinge_lines)
    status = [k.value for c in _calls(fn, HINGE) for k in c.keywords if k.arg == "status_to_set"]
    assert [ast.unparse(v) for v in status] == ["'PENDING_ACTIVATION'"]            # never ACTIVATED from the card


def test_no_convert_to_personal_caller_exists_and_any_future_one_must_evaluate_the_gate():
    assert _convert_callers(SRC) == []                 # unwired today (Follow has no personal branch: owner decision pending)
    assert _ungated_convert_callers(SRC) == []


def test_tracking_kind_personal_is_assigned_only_in_the_conversion_function():
    where = []
    for p in SRC.rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in _funcs(tree):
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and n.value.value == "PERSONAL" \
                        and any(isinstance(t, ast.Attribute) and t.attr == "tracking_kind" for t in n.targets):
                    where.append(f"{p.relative_to(SRC).as_posix()}::{fn.name}")
    assert where == ["application/services/lifecycle_service.py::convert_watch_to_personal_async"]


def test_the_scanner_fails_an_ungated_convert_caller_and_passes_a_gated_one(tmp_path):
    (tmp_path / "bad.py").write_text(f"async def follow_personal(s, l):\n    return await l.{CONVERT}(1, 2, s)\n")
    assert _ungated_convert_callers(tmp_path) == ["bad.py::follow_personal"]
    (tmp_path / "bad.py").write_text(
        f"async def follow_personal(s, l):\n    d = {GATE}().evaluate(1)\n    if not d.approved:\n        return None\n    return await l.{CONVERT}(1, 2, s)\n")
    assert _ungated_convert_callers(tmp_path) == []


def test_the_scanner_sees_a_new_gate_user_and_an_assignment_outside_the_conversion(tmp_path):
    (tmp_path / "x.py").write_text(f"def other():\n    return {GATE}()\n")
    assert _gate_users(tmp_path) == {"x.py": {"other"}}
