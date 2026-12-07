"""Real PostgreSQL: the per-user advisory lock that closes the concurrent overshoot of the count meters (#553).
Lock only when PLAN_LIMITS_ENFORCED is on; bounded wait; fails OPEN on timeout."""
import threading
import time

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_plans_concurrency_20261207 import _limit_one, _trade, plan_limits_restored  # noqa: F401


def _race(factory, uid, tag):
    from capitalguard.application.services.entitlement_service import EntitlementService

    barrier = threading.Barrier(2, timeout=20)
    out, errs = {}, []

    def worker(n):
        s = factory()
        try:
            t = _trade(uid, f"T-{tag}-{n}")
            s.add(t); s.flush()
            barrier.wait()
            out[n] = EntitlementService().shadow_tracked_rec_cap(s, t)
            s.commit()
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc)); s.rollback()
        finally:
            s.close()

    ts = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
    [t.start() for t in ts]; [t.join(40) for t in ts]
    assert not errs, errs
    return sorted((out[1].used, out[2].used)), sorted((out[1].allowed, out[2].allowed))


def test_flag_on_second_concurrent_transaction_sees_the_first(factory, monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    s = factory(); uid = _limit_one(s, 7801).id; s.commit(); s.close()
    used, allowed = _race(factory, uid, "ON")
    assert used == [1, 2] and allowed == [False, True]  # the later one counts the earlier one and is over limit 1


def test_flag_off_takes_no_lock_and_still_overshoots(factory, monkeypatch):
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", False, raising=False)
    s = factory(); uid = _limit_one(s, 7802).id; s.commit(); s.close()
    used, allowed = _race(factory, uid, "OFF")
    assert used == [1, 1] and allowed == [True, True]  # unchanged shadow-mode behaviour


def test_lock_wait_times_out_and_fails_open_leaving_the_transaction_usable(factory, monkeypatch):
    from capitalguard.application.services.entitlement_service import EntitlementService
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    holder, waiter = factory(), factory()
    try:
        uid = _limit_one(holder, 7803).id
        holder.commit()
        assert EntitlementService.lock_user_meters(holder, uid) is True  # holder keeps the lock (no commit)
        t0 = time.monotonic()
        assert EntitlementService.lock_user_meters(waiter, uid, wait_seconds=0.3) is False
        assert 0.25 <= time.monotonic() - t0 < 3
        assert waiter.execute(text("select 1")).scalar() == 1  # not poisoned
        other = _limit_one_user(waiter)
        assert other  # a different user is never blocked
        assert EntitlementService.lock_user_meters(waiter, other, wait_seconds=0.3) is True
    finally:
        holder.rollback(); holder.close(); waiter.rollback(); waiter.close()


def _limit_one_user(s):
    from tests.test_pg_plans_savepoints_20261207 import _user

    return _user(s, 7804).id


def test_forward_cap_flag_on_second_concurrent_receipt_sees_the_first(factory, monkeypatch):
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from capitalguard.config import settings
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt

    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    s = factory(); u = _limit_one(s, 7805)
    s.execute(text("UPDATE plan_limits SET limit_value = 1 WHERE plan_code = 'FREE' AND limit_key = 'HISTORICAL_FORWARDS_PER_DAY'"))
    from tests.test_plans_forward_meter_shadow_20261207 import _batch

    import uuid

    code = f"CH-ML-{uuid.uuid4().hex[:8]}"
    b = _batch(s, u, code=code, chat=-(10**12 + uuid.uuid4().int % 10**9))  # unique: channel_catalog is not truncated
    uid, bid, chat = u.id, b.id, u.telegram_user_id
    s.commit(); s.close()
    barrier = threading.Barrier(2, timeout=20)
    out, errs = {}, []

    def worker(n):
        ses = factory()
        try:
            r = HistoricalForwardReceipt(
                batch_id=bid, forwarding_user_id=uid, receiver_chat_id=chat, receiver_message_id=9500 + n,
                source_chat_id=-1009500, source_message_id=9500 + n, source_message_revision=0, source_origin_type="CHANNEL",
                raw_text="x", content_hash=f"hc{n}", validation_status="STAGED", metadata_json={})
            ses.add(r); ses.flush()
            barrier.wait()
            out[n] = HistoricalForwardingService()._shadow_plan_cap(ses, r)
            ses.commit()
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc)); ses.rollback()
        finally:
            ses.close()

    ts = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
    [t.start() for t in ts]; [t.join(40) for t in ts]
    assert not errs, errs
    try:
        assert sorted((out[1].used, out[2].used)) == [1, 2] and sorted((out[1].allowed, out[2].allowed)) == [False, True]
    finally:
        c = factory()
        c.execute(text("DELETE FROM channel_catalog WHERE channel_code = :c"), {"c": code})  # cascades to batch and receipts
        c.commit(); c.close()
