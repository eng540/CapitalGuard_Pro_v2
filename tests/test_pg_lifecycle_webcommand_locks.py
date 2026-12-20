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

    async def fake_notify(session, trade, title, detail, mode="AUTO"):
        notified.append(title)

    async def fake_commit(session, obj, rebuild_alerts=True):
        session.commit()

    monkeypatch.setattr(svc, "_notify_trade_event", fake_notify)
    monkeypatch.setattr(svc, "_commit_and_dispatch", fake_commit)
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
    from capitalguard.application.services.web_command_service import WebCommandService, WebTradeAttemptUnconfirmed
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum, WebCommandAudit

    _, trade_id = _seed(factory)
    calls = []
    arrived = threading.Event()
    lock = threading.Lock()

    class Price:
        async def get_cached_price(self, *a, **k):
            with lock:
                first = len(calls) == 0 and not arrived.is_set()
            if first:
                arrived.wait(1.5)
            else:
                arrived.set()
            return 101.0

    class Lifecycle:
        async def close_user_trade_async(self, user_id, tid, price, session, **_kw):
            calls.append(tid)
            t = session.get(UserTrade, tid)
            t.status = UserTradeStatusEnum.CLOSED
            t.close_price = price
            session.flush()
            return t

    svc = WebCommandService()

    async def go(_):
        s = factory()
        try:
            out = await svc.close_user_trade(
                s, actor_telegram_id=4242, public_ref="TRD-TESTLOCK0000000000000001",
                idempotency_key="idem-key-0001", lifecycle_service=Lifecycle(), price_service=Price(),
            )
            s.commit()
            return out
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    results = _run_two(go)
    assert len(calls) == 1, "lifecycle close executed more than once"
    ok = [r for r in results if isinstance(r, dict)]
    assert len(ok) >= 1 and len(results) == 2, results
    assert all(isinstance(value, (dict, WebTradeAttemptUnconfirmed)) for value in results), results
    assert asyncio.run(go(None)) == ok[0]  # terminal same-key retry is the original receipt
    assert len(calls) == 1
    s = factory()
    try:
        assert s.query(WebCommandAudit).filter_by(idempotency_key="idem-key-0001").count() == 1
    finally:
        s.close()
