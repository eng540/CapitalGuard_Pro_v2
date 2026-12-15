"""binance_client typed logging + typed provider error (historical OHLCV).

The two error log sites logged response.text[:1000] with exc_info=True (raw
response body + traceback), and the final HistoricalMarketProviderError
message embedded the raw body (persisted by historical_market_replay_service
into run.failure_reason in the DB). Now: logs carry status/symbol/interval/
bounds/err_type only; the provider error carries HTTP status + parsed integer
Binance code only.

Compatibility pinned: retry semantics unchanged (retry-then-success works),
HistoricalMarketProviderError stays a str message, failure_reason consumers
still get a string, the web_command_service path still maps to its static
WebCommandError.
"""
import logging
from datetime import datetime, timedelta, timezone

import pytest
import requests

from capitalguard.infrastructure.market import binance_client

SECRET = "s3cr3t-response-body-DO-NOT-LEAK-7a6b5c"


class FakeResponse:
    def __init__(self, status_code, body, headers=None):
        self.status_code = status_code
        self.text = body
        self.headers = headers or {}
        self._body = body

    def json(self):
        import json

        return json.loads(self._body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


def _client():
    return binance_client.BinanceClient()


def _window():
    end = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    return end - timedelta(hours=1), end


def _klines_body(start, end):
    import json

    row = [int(start.timestamp() * 1000) + 60000, "1", "2", "0.5", "1.5", "10",
           int(start.timestamp() * 1000) + 119999, "0", "0", "0", "0", "0"]
    return json.dumps([row])


def test_http_error_logs_and_raises_typed(monkeypatch, caplog):
    start, end = _window()
    monkeypatch.setattr(
        binance_client.requests, "get",
        lambda *a, **k: FakeResponse(400, '{"code":-1121,"msg":"' + SECRET + '"}'),
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(binance_client.HistoricalMarketProviderError) as ei:
            _client().get_historical_ohlcv(
                symbol="BTCUSDT", interval="1m", start=start, end=end, max_retries=0
            )
    msg = str(ei.value)
    assert SECRET not in msg
    assert "400" in msg and "-1121" in msg
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


def test_retryable_exhaustion_raises_typed(monkeypatch, caplog):
    start, end = _window()
    monkeypatch.setattr(
        binance_client.requests, "get",
        lambda *a, **k: FakeResponse(500, '{"code":-1003,"msg":"' + SECRET + '"}'),
    )
    monkeypatch.setattr(binance_client.time, "sleep", lambda s: None)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(binance_client.HistoricalMarketProviderError) as ei:
            _client().get_historical_ohlcv(
                symbol="BTCUSDT", interval="1m", start=start, end=end, max_retries=1
            )
    msg = str(ei.value)
    assert SECRET not in msg
    assert "500" in msg and "-1003" in msg
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None


def test_connection_error_raises_type_only(monkeypatch, caplog):
    start, end = _window()

    def boom(*a, **k):
        raise requests.ConnectionError(SECRET)

    monkeypatch.setattr(binance_client.requests, "get", boom)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(binance_client.HistoricalMarketProviderError) as ei:
            _client().get_historical_ohlcv(
                symbol="BTCUSDT", interval="1m", start=start, end=end, max_retries=0
            )
    assert SECRET not in str(ei.value)
    assert "ConnectionError" in str(ei.value)
    assert caplog.records, "the failure must be logged"
    assert any("ConnectionError" in rec.getMessage() for rec in caplog.records), (
        "log must carry the exception type name"
    )
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None


def test_retry_then_success_unchanged(monkeypatch):
    start, end = _window()
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(500, '{"code":-1000,"msg":"x"}')
        return FakeResponse(200, _klines_body(start, end))

    monkeypatch.setattr(binance_client.requests, "get", flaky)
    monkeypatch.setattr(binance_client.time, "sleep", lambda s: None)
    candles = _client().get_historical_ohlcv(
        symbol="BTCUSDT", interval="1m", start=start, end=end, max_retries=1
    )
    assert calls["n"] == 2, "exactly one retry before success"
    assert len(candles) == 1
    assert candles[0].symbol == "BTCUSDT"


def test_failure_reason_consumer_gets_clean_str(monkeypatch):
    """historical_market_replay_service persists str(exc)[:500]; that string
    must carry no response body."""
    start, end = _window()
    monkeypatch.setattr(
        binance_client.requests, "get",
        lambda *a, **k: FakeResponse(400, '{"code":-1121,"msg":"' + SECRET + '"}'),
    )
    with pytest.raises(binance_client.HistoricalMarketProviderError) as ei:
        _client().get_historical_ohlcv(
            symbol="BTCUSDT", interval="1m", start=start, end=end, max_retries=0
        )
    failure_reason = str(ei.value)[:500]
    assert isinstance(failure_reason, str)
    assert SECRET not in failure_reason


def test_ohlcv_transport_retry_hook_does_not_intercept_http_backoff(monkeypatch):
    start, end = _window()
    sleeps, hooks = [], []
    failed = FakeResponse(500, '{"code":-1000,"msg":"synthetic"}')
    failed.headers = {"Retry-After": "12"}
    responses = iter((failed, FakeResponse(200, _klines_body(start, end))))
    monkeypatch.setattr(binance_client.requests, 'get', lambda *a, **k: next(responses))
    monkeypatch.setattr(binance_client.time, 'sleep', sleeps.append)
    client = binance_client.BinanceClient(before_ohlcv_transport_retry=hooks.append)
    monkeypatch.setattr(client, '_gate_check', lambda *_: None)
    assert len(client.get_historical_ohlcv(symbol='BTCUSDT', interval='1m', start=start, end=end, max_retries=1)) == 1
    assert sleeps == [12.] and hooks == []
