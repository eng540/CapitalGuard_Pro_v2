"""B2b-1: type-only exception logging in the lead-owned web layer.

Converts the inherited log.exception / f-string {e} / exc_info=True callsites
in alert_service.py, webapp.py, api/main.py and webhook/tradingview.py to
type-only metadata. Two guard styles:
1. Representative canary tests: an exception whose message carries a secret
   must not leak via log records, exc_info or captured output, while the
   exception class name is still logged.
2. A static AST guard asserting the three raw patterns are gone from the
   converted files. The whitelist for not-yet-converted modules lives in
   B2B1_CONVERTED below; later batches extend it.

Mechanical-only limits: no control-flow, severity-mapping or cancellation
behavior was changed; the TradingView 400 response still returns validation
detail to the caller by design (unchanged, API contract, not a log).
"""
import ast
import logging
import pathlib

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "capitalguard"

B2B1_CONVERTED = [
    "application/services/alert_service.py",
    "interfaces/api/routers/webapp.py",
    "interfaces/api/main.py",
    "interfaces/webhook/tradingview.py",
]

B2B3_CONVERTED = [
    "application/services/market_data_service.py",
    "application/services/parsing_service.py",
    "application/services/price_service.py",
    "application/strategy/engine.py",
    "infrastructure/core_engine.py",
    "infrastructure/execution/binance_exec.py",
    "infrastructure/market/ws_client.py",
    "infrastructure/monitoring/system_monitor.py",
    "infrastructure/notify/telegram.py",
    "infrastructure/pricing/binance.py",
    "infrastructure/pricing/coingecko_client.py",
    "infrastructure/sched/price_streamer.py",
    "infrastructure/sched/shared_queue.py",
    "application/services/autotrade_service.py",
    "interfaces/telegram/forward_parsing_handler.py",
    "interfaces/telegram/image_parsing_handler.py",
]

LOG_METHODS = {"exception", "error", "warning", "warn", "info", "debug", "critical"}


def _iter_log_calls(tree):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in LOG_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"log", "loge", "logger", "logging"}
        ):
            yield node


def _bound_exception_handlers(tree):
    """Every ExceptHandler with its bound exception name (None if unbound)."""
    return [h for h in ast.walk(tree) if isinstance(h, ast.ExceptHandler)]


def _is_type_name_only(node, bound):
    """True only for exactly type(<bound>).__name__ ."""
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "__name__"
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "type"
        and len(node.value.args) == 1
        and isinstance(node.value.args[0], ast.Name)
        and node.value.args[0].id in bound
    )


def _handler_aliases(handler, bound):
    """The bound exception name plus every simple local alias of it.

    `e = _e` (or a chain of such assignments) inside the handler makes `e`
    the same exception object; without this the guard would miss raw uses
    of the alias. Returns the empty set when the handler binds no name.
    """
    if not bound:
        return set()
    names = {bound}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(handler):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Name)
                and node.value.id in names
                and node.targets[0].id not in names
            ):
                names.add(node.targets[0].id)
                changed = True
    return names


def _walk_skipping_allowed(node, bound):
    """Depth-first walk that does not descend into type(<bound>).__name__."""
    if _is_type_name_only(node, bound):
        return
    yield node
    for child in ast.iter_child_nodes(node):
        yield from _walk_skipping_allowed(child, bound)


def _find_raw_exception_refs(call, bound):
    """Lines where the bound exception appears outside type(name).__name__."""
    return [
        sub.lineno
        for sub in _walk_skipping_allowed(call, bound)
        if isinstance(sub, ast.Name) and sub.id in bound
    ]


@pytest.mark.parametrize("rel", B2B1_CONVERTED + B2B3_CONVERTED)
def test_no_raw_exception_logging_patterns(rel):
    tree = ast.parse((SRC / rel).read_text())
    for handler in _bound_exception_handlers(tree):
        bound = handler.name  # None when the handler binds no name
        bound_set = _handler_aliases(handler, bound)
        for node in ast.walk(handler):
            if isinstance(node, ast.ExceptHandler) and node is not handler:
                continue  # nested handlers checked on their own
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in LOG_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"log", "loge", "logger", "logging"}
            ):
                assert node.func.attr != "exception", f"{rel}: log.exception remains"
                for kw in node.keywords:
                    assert not (
                        kw.arg == "exc_info"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ), f"{rel}: exc_info=True remains"
                if bound_set:
                    bad = _find_raw_exception_refs(node, bound_set)
                    assert not bad, f"{rel}: raw exception reference in log call (lines {bad})"
            # traceback module helpers must not appear in handlers at all
            if isinstance(node, ast.Name) and node.id == "traceback":
                pytest.fail(f"{rel}: traceback helper reference (line {node.lineno})")
        # nested handler rebinding the same name would NameError an outer use
        if bound:
            for nested in ast.walk(handler):
                if (
                    isinstance(nested, ast.ExceptHandler)
                    and nested is not handler
                    and nested.name == bound
                ):
                    pytest.fail(
                        f"{rel}: nested handler rebinds {bound!r} (line {nested.lineno})"
                    )


def test_guard_catches_raw_reference_mutation(tmp_path):
    """Self-test: the guard must fail on raw uses of the bound exception."""
    src = """
def f():
    try:
        g()
    except Exception as boom:
        log.error("failed %s", boom)
"""
    tree = ast.parse(src)
    handler = _bound_exception_handlers(tree)[0]
    calls = [
        n
        for n in ast.walk(handler)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    ]
    assert _find_raw_exception_refs(calls[0], {handler.name}), "guard missed a raw reference"


