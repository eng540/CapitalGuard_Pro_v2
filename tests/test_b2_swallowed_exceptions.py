"""B2 (F-10/F-81) regression guards.

1. AST guard: no exception handler in src/ or ai_service/ may have a body
   that is only ``pass`` or ``continue`` (silent swallow).
2. AST name-resolution guard: every ``_log_swallowed(<name>, ...)`` call must
   pass a name that is bound at module scope in that file (catches the
   log-vs-logger NameError class that static tests missed).
3. Helper contract: never raises, logs at the requested level, increments the
   counter, sanitizes URLs/tokens, attaches no traceback.
4. Behavioral: the publication outbox worker survives its normal idle
   timeout cycle (the exact path the S1 blocker would have killed).
5. F-81: core_engine must not log the Redis URL (may embed credentials).
"""
import ast
import asyncio
import logging
import pathlib
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCAN_DIRS = [ROOT / "src", ROOT / "ai_service"]


def _silent_handlers(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            body = list(node.body)
            if len(body) == 1 and isinstance(body[0], (ast.Pass, ast.Continue)):
                yield node


HELPER_FILES = {
    # the helpers' own never-raise wrapper is intentional and documented:
    # observability must not alter caller control flow, so its internal
    # fallback except is the one permitted silent handler
    "src/capitalguard/infrastructure/observability/swallow.py",
    "ai_service/services/observability.py",
}


def test_no_silent_exception_handlers():
    offenders = []
    for d in SCAN_DIRS:
        for py in d.rglob("*.py"):
            if str(py.relative_to(ROOT)) in HELPER_FILES:
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for h in _silent_handlers(tree):
                offenders.append(f"{py.relative_to(ROOT)}:{h.lineno}")
    assert offenders == [], "silent except handlers reintroduced: " + ", ".join(offenders)


def _module_level_names(tree):
    names = set(dir(__builtins__)) | {"__name__", "__file__"}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for a in node.names:
                names.add((a.asname or a.name).split(".")[0])
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, (ast.If, ast.Try)):
            # conditional imports / logger assignments (e.g. TYPE_CHECKING blocks)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)
    return names


def test_log_swallowed_first_arg_is_module_defined():
    offenders = []
    for d in SCAN_DIRS:
        for py in d.rglob("*.py"):
            src = py.read_text(encoding="utf-8")
            if "_log_swallowed(" not in src:
                continue
            tree = ast.parse(src, filename=str(py))
            defined = _module_level_names(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "_log_swallowed"
                    and node.args
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id not in defined
                ):
                    offenders.append(
                        f"{py.relative_to(ROOT)}:{node.lineno} uses undefined '{node.args[0].id}'"
                    )
    assert offenders == [], "log_swallowed called with undefined logger: " + ", ".join(offenders)


def test_log_swallowed_contract(caplog):
    from capitalguard.infrastructure.observability.swallow import log_swallowed
    from capitalguard.infrastructure.observability.metrics import SWALLOWED_EXCEPTIONS_TOTAL

    logger = logging.getLogger("b2.test")
    site = "b2_test:helper"
    counter = SWALLOWED_EXCEPTIONS_TOTAL.labels(module="b2.test", site=site)
    before = counter._value.get()

    err = ValueError("boom")
    with caplog.at_level(logging.DEBUG, logger="b2.test"):
        log_swallowed(logger, site, err, level=logging.WARNING, note="ctx")
        log_swallowed(logger, site, err, level=logging.DEBUG)

    assert counter._value.get() == before + 2
    warning = [r for r in caplog.records if r.levelno == logging.WARNING]
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(warning) == 1 and len(debug) == 1
    assert "b2_test:helper" in warning[0].getMessage() and "ValueError" in warning[0].getMessage()
    # type-only metadata: the exception's message text is never emitted
    assert "boom" not in warning[0].getMessage() and "boom" not in debug[0].getMessage()
    # no traceback attached at any level: it would re-render the raw string
    assert warning[0].exc_info is None and debug[0].exc_info is None


def test_log_swallowed_never_emits_exception_text_and_never_raises(caplog):
    from capitalguard.infrastructure.observability.swallow import log_swallowed

    logger = logging.getLogger("b2.leak")
    probes = [
        "connect redis://u:pw@h:6379/0 refused",  # credential-bearing URL
        "pw=x9 short",                            # short credential regexes miss
        "token 123456789:" + "A" * 35,            # bot-token shape
        "user_id=5511223344 name=Abdulmajid",     # PII-shaped content
    ]
    with caplog.at_level(logging.DEBUG, logger="b2.leak"):
        for text in probes:
            log_swallowed(logger, "b2_test:leak", RuntimeError(text), level=logging.WARNING)
            log_swallowed(logger, "b2_test:leak", RuntimeError(text), level=logging.DEBUG)
        # exception whose str() itself raises: helper must not propagate
        class Evil(Exception):
            def __str__(self):
                raise RuntimeError("str boom")
        log_swallowed(logger, "b2_test:evil", Evil())
    msgs = [r.getMessage() for r in caplog.records]
    assert len(msgs) == 2 * len(probes) + 1
    for text in probes:
        assert not any(text in m for m in msgs), f"raw exception text leaked: {text!r}"
    # fragments too, not just whole strings
    for frag in ("pw=x9", "redis://", "123456789", "5511223344", "Abdulmajid"):
        assert not any(frag in m for m in msgs), f"raw fragment leaked: {frag!r}"
    assert all("RuntimeError" in m or "Evil" in m for m in msgs)


def test_outbox_worker_survives_idle_timeout_cycle(caplog):
    """Behavioral guard for the S1 blocker: run_worker must complete its
    normal wait-cycle TimeoutError path without dying."""
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService,
    )

    svc = PublicationOutboxService(repo=MagicMock(), notifier=MagicMock())
    svc.process_due_once = AsyncMock(return_value=0)

    async def drive():
        task = asyncio.create_task(svc.run_worker(interval_seconds=0.01))
        await asyncio.sleep(0.05)  # several timeout cycles
        assert not task.done(), "outbox worker died during idle timeout cycle"
        await svc.stop()
        await asyncio.wait_for(task, timeout=2)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(drive())
    assert svc.process_due_once.await_count >= 1


def test_f81_core_engine_does_not_log_redis_url():
    src = (ROOT / "src/capitalguard/infrastructure/core_engine.py").read_text(encoding="utf-8")
    assert "url[:" not in src, "Redis URL fragment back in log output (F-81 regression)"
    assert "url=%s" not in src


def test_ai_service_has_own_observability_counter():
    # ai_service is a standalone deployable: code inside it imports
    # "services.observability" with ai_service/ on sys.path (same convention
    # as the existing ai_service contract tests). Importing it as
    # "ai_service.services.observability" would load the module twice and
    # double-register the Prometheus counter.
    import sys
    ai_dir = str(ROOT / "ai_service")
    if ai_dir not in sys.path:
        sys.path.insert(0, ai_dir)
    obs = pytest.importorskip("services.observability", reason="ai_service deps")
    assert hasattr(obs, "log_swallowed")
    assert hasattr(obs, "SWALLOWED_EXCEPTIONS_TOTAL")
    assert obs.SWALLOWED_EXCEPTIONS_TOTAL._name == "ai_swallowed_exceptions"
