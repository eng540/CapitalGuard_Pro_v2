"""Shared durable provider-throttle gate: disposable PG, real commits.

Proves: a recorded wait survives into a NEW store instance and a new session (restart /
other worker); the gate moves only forward; an expired gate reopens traffic; the sweep
defers a throttled group with ZERO outbound requests and no attempt ledgered.
"""
from datetime import datetime, timedelta, timezone

from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleStore
from capitalguard.infrastructure.db.models import ProviderThrottle
from tests.test_pg_q9_simulation_completion_20261215 import (  # noqa: F401
    M, PUB, _c, _events, _Provider, _signal, engine, factory, pytestmark, s,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _clear_gate(s):
    s.query(ProviderThrottle).delete()   # the gate commits independently of test rollback
    s.commit()


def test_recorded_wait_survives_into_a_fresh_store_and_session(s, factory):
    _clear_gate(s)
    first = ProviderThrottleStore(clock=lambda: NOW, session_factory=factory)
    first.record_wait(120, "HTTP 429")
    # A new instance with its own sessions: the restart / other-worker case.
    second = ProviderThrottleStore(clock=lambda: NOW + timedelta(seconds=30), session_factory=factory)
    assert second.throttled_until() == NOW + timedelta(seconds=120)
    after = ProviderThrottleStore(clock=lambda: NOW + timedelta(seconds=121), session_factory=factory)
    assert after.throttled_until() is None            # expired wait reopens traffic


def test_gate_only_moves_forward(s, factory):
    _clear_gate(s)
    store = ProviderThrottleStore(clock=lambda: NOW, session_factory=factory)
    store.record_wait(300, "HTTP 418")
    store.record_wait(60, "HTTP 429")               # shorter later wait must not shorten the gate
    assert store.throttled_until() == NOW + timedelta(seconds=300)
    rows = s.query(ProviderThrottle).all()
    assert len(rows) == 1 and rows[0].reason == "HTTP 429"


def test_sweep_defers_a_gated_group_with_zero_requests_and_no_attempt(s, factory, monkeypatch):
    _clear_gate(s)
    import capitalguard.infrastructure.market.binance_client as client_module
    from capitalguard.infrastructure.market.binance_client import BinanceClient, HistoricalProviderThrottled
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

    sig = _signal(s, 90)
    s.commit()
    ProviderThrottleStore(clock=lambda: NOW, session_factory=factory).record_wait(600, "HTTP 429")
    outbound = []
    monkeypatch.setattr(client_module.requests, "get", lambda *a, **k: outbound.append(k) or None)
    monkeypatch.setattr(client_module, "_THROTTLE_STORE", ProviderThrottleStore(clock=lambda: NOW + M, session_factory=factory))
    provider = BinanceHistoricalOhlcvProvider(client=BinanceClient())
    out = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert out == [{"signal_id": sig.id, "status": "PROVIDER_FAILED", "new_events": 0}]
    assert outbound == []                             # the gate refused before any outbound request
    assert _events(s, sig.id) == []
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=sig.id).count() == 0


def test_throttled_fetch_raises_typed_error_with_remaining_wait(s, factory, monkeypatch):
    _clear_gate(s)
    import capitalguard.infrastructure.market.binance_client as client_module
    from capitalguard.infrastructure.market.binance_client import BinanceClient, HistoricalProviderThrottled
    from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

    ProviderThrottleStore(clock=lambda: NOW, session_factory=factory).record_wait(120, "HTTP 429")
    monkeypatch.setattr(client_module, "_THROTTLE_STORE", ProviderThrottleStore(clock=lambda: NOW, session_factory=factory))
    provider = BinanceHistoricalOhlcvProvider(client=BinanceClient())
    try:
        provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=PUB, end=PUB + M)
        raise AssertionError("expected HistoricalProviderThrottled")
    except HistoricalProviderThrottled as exc:
        assert exc.from_shared_gate and 0 < exc.retry_after <= 120