def test_guard_catches_alias_assignment_mutation():
    """Self-test: aliasing the bound exception must not bypass the guard."""
    src = """
def f():
    try:
        g()
    except Exception as _e:
        e = _e
        log.error("failed %s", e)
"""
    tree = ast.parse(src)
    handler = _bound_exception_handlers(tree)[0]
    bound_set = _handler_aliases(handler, handler.name)
    assert bound_set == {"_e", "e"}, f"alias not tracked: {bound_set}"
    calls = [
        n
        for n in ast.walk(handler)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    ]
    assert _find_raw_exception_refs(calls[0], bound_set), "guard missed an aliased raw reference"


def _canary_records(caplog):
    return [r for r in caplog.records if r.name.startswith("capitalguard")]


def test_webapp_auth_failure_never_logs_exception_text(capsys, caplog):
    """validate_telegram_data: a validly-signed payload whose user field is
    invalid JSON raises a JSONDecodeError embedding the raw payload. The
    canary must not appear anywhere; the type name must."""
    import hashlib
    import hmac
    from urllib.parse import urlencode

    from capitalguard.interfaces.api.routers.webapp import validate_telegram_data

    tok = "123:fake_test_token"
    canary = "CANARYSECRET-userpayload"
    fields = {"auth_date": str(int(__import__("time").time())), "query_id": "AA", "user": canary}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    sk = hmac.new(b"WebAppData", tok.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()

    from fastapi import HTTPException

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException):
            validate_telegram_data(urlencode(fields), tok)

    out, err = capsys.readouterr()
    recs = _canary_records(caplog)
    assert recs, "no service log records captured"
    for blob in ("\n".join(r.getMessage() for r in recs), out, err):
        assert "CANARYSECRET" not in blob
    assert all(r.exc_info is None for r in recs)
    assert any("JSONDecodeError" in r.getMessage() for r in recs)


def test_tradingview_validation_failure_never_logs_exception_text(capsys, caplog):
    """The TradingView webhook validation path must log the exception type
    only, even when the exception message embeds attacker-controlled text."""
    import asyncio
    import contextlib
    from unittest.mock import MagicMock, patch

    from capitalguard.interfaces.webhook import tradingview

    canary = "CANARYSECRET-tv"

    payload = MagicMock()
    payload.symbol = "BTCUSDT"
    payload.side = "LONG"
    payload.market = "Futures"
    payload.entry = 1.0
    payload.stop_loss = 0.5
    payload.targets = [2.0]
    payload.notes = None
    payload.order_type = "LIMIT"

    request = MagicMock()
    request.headers.get.return_value = "s3cret"

    tv_user = MagicMock()
    tv_user.id = 7
    tv_user.telegram_user_id = 42
    tv_user.user_type = tradingview.UserType.ANALYST

    trade_service = MagicMock()

    async def _raise(**kwargs):
        raise ValueError(canary)

    trade_service.create_and_publish_recommendation_async = _raise

    @contextlib.contextmanager
    def _dummy_session():
        yield MagicMock()

    with caplog.at_level(logging.DEBUG):
        with patch.object(tradingview.settings, "TV_WEBHOOK_SECRET", "s3cret"), patch.object(
            tradingview, "session_scope", _dummy_session
        ), patch.object(
            tradingview, "UserRepository",
            MagicMock(return_value=MagicMock(find_by_telegram_id=MagicMock(return_value=tv_user))),
        ):
            with pytest.raises(Exception):
                asyncio.run(
                    tradingview.tradingview_webhook(payload, request, MagicMock(), trade_service)
                )

    out, err = capsys.readouterr()
    recs = _canary_records(caplog)
    assert recs, "no service log records captured"
    for blob in ("\n".join(r.getMessage() for r in recs), out, err):
        assert "CANARYSECRET" not in blob
    assert all(r.exc_info is None for r in recs)
    assert any("ValueError" in r.getMessage() for r in recs)


def test_redis_client_creation_failure_logs_type_only_fallback_kept(caplog):
    """AdvancedCacheSystem._get_redis: when redis.from_url raises an error
    whose message carries a secret URL, the log must carry the exception
    type only, and the None fallback (memory-only cache) must be preserved."""
    import asyncio
    from unittest.mock import patch

    from capitalguard.infrastructure import core_engine

    if not core_engine.REDIS_AVAILABLE:
        pytest.skip("redis package not installed")

    canary = "CANARYSECRET-redis"
    cache = core_engine.AdvancedCacheSystem(redis_url="redis://localhost:6379/0")

    def _boom(*args, **kwargs):
        raise RuntimeError("connect failed: redis://:" + canary + "@internal-host:6379/0")

    async def _run():
        with patch.object(core_engine.redis, "from_url", side_effect=_boom):
            return cache._get_redis()

    with caplog.at_level(logging.WARNING, logger="capitalguard.infrastructure.core_engine"):
        result = asyncio.run(_run())

    assert result is None, "fallback behavior changed"
    logged = "\n".join(r.getMessage() for r in _canary_records(caplog))
    assert "RuntimeError" in logged, "exception type missing from log"
    assert canary not in caplog.text, "exception message (secret) leaked to logs"
    assert "Traceback" not in caplog.text
