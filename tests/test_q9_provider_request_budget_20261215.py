"""Q9/V5-03 evidence harness: measure the ACTUAL outbound request weight of the historical
candle path with a scripted HTTP boundary and frozen sleeps. No live provider, no policy change.

This pins current behavior as evidence, including two known plan gaps it does NOT fix:
- a Retry-After longer than 30s is slept only as 30s (cap), and the wait dies with the process;
- HTTP 418 is not in the retryable set and escapes as a raw HTTPError, not a typed provider error.
"""
from datetime import datetime, timedelta, timezone

import pytest
import requests

import capitalguard.infrastructure.market.binance_client as client_module
from capitalguard.infrastructure.market.binance_client import (
    BinanceClient,
    HistoricalMarketProviderError,
    HistoricalProviderThrottled,
)
from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)


class _FakeStore:
    """In-memory shared gate stand-in: every client in a test shares one instance."""

    def __init__(self):
        self.until = None
        self.records = []

    def throttled_until(self):
        return self.until

    def record_wait(self, seconds, reason):
        self.records.append((seconds, reason))
        return self.until

    def remaining_seconds(self):
        if self.until is None:
            return None
        return max(0.0, (self.until - T0).total_seconds())


class _Response:
    def __init__(self, status_code=200, rows=(), retry_after=None):
        self.status_code = status_code
        self._rows = rows
        self.headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}

    def json(self):
        return list(self._rows)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class _Harness:
    """Scripted requests.get + frozen time.sleep; records outbound calls and slept seconds."""

    def __init__(self, monkeypatch, script):
        self.script = list(script)
        self.calls = []
        self.sleeps = []

        def fake_get(url, **kwargs):
            self.calls.append({"url": url, "params": kwargs.get("params")})
            item = self.script.pop(0) if self.script else _Response(200, [])
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(client_module.requests, "get", fake_get)
        monkeypatch.setattr(client_module.time, "sleep", self.sleeps.append)


def _page(start, count):
    def row(i):
        t = start + i * M
        return [int(t.timestamp() * 1000), "100", "101", "99", "100.5", "1", 0, "1", 0, "0", "0"]
    return [row(i) for i in range(count)]


def _client(monkeypatch, script, store=None):
    harness = _Harness(monkeypatch, script)
    gate = store if store is not None else _FakeStore()
    monkeypatch.setattr(client_module, "_throttle_store", lambda: gate)
    return BinanceClient(), harness, gate


def test_single_complete_page_makes_exactly_one_request(monkeypatch):
    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 3))])
    candles = client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + 3 * M, market="FUTURES")
    assert len(candles) == 3 and len(h.calls) == 1 and h.sleeps == []


def test_empty_page_stops_pagination_after_one_request(monkeypatch):
    client, h, _gate = _client(monkeypatch, [_Response(200, [])])
    provider = BinanceHistoricalOhlcvProvider(client=client)
    candles, _endpoint = provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + 10 * M)
    assert candles == [] and len(h.calls) == 1


def test_full_page_then_partial_is_two_requests(monkeypatch):
    # The Q9 sweep path: limit=1500 is capped to the 1000-row page; a 1001-minute gap pages once more.
    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 1000)), _Response(200, _page(T0 + 1000 * M, 1))])
    provider = BinanceHistoricalOhlcvProvider(client=client)
    candles, _endpoint = provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + 1001 * M, limit=1500)
    assert len(candles) == 1001 and len(h.calls) == 3   # +1 boundary probe: cursor reached end exactly
    assert h.calls[1]["params"]["startTime"] == int((T0 + 1000 * M).timestamp() * 1000)


def test_429_defers_immediately_and_records_the_full_wait(monkeypatch):
    # Root fix: no in-process capped retries. One call, no sleep, the FULL Retry-After is
    # recorded in the shared gate, and a typed throttled error carries it.
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after=120)])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.retry_after == 120.0
    assert len(h.calls) == 1 and h.sleeps == []
    assert gate.records == [(120.0, "HTTP 429")]


