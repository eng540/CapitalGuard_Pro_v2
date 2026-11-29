"""Creation service error contract: logs type-only, user-facing error text
only from the by-design validation (ValueError) path.

The ValueError return of str(e) is a documented user-facing validation
contract: create_trade_from_forwarding_async's validation messages are
static domain text intended for the user (rendered escaped by the telegram
handlers). Generic exceptions must never leak: static return, typed log,
session rollback preserved.
"""
import logging
import types

import pytest

from capitalguard.application.services import creation_service
from capitalguard.application.services.creation_service import CreationService

SECRET = "s3cr3t-create-detail-DO-NOT-LEAK-8b7a6c"


def _svc():
    return CreationService(repo=types.SimpleNamespace(), notifier=types.SimpleNamespace(),
                           market_data_service=types.SimpleNamespace(),
                           price_service=types.SimpleNamespace(),
                           dedup_service=types.SimpleNamespace())


def _session():
    calls = {"rollback": 0}

    def rollback():
        calls["rollback"] += 1

    return types.SimpleNamespace(rollback=rollback), calls


def _patch_user(monkeypatch):
    monkeypatch.setattr(
        creation_service.UserRepository, "find_by_telegram_id",
        lambda self, tid: types.SimpleNamespace(id=1),
    )


def _trade_data():
    return {"asset": "BTCUSDT", "side": "LONG", "entry": 50000.0,
            "stop_loss": 49000.0, "targets": [{"price": 52000.0, "close_percent": 100.0}]}


def _assert_logs_clean(caplog):
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


@pytest.mark.asyncio
async def test_generic_error_returns_static_and_logs_typed(monkeypatch, caplog):
    _patch_user(monkeypatch)
    svc = _svc()

    def boom(*a, **k):
        raise RuntimeError(SECRET)

    svc._validate_recommendation_data = boom
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info=None)
    assert res == {"success": False, "error": "Internal error saving trade."}
    assert calls["rollback"] == 1, "rollback semantics preserved"
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_validation_error_text_is_user_facing_by_design(monkeypatch, caplog):
    """The ValueError path passes its message to the user (static domain
    text); the log must still be type-only."""
    _patch_user(monkeypatch)
    svc = _svc()

    def invalid(*a, **k):
        raise ValueError("Stop loss must be below entry for LONG.")

    svc._validate_recommendation_data = invalid
    session, calls = _session()
    with caplog.at_level(logging.DEBUG):
        res = await svc.create_trade_from_forwarding_async(
            user_id="1", trade_data=_trade_data(), original_text=None,
            db_session=session, status_to_set="ACTIVE", original_published_at=None,
            channel_info=None)
    assert res == {"success": False, "error": "Stop loss must be below entry for LONG."}
    assert calls["rollback"] == 1
    warn = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warn, "validation failure must be logged"
    assert all("ValueError" in r.getMessage() for r in warn)
    assert "Stop loss must be below entry" not in " ".join(r.getMessage() for r in warn)
    _assert_logs_clean(caplog)
