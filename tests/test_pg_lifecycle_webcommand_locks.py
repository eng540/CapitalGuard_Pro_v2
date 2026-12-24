"""B1 test-only: real-PostgreSQL proofs that the existing SELECT ... FOR UPDATE in lifecycle_service and
web_command_service makes concurrent duplicate commands take effect exactly once. No source changes, no new locking
requirements: each test asserts the behavior the current code already intends (status guards / idempotency keys).
Same guards as tests/test_pg_locking.py (loopback cg_test* db + CG_TEST_PG_CLUSTER_ID)."""
import asyncio
import threading
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401

LC = "capitalguard.application.services.lifecycle_service"


def _seed(factory, status="ACTIVATED"):
    from capitalguard.infrastructure.db.models import User, UserTrade, UserTradeStatusEnum

    s = factory()
    u = User(telegram_user_id=4242, user_type="TRADER", is_active=True)
    s.add(u)
    s.flush()
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("90"), targets=[],
                  status=UserTradeStatusEnum[status], public_ref="TRD-TESTLOCK0000000000000001", open_size_percent=Decimal("100"))
    s.add(t)
    s.commit()
    out = (u.id, t.id)
    s.close()
    return out


def _run_two(fn):
    errs, res = [], []

    def target(i):
        try:
            res.append(asyncio.run(fn(i)))
        except Exception as exc:  # noqa: BLE001
            res.append(exc)

    ts = [threading.Thread(target=target, args=(i,)) for i in range(2)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    return res


def test_concurrent_sl_hit_events_apply_exactly_once(factory, monkeypatch):
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import UserTradeEvent

    _, trade_id = _seed(factory)

    @contextmanager
    def scope():
        s = factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(f"{LC}.session_scope", scope)
    svc = LifecycleService(repo=SimpleNamespace(), notifier=SimpleNamespace())
    svc.alert_service = None
    notified = []
    arrived = threading.Event()

    async def fake_notify(session, trade, title, detail, mode="AUTO", **_kwargs):
        notified.append(title)

    # Outputs-C: the notice is staged inside the event transaction and
    # flushed by the REAL _commit_and_dispatch after commit; a fake
    # commit-only replacement would strand it. Keep the real dispatch so
    # exactly-once covers the notice, not only the SL_HIT row.
    monkeypatch.setattr(svc, "_notify_trade_event", fake_notify)
    # Widen the race window on the first caller so an unlocked second caller would read ACTIVATED too.
    orig_format = LifecycleService._trade_identity_context if hasattr(LifecycleService, "_trade_identity_context") else None
    import capitalguard.application.services.lifecycle_service as mod
    real_price_return = mod.price_return_pct
    state = {"n": 0}
    lock = threading.Lock()

    def slow_price_return(*a, **k):
        with lock:
            state["n"] += 1
            first = state["n"] == 1
        if first:
            arrived.wait(1.5)  # an unlocked second caller reaches here and sets `arrived`; a locked one cannot
        else:
            arrived.set()
        return real_price_return(*a, **k)

    monkeypatch.setattr(mod, "price_return_pct", slow_price_return)

    async def go(_):
        await svc.process_user_trade_sl_hit_event(trade_id, Decimal("90"))

    _run_two(go)
    s = factory()
    try:
        events = s.query(UserTradeEvent).filter_by(user_trade_id=trade_id, event_type="SL_HIT").count()
    finally:
        s.close()
    assert events == 1, f"SL_HIT recorded {events} times"
    assert len(notified) == 1


def test_concurrent_close_user_trade_same_idempotency_key_closes_once(factory):
    from unittest.mock import AsyncMock
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.application.services.web_command_service import WebCommandService, WebTradeAttemptUnconfirmed
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum, WebCommandAudit

    _, trade_id = _seed(factory)
    seen = threading.Event()
    release = threading.Event()
    notices = []

    async def quote(*_args, **_kwargs):
        seen.set()
        assert release.wait(10), "duplicate did not reach Core"
        return 101.0

    async def notify(*_args, **_kwargs):
        notices.append(1)

    life = LifecycleService(None, notifier=None)
    life._notify_trade_event = AsyncMock(side_effect=notify)
    price = SimpleNamespace(get_cached_price=AsyncMock(side_effect=quote))
    svc = WebCommandService()
    results = []

    async def run():
        with factory() as session:
            return await svc.close_user_trade(session, actor_telegram_id=4242, public_ref="TRD-TESTLOCK0000000000000001",
                idempotency_key="idem-key-0001", lifecycle_service=life, price_service=price)

    def first():
        try:
            results.append(asyncio.run(run()))
        except Exception as exc:
            results.append(exc)

    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert seen.wait(10), results
        with pytest.raises(WebTradeAttemptUnconfirmed):
            asyncio.run(run())
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive() and len(results) == 1 and isinstance(results[0], dict), results
    assert asyncio.run(run()) == results[0]
    price.get_cached_price.assert_awaited_once()
    assert notices == [1]
    with factory() as session:
        assert session.get(UserTrade, trade_id).status == UserTradeStatusEnum.CLOSED
        assert session.query(UserTradeEvent).filter_by(user_trade_id=trade_id, event_type="MANUAL_CLOSE").count() == 1
        assert session.query(WebCommandAudit).filter_by(idempotency_key="idem-key-0001", status="COMPLETED").count() == 1