def test_active_shared_gate_blocks_every_request_until_it_expires(monkeypatch):
    from datetime import timedelta as _td
    store = _FakeStore()
    store.until = T0 + _td(seconds=120)   # as if another worker (or a pre-restart run) recorded it
    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 1))], store=store)
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.from_shared_gate and len(h.calls) == 0   # zero outbound calls while gated
    store.until = None                                        # gate expired: traffic resumes
    candles = client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert len(candles) == 1 and len(h.calls) == 1


def test_429_without_retry_after_records_the_same_wait_the_old_path_would_sleep(monkeypatch):
    client, h, gate = _client(monkeypatch, [_Response(429)])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert 0 < err.value.retry_after <= 30.0   # computed fallback, never shorter than before
    assert len(h.calls) == 1 and len(gate.records) == 1 and gate.records[0][1] == "HTTP 429"


def test_http_date_retry_after_is_parsed_as_an_absolute_time(monkeypatch):
    import email.utils, time as _time
    future = email.utils.formatdate(_time.time() + 600, usegmt=True)
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after=future)])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert 580 < err.value.retry_after <= 600 and gate.records and gate.records[0][0] > 580


def test_unparseable_retry_after_falls_back_to_the_computed_delay(monkeypatch):
    # Garbage Retry-After never crashes and never shortens the wait: the same computed delay
    # the old path would have slept is recorded instead.
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after="not-a-date")])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert 0 < err.value.retry_after <= 30.0 and len(gate.records) == 1


def test_unreadable_cooldown_state_blocks_sends_fail_closed(monkeypatch):
    from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleUnavailable

    class _UnavailStore(_FakeStore):
        def remaining_seconds(self):
            raise ProviderThrottleUnavailable("db down")

    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 1))], store=_UnavailStore())
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.gate_unavailable and len(h.calls) == 0   # no blind send without cooldown state


def test_missing_gate_table_is_closed_by_default_and_open_only_with_explicit_optout(monkeypatch):
    from contextlib import contextmanager
    from capitalguard.infrastructure.market.provider_throttle import (
        ProviderThrottleStore, ProviderThrottleUnavailable)

    @contextmanager
    def no_table_session():
        raise RuntimeError('no such table: provider_throttle')
        yield

    closed = ProviderThrottleStore(allow_missing_table=False)
    monkeypatch.setattr(closed, "_session", no_table_session)
    with pytest.raises(ProviderThrottleUnavailable):
        closed.throttled_until()          # a schema/routing error never proves "no cooldown"

    open_fixture = ProviderThrottleStore(allow_missing_table=True)
    monkeypatch.setattr(open_fixture, "_session", no_table_session)
    assert open_fixture.throttled_until() is None   # explicit test-fixture opt-out only


def test_unpersisted_wait_is_still_honored_by_the_observing_process(monkeypatch):
    # Durable write fails -> the process that saw the 429 keeps the wait locally and defers
    # its own later requests; other workers cannot be promised (documented bound).
    import capitalguard.infrastructure.market.provider_throttle as throttle_module
    from capitalguard.infrastructure.market.provider_throttle import ProviderThrottleStore

    throttle_module._LOCAL_NOT_BEFORE = None

    class _StubQuery:
        def filter(self, *a): return self
        def with_for_update(self, *a): return self
        def one_or_none(self): return None

    class _StubSession:
        def query(self, *a): return _StubQuery()      # reads succeed: no gate row
        def get(self, *a): return None
        def add(self, *a): pass
        def commit(self): raise RuntimeError("db down")   # writes fail
        def rollback(self): pass
        def close(self): pass

    from contextlib import contextmanager
    @contextmanager
    def stub_session():
        yield _StubSession()

    real_store = ProviderThrottleStore()
    monkeypatch.setattr(real_store, "_session", stub_session)
    monkeypatch.setattr(client_module, "_throttle_store", lambda: real_store)
    try:
        harness = _Harness(monkeypatch, [_Response(429, retry_after=120), _Response(200, _page(T0, 1))])
        client = BinanceClient()
        with pytest.raises(HistoricalProviderThrottled) as err:
            client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
        assert err.value.retry_after == 120.0
        with pytest.raises(HistoricalProviderThrottled) as err2:
            client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
        assert err2.value.from_shared_gate and not err2.value.gate_unavailable
        assert len(harness.calls) == 1   # only the first request crossed; the wait holds locally
    finally:
        throttle_module._LOCAL_NOT_BEFORE = None


