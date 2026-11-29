import asyncio
import logging

import pytest

from capitalguard.infrastructure.market import ws_client as wc


def test_delay_doubles_and_caps():
    assert [wc.reconnect_delay(n) for n in (1, 2, 3, 4, 5, 8, 50)] == [5, 10, 20, 40, 60, 60, 60]
    for n in (0, -3, 1024, 1025, 10**6):
        assert 5 <= wc.reconnect_delay(n) <= 60


def test_failure_logging_is_sparse():
    logged = [n for n in range(1, 31) if wc._should_log_failure(n)]
    assert logged == [1, 2, 3, 10, 20, 30]


class _Boom:
    def __init__(self, *a, **k):
        raise OSError("blocked")


def test_blocked_endpoint_backs_off_and_logs_sparsely(monkeypatch):
    delays = []
    client = wc.BinanceWSClient()
    client._running = True

    async def fake_sleep(d):
        delays.append(d)
        if len(delays) >= 12:
            client._running = False

    monkeypatch.setattr(wc.websockets, "connect", _Boom)
    monkeypatch.setattr(wc.asyncio, "sleep", fake_sleep)
    records = []

    class _Spy:
        def __getattr__(self, name):
            level = getattr(logging, name.upper())
            return lambda msg, *a, **k: records.append((level, msg % a if a else msg))

    monkeypatch.setattr(wc, "log", _Spy())
    asyncio.run(client._listen_loop())
    assert delays[:8] == [5, 10, 20, 40, 60, 60, 60, 60] and set(delays[8:]) == {60}
    errors = [m for lvl, m in records if lvl >= logging.WARNING]
    assert len(errors) == 4  # failures 1, 2, 3 and 10 of 12
    assert all("blocked" not in m for m in errors)


def test_successful_connect_resets_backoff(monkeypatch):
    delays = []
    client = wc.BinanceWSClient()
    client._running = True
    calls = {"n": 0}

    class _Conn:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False
        async def recv(self):
            raise wc.websockets.exceptions.ConnectionClosed(None, None)

    def connect(*a, **k):
        calls["n"] += 1
        if calls["n"] in (1, 2, 3):
            raise OSError("x")
        if calls["n"] == 4:
            return _Conn()
        raise OSError("x")

    async def fake_sleep(d):
        delays.append(d)
        if len(delays) >= 6:
            client._running = False

    monkeypatch.setattr(wc.websockets, "connect", connect)
    monkeypatch.setattr(wc.asyncio, "sleep", fake_sleep)
    asyncio.run(client._listen_loop())
    # 5, 10, 20 for the failures, then connect succeeded and dropped (failures=1 again): 5
    assert delays[:4] == [5, 10, 20, 5]
