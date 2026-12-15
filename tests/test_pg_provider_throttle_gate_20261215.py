"""Shared durable provider-throttle gate: disposable PG, real commits.

Proves: a recorded wait survives into a NEW store instance and a new session (restart /
other worker); the gate moves only forward; an expired gate reopens traffic; the sweep
defers a throttled group with ZERO outbound requests and no attempt ledgered.
"""
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import requests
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


def test_concurrent_throttle_writes_never_error_and_stay_forward_only(s, factory):
    _clear_gate(s)
    results, errors = [], []

    def write(seconds, reason):
        try:
            store = ProviderThrottleStore(clock=lambda: NOW, session_factory=factory)
            results.append(store.record_wait(seconds, reason))
        except Exception as exc:   # pragma: no cover - assertion path
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(300, "HTTP 418")),
               threading.Thread(target=write, args=(60, "HTTP 429"))]
    for t in threads: t.start()
    for t in threads: t.join()
    assert errors == [] and len(results) == 2
    # Each writer returns its own commit-time view; the durable invariant is the final gate:
    gate = s.query(ProviderThrottle).one()
    assert gate.not_before.astimezone(timezone.utc) == NOW + timedelta(seconds=300)   # max wins


def test_wait_is_observed_by_an_actual_separate_process(s, factory):
    _clear_gate(s)
    # Real wall-clock wait so a genuinely separate python process (default store, own engine
    # from DATABASE_URL) observes it: the restart case with no shared memory at all.
    ProviderThrottleStore(session_factory=factory).record_wait(600, "HTTP 429")
    env = dict(os.environ)
    env["DATABASE_URL"] = os.environ["CG_TEST_PG_URL"]   # default store: fail-closed, real table
    env["PYTHONPATH"] = "src"
    code = (
        "import capitalguard.application.services.trade_service; "   # app import order avoids a package cycle
        "from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleStore; "
        "u = ProviderThrottleStore().throttled_until(); "
        "print(u.isoformat() if u else 'NONE')"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=os.getcwd(), env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-500:]
    observed = out.stdout.strip()
    assert observed != "NONE"
    remaining = (datetime.fromisoformat(observed) - datetime.now(timezone.utc)).total_seconds()
    assert 550 < remaining <= 600


@pytest.mark.parametrize("market,method,endpoint,weight", [
    ("FUTURES", "get_historical_ohlcv", "https://fapi.binance.com/fapi/v1/klines", 5),
    ("SPOT", "get_historical_ohlcv", "https://api.binance.com/api/v3/klines", 2),
    ("FUTURES", "fetch_agg_trades", "https://fapi.binance.com/fapi/v1/aggTrades", 20),
    ("SPOT", "fetch_agg_trades", "https://api.binance.com/api/v3/aggTrades", 4),
])
def test_shared_wait_committed_during_backoff_blocks_next_http_send(
    s, factory, monkeypatch, market, method, endpoint, weight,
):
    """Each scheduled API retry rechecks PostgreSQL after backoff, before outbound I/O."""
    from capitalguard.infrastructure.market import binance_client as module

    _clear_gate(s)
    reader = ProviderThrottleStore(clock=lambda: NOW, session_factory=factory)
    writer = ProviderThrottleStore(clock=lambda: NOW, session_factory=factory)
    observed = []
    # Limits and weights come from the current Binance market-data docs. Applied to each actual
    # scripted attempt, not inferred from rows returned, and not a production capacity limit.
    weights = {
        ("https://fapi.binance.com/fapi/v1/klines", 1000): 5,
        ("https://api.binance.com/api/v3/klines", 1000): 2,
        ("https://fapi.binance.com/fapi/v1/aggTrades", 1000): 20,
        ("https://api.binance.com/api/v3/aggTrades", 1000): 4,
    }

    def send(url, *, params, timeout):
        observed.append((url, weights[(url, params["limit"])]))
        if len(observed) == 1:
            raise requests.Timeout("scripted first attempt")
        pytest.fail("next request crossed the HTTP boundary during cooldown")

    def backoff(_delay):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(writer.record_wait, 300, "HTTP 429").result(timeout=5)

    monkeypatch.setattr(module, "_THROTTLE_STORE", reader)
    monkeypatch.setattr(module.requests, "get", send)
    monkeypatch.setattr(module, "time", type("FrozenBackoff", (), {"sleep": staticmethod(backoff)}))
    kwargs = {"interval": "1m"} if method == "get_historical_ohlcv" else {}
    with pytest.raises(module.HistoricalProviderThrottled) as result:
        getattr(module.BinanceClient(), method)(
            symbol="BTCUSDT", market=market, start=PUB, end=PUB + M, limit=1000, **kwargs,
        )
    assert result.value.from_shared_gate and result.value.retry_after == 300
    assert observed == [(endpoint, weight)]
    assert reader.throttled_until() == NOW + timedelta(seconds=300)