def test_gate_write_failure_still_defers_with_the_full_wait(monkeypatch):
    class _BrokenStore(_FakeStore):
        def record_wait(self, seconds, reason):
            raise RuntimeError("db down")

    client, h, _gate = _client(monkeypatch, [_Response(429, retry_after=120)], store=_BrokenStore())
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.retry_after == 120.0 and len(h.calls) == 1   # the wait is not lost with the store


def test_preflight_to_send_race_is_bounded_to_the_in_flight_request(monkeypatch):
    # The gate check and the send are not atomic: a throttle can land in between. The one
    # in-flight request then answers 429, records the full wait, and defers - at most one
    # request ever crosses the race window, and no in-process retry follows it.
    client, h, gate = _client(monkeypatch, [_Response(429, retry_after=90)])
    with pytest.raises(HistoricalProviderThrottled):
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert len(h.calls) == 1 and h.sleeps == [] and gate.records == [(90.0, "HTTP 429")]


def test_timeout_storm_retries_then_raises_typed_error(monkeypatch):
    client, h, _gate = _client(monkeypatch, [requests.Timeout("t")] * 5)
    with pytest.raises(HistoricalMarketProviderError, match="Timeout"):
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert len(h.calls) == 5 and len(h.sleeps) == 4 and all(0 < s <= 30.0 for s in h.sleeps)


def test_418_defers_immediately_and_records_the_full_wait(monkeypatch):
    # Root fix: 418 is honored exactly like 429 - one call, no generic-path retry burst,
    # full Retry-After recorded.
    client, h, gate = _client(monkeypatch, [_Response(418, retry_after=300)])
    with pytest.raises(HistoricalProviderThrottled) as err:
        client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=T0, end=T0 + M, market="FUTURES")
    assert err.value.retry_after == 300.0
    assert len(h.calls) == 1 and h.sleeps == []
    assert gate.records == [(300.0, "HTTP 418")]


def test_exact_page_multiple_gap_no_longer_fails_on_a_degenerate_request(monkeypatch):
    # Regression: before the fix this raised "bounds are invalid" (start==end request). Now the
    # provider probes the boundary candle with a one-interval-extended end and filters to the
    # requested window: 2 requests, no error, inclusive boundary preserved.
    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 1000)), _Response(200, [])])
    provider = BinanceHistoricalOhlcvProvider(client=client)
    candles, _endpoint = provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + 1000 * M, limit=1500)
    assert len(candles) == 1000 and len(h.calls) == 2


def test_boundary_probe_never_lets_an_out_of_window_candle_through(monkeypatch):
    # The extended boundary request may return the candle that opens AFTER the requested end;
    # it must be filtered before anything downstream (the sweep's evaluator trusts the fetch).
    rows = _page(T0, 1000) + _page(T0 + 1001 * M, 1)   # stray candle beyond the window
    client, h, _gate = _client(monkeypatch, [_Response(200, _page(T0, 1000)), _Response(200, rows[1000:])])
    provider = BinanceHistoricalOhlcvProvider(client=client)
    candles, _endpoint = provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + 1000 * M, limit=1500)
    assert len(candles) == 1000
    assert max(c.open_time for c in candles) == T0 + 999 * M   # nothing past the requested end


def test_sweep_scale_three_day_gap_is_five_page_requests(monkeypatch):
    # One sweep group fetch over a 3-day 1m gap: 4320 candles, 1000/page -> 5 outbound requests.
    script = [_Response(200, _page(T0 + i * 1000 * M, 1000)) for i in range(4)] + [_Response(200, _page(T0 + 4000 * M, 320))]
    client, h, _gate = _client(monkeypatch, script)
    provider = BinanceHistoricalOhlcvProvider(client=client)
    candles, _endpoint = provider.fetch(asset="BTCUSDT", market="FUTURES", interval="1m", start=T0, end=T0 + 4320 * M, limit=1500)
    assert len(candles) == 4320 and len(h.calls) == 6 and h.sleeps == []   # 5 pages + 1 boundary probe
