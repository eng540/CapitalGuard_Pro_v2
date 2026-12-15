"""M3 guard: every caller of the single creation hinge `create_trade_from_forwarding_async` is on an approved list.
A new caller outside the list fails this test. Approved callers (V4.1, M3): the legacy forward review (forward_parsing_handler),
`/log` (log_handler, WATCHLIST), the Continuum bridge (web_command_service, PENDING_ACTIVATION), the trade_service
delegate, and (M3) the WATCH writer inside creation_service itself. Scans the source with the AST, so comments and strings do not count."""
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "capitalguard"
NAME = "create_trade_from_forwarding_async"
APPROVED = {
    "interfaces/telegram/forward_parsing_handler.py": 1,
    "interfaces/telegram/log_handler.py": 1,
    "application/services/web_command_service.py": 1,
    "interfaces/telegram/historical_forwarding_handler.py": 1,   # M3: _personal_press, behind the gate (tests/test_gate_callers_20261209.py)
    "application/services/trade_service.py": 1,   # delegate to creation_service
    "application/services/creation_service.py": 1,  # M3: create_watch_from_candidate, the first WATCH writer (status/kind are constants)
}


def _callers(tree_source: str, name: str = NAME) -> int:
    n = 0
    for node in ast.walk(ast.parse(tree_source)):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Attribute) and f.attr == name) or (isinstance(f, ast.Name) and f.id == name):
                n += 1
    return n


def _scan(root: Path, name: str = NAME) -> dict:
    found = {}
    for p in root.rglob("*.py"):
        n = _callers(p.read_text(encoding="utf-8"), name)
        if n:
            found[p.relative_to(root).as_posix()] = n
    return found


def test_callers_are_exactly_the_approved_list():
    assert _scan(SRC) == APPROVED


def test_scanner_sees_a_new_caller(tmp_path):
    (tmp_path / "a.py").write_text(f"async def f(s):\n    return await s.{NAME}(1)\n")
    (tmp_path / "b.py").write_text(f"# {NAME}(1)\nx = '{NAME}(1)'\n")
    assert _scan(tmp_path) == {"a.py": 1}


def test_scanner_counts_bare_name_calls(tmp_path):
    (tmp_path / "c.py").write_text(f"async def f():\n    return await {NAME}(1)\n")
    assert _scan(tmp_path) == {"c.py": 1}


# M3 PR6: the WATCH writer and its adapter have their own approved-caller lists.
WRITER = "create_watch_from_candidate"
WRITER_APPROVED = {"application/services/creation_service.py": 1}   # only the adapter create_watch_from_review_async
ADAPTER = "create_watch_from_review_async"
ADAPTER_APPROVED = {
    "interfaces/telegram/forward_parsing_handler.py": 1,   # the review card's WATCH action
    "interfaces/telegram/historical_forwarding_handler.py": 1,   # the historical result card's WATCH button
    "interfaces/telegram/text_signal_handler.py": 1,       # the forwarded-text draft card «متابعة»
    "application/services/trade_service.py": 1,            # delegate to creation_service
    "interfaces/telegram/portfolio_builder.py": 1,            # بنّاء المحفظة: the add press, the same hinge
}


def test_the_watch_writer_has_exactly_one_caller_the_adapter():
    assert _scan(SRC, WRITER) == WRITER_APPROVED


def test_the_watch_adapter_callers_are_exactly_the_approved_list():
    assert _scan(SRC, ADAPTER) == ADAPTER_APPROVED


def test_the_scanner_sees_a_new_watch_writer_caller(tmp_path):
    (tmp_path / "a.py").write_text(f"async def f(s):\n    return await s.{WRITER}(1)\n")
    assert _scan(tmp_path, WRITER) == {"a.py": 1}
