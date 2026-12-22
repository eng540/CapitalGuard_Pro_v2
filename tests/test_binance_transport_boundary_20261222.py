"""CG-A07 regression: historical transport stays on the mockable boundary.

_get_with_deadline used a fresh requests.Session per call, bypassing the
requests.get boundary every offline test mocks, so CI made real Binance
calls and failed with HTTP 451. It must use module-level requests.get,
still follow redirects manually, and still check the audit deadline.
"""
import capitalguard.infrastructure.market.binance_client as client_module
from capitalguard.infrastructure.market.binance_client import BinanceClient


class _Response:
    def __init__(self, status_code=200, headers=None):
        self.status_code = status_code
        self.headers = headers or {}


def test_get_with_deadline_uses_module_requests_get(monkeypatch):
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(200)

    monkeypatch.setattr(client_module.requests, "get", fake_get)
    response = BinanceClient._get_with_deadline("https://example.invalid/klines", timeout=5)
    assert response.status_code == 200
    assert calls == [("https://example.invalid/klines", {"allow_redirects": False, "timeout": 5})]


def test_get_with_deadline_follows_redirect_manually(monkeypatch):
    seen = []

    def fake_get(url, **kwargs):
        seen.append((url, kwargs.get("params")))
        if len(seen) == 1:
            return _Response(302, {"Location": "/klines2"})
        return _Response(200)

    monkeypatch.setattr(client_module.requests, "get", fake_get)
    response = BinanceClient._get_with_deadline(
        "https://example.invalid/klines", params={"symbol": "BTCUSDT"}, timeout=5
    )
    assert response.status_code == 200
    # Redirect target resolved against the original URL; params dropped.
    assert seen == [
        ("https://example.invalid/klines", {"symbol": "BTCUSDT"}),
        ("https://example.invalid/klines2", None),
    ]
