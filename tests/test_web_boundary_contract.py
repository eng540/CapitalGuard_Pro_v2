"""Web consumer boundary contract: tradingview static 400, WebCommandError
safe-wrap, PerformanceRepository typed errors. SECRET negative controls."""
import logging
import types

import pytest
from fastapi import HTTPException

from capitalguard.application.services import web_command_service as wcs
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository

SECRET = "s3cr3t-web-boundary-DO-NOT-LEAK-4f5e6d"


def _assert_logs_clean(caplog):
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


class _BoomSession:
    def execute(self, *a, **k):
        raise RuntimeError(SECRET)


def test_repo_funnel_error_is_static_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_trader_funnel_metrics(1)
    assert res == {"error": "internal"}
    assert SECRET not in str(res)
    _assert_logs_clean(caplog)


def test_repo_summary_error_is_static_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_activated_portfolio_summary(1)
    assert res == {"error": "internal"}
    _assert_logs_clean(caplog)


def test_repo_closed_list_error_is_empty_and_logs_typed(caplog):
    repo = PerformanceRepository(_BoomSession())
    with caplog.at_level(logging.DEBUG):
        res = repo.get_closed_activated_trades_for_user(1)
    assert res == []
    _assert_logs_clean(caplog)


def test_wrap_command_error_plain_valueerror_static(caplog):
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(ValueError(SECRET))
    assert str(err) == "Command rejected: invalid command parameters"
    assert SECRET not in str(err)
    _assert_logs_clean(caplog)


def test_wrap_command_error_safe_class_passes_text(caplog):
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked,
    )
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"))
    assert isinstance(err, wcs.WebCommandError)
    assert str(err) == "MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"
    _assert_logs_clean(caplog)


def test_wrap_command_error_passthrough_same_class(caplog):
    original = wcs.WebCommandError("Owner authorization required")
    with caplog.at_level(logging.DEBUG):
        err = wcs._wrap_command_error(original)
    assert err is original
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_tradingview_valueerror_static_400_detail(monkeypatch, caplog):
    from capitalguard.interfaces.webhook import tradingview as tv

    monkeypatch.setattr(tv.settings, "TV_WEBHOOK_SECRET", "x-secret")

    class BoomTradeService:
        def __init__(self):
            pass

    def boom_scope():
        raise ValueError(SECRET)

    monkeypatch.setattr(tv, "session_scope", boom_scope)
    payload = types.SimpleNamespace(symbol="BTCUSDT", side="long", market="Futures",
                                    entry=1, stop_loss=1, targets=[])
    request = types.SimpleNamespace(headers={"X-TV-Secret": "x-secret"})
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(HTTPException) as ei:
            await tv.tradingview_webhook(payload, request, types.SimpleNamespace(add_task=lambda *a, **k: None),
                                         BoomTradeService())
    assert ei.value.status_code == 400
    assert ei.value.detail == "Invalid TradingView signal payload."
    assert SECRET not in str(ei.value.detail)
    _assert_logs_clean(caplog)


def _materialize_service(monkeypatch, raising):
    from capitalguard.application.services import historical_signal_materialization_service as hsms

    svc = wcs.WebCommandService()
    monkeypatch.setattr(svc, "_require_owner", lambda session, tid: types.SimpleNamespace(id=1))
    monkeypatch.setattr(svc, "_replay_or_reject", lambda session, **k: None)

    def boom(self, session, draft_id):
        raise raising

    monkeypatch.setattr(hsms.HistoricalSignalMaterializationService, "materialize", boom)
    return svc


def test_wrap_site_plain_valueerror_static_through_materialize(monkeypatch, caplog):
    svc = _materialize_service(monkeypatch, ValueError(SECRET))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.materialize_accepted_historical_draft(
                types.SimpleNamespace(), actor_telegram_id=1, draft_id=1,
                idempotency_key="abcdefgh-1")
    assert str(ei.value) == "Command rejected: invalid command parameters"
    assert SECRET not in str(ei.value)
    _assert_logs_clean(caplog)


def test_wrap_site_safe_class_text_preserved_through_materialize(monkeypatch, caplog):
    from capitalguard.application.services.historical_signal_materialization_service import (
        HistoricalSignalMaterializationBlocked,
    )
    svc = _materialize_service(monkeypatch, HistoricalSignalMaterializationBlocked("MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"))
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(wcs.WebCommandError) as ei:
            svc.materialize_accepted_historical_draft(
                types.SimpleNamespace(), actor_telegram_id=1, draft_id=1,
                idempotency_key="abcdefgh-1")
    assert str(ei.value) == "MATERIALIZATION_BLOCKED:DRAFT_NOT_FOUND"
    _assert_logs_clean(caplog)
