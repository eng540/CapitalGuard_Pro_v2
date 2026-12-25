"""Autotrade error chain typing (contract tests).

execute_for_rec_async must never leak exception text into logs, the
ORDER_FAILED DB event, the admin Telegram notification, or the returned
dict. Messages stay str with the same keys; static operator messages are
unchanged.
"""
import logging
import types

import pytest

from capitalguard.application.services import autotrade_service
from capitalguard.application.services.autotrade_service import AutoTradeService

SECRET = "s3cr3t-order-detail-DO-NOT-LEAK-3c2d1e"


class FakeRepo:
    def __init__(self, rec):
        self._rec = rec
        self.events = []

    def get(self, session, rec_id):
        return self._rec

    def update_with_event(self, session, rec, kind, data):
        self.events.append((kind, data))


class FakeNotifier:
    def __init__(self):
        self.texts = []

    async def send_admin_alert(self, text):
        self.texts.append(text)


def _rec(**over):
    vals = dict(side="LONG", entry=50000.0, stop_loss=49000.0, asset="BTCUSDT", order_type="MARKET")
    vals.update(over)
    return types.SimpleNamespace(
        market="Futures",
        side=types.SimpleNamespace(value=vals["side"]),
        entry=types.SimpleNamespace(value=vals["entry"]),
        stop_loss=types.SimpleNamespace(value=vals["stop_loss"]),
        asset=types.SimpleNamespace(value=vals["asset"]),
        order_type=types.SimpleNamespace(value=vals["order_type"]),
    )


def _exec_client(**over):
    return types.SimpleNamespace(
        creds=types.SimpleNamespace(api_key="k", api_secret="s"),
        **over,
    )


def _svc(repo, notifier, risk=None, exec_client=None):
    risk = risk or types.SimpleNamespace()
    exec_client = exec_client or _exec_client()
    return AutoTradeService(repo=repo, notifier=notifier, risk=risk,
                            exec_spot=exec_client, exec_futu=exec_client)


def _assert_no_leak(result, notifier, caplog, secret=SECRET):
    blob = repr(result) + " ".join(notifier.texts)
    assert secret not in blob
    for rec in caplog.records:
        assert secret not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


@pytest.mark.asyncio
async def test_balance_failure_is_typed(caplog):
    notifier = FakeNotifier()

    async def bad_balance():
        raise RuntimeError(SECRET)

    svc = _svc(FakeRepo(_rec()), notifier, exec_client=_exec_client(account_balance=bad_balance))
    with caplog.at_level(logging.DEBUG):
        res = await svc.execute_for_rec_async(object(), 1)
    assert res == {"ok": False, "msg": "Failed to fetch account balance"}
    _assert_no_leak(res, notifier, caplog)


@pytest.mark.asyncio
async def test_invalid_rec_data_is_typed(caplog):
    notifier = FakeNotifier()

    async def ok_balance():
        return 1000.0

    svc = _svc(FakeRepo(_rec(entry=SECRET)), notifier,
               exec_client=_exec_client(account_balance=ok_balance))
    with caplog.at_level(logging.DEBUG):
        res = await svc.execute_for_rec_async(object(), 1)
    assert res["ok"] is False
    assert "ValueError" in res["msg"]
    assert notifier.texts, "operator notification expected"
    _assert_no_leak(res, notifier, caplog)


@pytest.mark.asyncio
async def test_risk_failure_is_typed(caplog):
    notifier = FakeNotifier()

    async def ok_balance():
        return 1000.0

    async def bad_risk(**kw):
        raise ValueError(SECRET)

    svc = _svc(FakeRepo(_rec()), notifier,
               risk=types.SimpleNamespace(compute_qty_async=bad_risk),
               exec_client=_exec_client(account_balance=ok_balance))
    with caplog.at_level(logging.DEBUG):
        res = await svc.execute_for_rec_async(object(), 1)
    assert res["ok"] is False
    assert "ValueError" in res["msg"]
    _assert_no_leak(res, notifier, caplog)


@pytest.mark.asyncio
async def test_place_order_exception_is_typed_everywhere(caplog, monkeypatch):
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "true")
    monkeypatch.setenv("TRADE_LIVE_ENABLED", "true")
    notifier = FakeNotifier()
    repo = FakeRepo(_rec())

    async def ok_balance():
        return 1000.0

    async def ok_risk(**kw):
        return types.SimpleNamespace(qty=0.01, entry=50000.0)

    async def boom_order(**kw):
        raise RuntimeError(SECRET)

    svc = _svc(repo, notifier,
               risk=types.SimpleNamespace(compute_qty_async=ok_risk),
               exec_client=_exec_client(account_balance=ok_balance, place_order=boom_order))
    with caplog.at_level(logging.DEBUG):
        res = await svc.execute_for_rec_async(object(), 1)
    assert res == {"ok": False, "msg": "Order request failed", "error": "RuntimeError"}
    assert repo.events == [("ORDER_FAILED", {"error": "RuntimeError"})]
    # Classification is internal evidence (event/log/result above);
    # the owner face is Arabic with no raw English exception class.
    assert notifier.texts and "RuntimeError" not in notifier.texts[0]
    assert "صُنّف سببه في السجل الداخلي" in notifier.texts[0]
    _assert_no_leak(res, notifier, caplog)
