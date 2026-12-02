"""Returned-error typing: exception text and raw HTTP bodies must not travel
inside result objects toward callers (user notifications, DB event payloads).

Follow-up to B2b-3. Three sites, each driven with a secret-bearing failure:
1. parsing_service.extract_trade_data outer except: ParsingResult.error_message
   carries only the exception class name (no consumer reads it today; verified
   by repo-wide consumer trace).
2. binance_exec.place_order: OrderResult.message carries the HTTP status and
   the parsed integer Binance error code only - never response.text (which
   autotrade_service forwards into a user Telegram notification and a DB
   ORDER_FAILED event) and never str(e).
3. system_monitor.check_system_health: {'error': ...} carries the exception
   class name only (sole consumer is the internal monitor loop).

Compatibility pinned: result shapes and keys are unchanged, values are still
str; autotrade's `res.message[:160]` slicing and event_data keys keep working.
"""
import types

import pytest

SECRET = "s3cr3t-api-key-DO-NOT-LEAK-9f8e7d"


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.text = body
        self._body = body

    def json(self):
        import json

        return json.loads(self._body)


@pytest.mark.asyncio
async def test_binance_order_error_message_excludes_response_body():
    from capitalguard.infrastructure.execution import binance_exec

    client = binance_exec.BinanceExec.__new__(binance_exec.BinanceExec)
    client.is_futures = True

    async def fake_post(path, params, signed):
        return _FakeResponse(400, '{"code":-1121,"msg":"' + SECRET + '"}')

    client._post = fake_post
    res = await client.place_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity=0.01)
    assert res.ok is False
    assert SECRET not in res.message
    assert "-1121" in res.message and "400" in res.message
    assert isinstance(res.message, str)  # compat: autotrade slices res.message[:160]


@pytest.mark.asyncio
async def test_binance_order_exception_message_is_type_only():
    from capitalguard.infrastructure.execution import binance_exec

    client = binance_exec.BinanceExec.__new__(binance_exec.BinanceExec)
    client.is_futures = False

    async def boom(path, params, signed):
        raise RuntimeError(SECRET)

    client._post = boom
    res = await client.place_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity=0.01)
    assert res.ok is False
    assert res.message == "exception: RuntimeError"
    assert SECRET not in res.message


@pytest.mark.asyncio
async def test_binance_order_success_still_returns_payload():
    from capitalguard.infrastructure.execution import binance_exec

    client = binance_exec.BinanceExec.__new__(binance_exec.BinanceExec)
    client.is_futures = False

    async def ok_post(path, params, signed):
        return _FakeResponse(200, '{"orderId": 42}')

    client._post = ok_post
    res = await client.place_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity=0.01)
    assert res.ok is True and res.payload == {"orderId": 42}


@pytest.mark.asyncio
async def test_parsing_result_error_message_is_type_only(monkeypatch):
    from capitalguard.application.services import parsing_service

    import contextlib

    class FakeRepo:
        def __init__(self, session):
            self.session = session

        def add_attempt(self, user_id, raw_content):
            return types.SimpleNamespace(id=1)

        def get_active_templates(self, user_id):
            return []

        def update_attempt(self, **kw):
            pass

    @contextlib.contextmanager
    def fake_scope():
        yield object()

    monkeypatch.setattr(parsing_service, "session_scope", fake_scope)
    svc = parsing_service.ParsingService(parsing_repo_class=FakeRepo)
    svc._find_recent_same_content_attempt = lambda session, user_id, content: None

    def boom(cleaned):
        raise RuntimeError(SECRET)

    svc._apply_ner_fallback = boom
    res = await svc.extract_trade_data("BUY BTC 50000 49000 52000", 1)
    assert res.success is False
    assert res.error_message == "RuntimeError"
    assert SECRET not in (res.error_message or "")


@pytest.mark.asyncio
async def test_system_health_error_value_is_type_only(monkeypatch):
    pytest.importorskip("psutil")  # dead module, psutil is not in requirements.txt (CI does not install it)
    from capitalguard.infrastructure.monitoring import system_monitor

    monkeypatch.setattr(
        system_monitor.psutil,
        "virtual_memory",
        lambda: (_ for _ in ()).throw(RuntimeError(SECRET)),
    )
    mon = system_monitor.SystemMonitor.__new__(system_monitor.SystemMonitor)
    health = await mon.check_system_health()
    assert health == {"error": "RuntimeError"}
    assert SECRET not in str(health)
