"""Q9/V5-03 request-weight evidence, part 2: the aggregate-trades and archive paths.

Pins the actual outbound request counts of fetch_agg_trades and its data.binance.vision archive
fallback, all offline against a scripted HTTP boundary. Evidence only; no policy change.
Known residual it documents: the archive fallback issues its own GET outside the #746
throttle gate's preflight (the gate governs the API calls; the archive stream is separate).
"""
import io
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

import capitalguard.infrastructure.market.binance_client as client_module
from capitalguard.infrastructure.market.binance_client import (
    BinanceClient,
    HistoricalProviderThrottled,
)
from tests.test_q9_provider_request_budget_20261215 import _FakeStore, _Harness, _Response

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)


def _archive_zip(rows):
    """One zipped CSV day archive with the given aggTrade rows (id, price, qty, first, last, ts)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        csv = "".join(f'{r[0]},{r[1]},1,{r[0]},{r[0]},{int(r[2].timestamp() * 1000)},False\n' for r in rows)
        z.writestr("BTCUSDT-aggTrades-2026-12-01.csv", csv)
    return buf.getvalue()


class _ArchiveResponse:
    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content


def _client(monkeypatch, script, store=None):
    harness = _Harness(monkeypatch, script)
    gate = store if store is not None else _FakeStore()
    monkeypatch.setattr(client_module, "_throttle_store", lambda: gate)
    return BinanceClient(), harness, gate


def test_aggtrades_direct_success_is_one_request(monkeypatch):
    client, h, _g = _client(monkeypatch, [_Response(200, [{"a": 7, "p": "100.5", "q": "1", "f": 7, "l": 7, "T": int(T0.timestamp() * 1000), "m": False}])])
    trades = client.fetch_agg_trades(symbol="BTCUSDT", start=T0, end=T0 + M, market="FUTURES")
    assert len(trades) == 1 and trades[0]["trade_id"] == 7 and len(h.calls) == 1 and h.sleeps == []


def test_aggtrades_404_falls_back_to_one_archive_request(monkeypatch):
    archive = _archive_zip([(42, "100.5", T0)])
    client, h, _g = _client(monkeypatch, [_Response(404), _ArchiveResponse(200, archive)])
    trades = client.fetch_agg_trades(symbol="BTCUSDT", start=T0, end=T0 + M, market="FUTURES")
    assert [t["trade_id"] for t in trades] == [42]
    assert len(h.calls) == 2                      # 1 API request + 1 separate archive request
    assert "data.binance.vision" in h.calls[1]["url"]


def test_aggtrades_404_and_archive_404_cost_two_requests_and_return_empty(monkeypatch):
    client, h, _g = _client(monkeypatch, [_Response(404), _ArchiveResponse(404)])
    trades = client.fetch_agg_trades(symbol="BTCUSDT", start=T0, end=T0 + M, market="FUTURES")
    assert trades == [] and len(h.calls) == 2 and h.sleeps == []   # archive failures never retry


def test_aggtrades_throttled_defers_immediately_with_gate_record(monkeypatch):
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after=45)])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.fetch_agg_trades(symbol="BTCUSDT", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.retry_after == 45.0
    assert len(h.calls) == 1 and gate.records == [(45.0, "HTTP 429")]


def test_archive_fallback_does_not_run_when_throttled(monkeypatch):
    # The API 429 defers before the archive is ever contacted: no archive request crosses.
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after=45), _ArchiveResponse(200, _archive_zip([(42, "100.5", T0)]))])
    with pytest.raises(HistoricalProviderThrottled):
        client.fetch_agg_trades(symbol="BTCUSDT", start=T0, end=T0 + M, market="FUTURES")
    assert len(h.calls) == 1
