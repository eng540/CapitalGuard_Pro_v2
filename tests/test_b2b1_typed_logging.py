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

LOG_METHODS = {"exception", "error", "warning", "warn", "info", "debug", "critical"}


def _iter_log_calls(tree):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in LOG_METHODS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"log", "logger", "logging"}
        ):
            yield node


@pytest.mark.parametrize("rel", B2B1_CONVERTED)
def test_no_raw_exception_logging_patterns(rel):
    tree = ast.parse((SRC / rel).read_text())
    for call in _iter_log_calls(tree):
        assert call.func.attr != "exception", f"{rel}: log.exception remains"
        for kw in call.keywords:
            assert not (
                kw.arg == "exc_info"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
            ), f"{rel}: exc_info=True remains"
        for arg in call.args:
            if isinstance(arg, ast.JoinedStr):
                names = {
                    v.value.id
                    for v in ast.walk(arg)
                    if isinstance(v, ast.FormattedValue)
                    and isinstance(v.value, ast.Name)
                }
                assert not names & {"e", "ex", "exc", "err"}, (
                    f"{rel}: f-string exception interpolation remains: {names}"
                )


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
    fields = {"auth_date": "1", "query_id": "AA", "user": canary}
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
