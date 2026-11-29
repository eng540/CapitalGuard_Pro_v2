"""Fence for the bounded log-leak sweep (Telegram input, DB, startup error paths).

This is an AST fence, not a behavior proof: exception text, tracebacks and exc_info can carry the bot token, a DB
URL or a provider response, so the files on the reachable error paths must log the exception CLASS only.
The behavior of the update-error route is proven by test_forward_group_isolation.py. This does NOT claim that every
module in the repository is clean; it pins only the files listed here.
"""
import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "capitalguard"
FILES = [
    "infrastructure/db/uow.py",
    "infrastructure/db/repository.py",
    "interfaces/telegram/channel_linking_handler.py",
    "interfaces/telegram/historical_forwarding_handler.py",
    "interfaces/telegram/keyboards.py",
    "interfaces/telegram/commands.py",
    "interfaces/telegram/ui_texts.py",
    "interfaces/telegram/handler_flow.py",
    "boot.py",
    "interfaces/telegram/bot_polling_runner.py",
    "application/services/publication_outbox_service.py",
]
LOG_NAMES = {"log", "logger", "logging"}
LEVELS = {"error", "warning", "critical", "exception", "info", "debug"}
SAFE_CALLS = {"type", "_safe_error_code"}  # class name / secret-free code helper
EXC_VARS = {"e", "exc", "err", "error", "notify_e", "notify_error", "attr_error"}


def _offenders(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        f = node.func
        if f.attr not in LEVELS or not (isinstance(f.value, ast.Name) and f.value.id in LOG_NAMES):
            continue
        if f.attr == "exception" or any(k.arg == "exc_info" for k in node.keywords):
            yield node.lineno, "exc_info/traceback"
            continue
        for arg in node.args:
            names = {n.id for n in ast.walk(arg) if isinstance(n, ast.Name)}
            # allowed: type(e).__name__ ; forbidden: the exception object itself or an f-string over it
            bare = {n.id for n in ast.walk(arg) if isinstance(n, ast.Name)} & EXC_VARS
            if bare:
                allowed = all(
                    isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id in SAFE_CALLS
                    for p in ast.walk(arg) if isinstance(p, ast.Call) and any(isinstance(a, ast.Name) and a.id in EXC_VARS for a in p.args)
                )
                if isinstance(arg, ast.JoinedStr) or not allowed or isinstance(arg, ast.Name):
                    yield node.lineno, "exception object in log args"


def test_reachable_error_paths_log_the_exception_type_only():
    bad = [f"{p}:{ln} {why}" for p in FILES for ln, why in _offenders(p)]
    assert bad == [], bad
