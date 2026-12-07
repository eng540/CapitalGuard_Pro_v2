"""Real PostgreSQL: the count-based plan meters take no lock (design note section 3). Two transactions that each add a
tracked trade before either commits both read used=1 and are both "allowed" at limit 1, so the committed count ends at
2. This is a CHARACTERISATION of today's shadow-only behaviour, not a guarantee: if enforcement is ever turned on,
a lock (or a re-check after commit) is needed and this test must be changed on purpose. A sequential control proves
the meter itself does count the second trade."""
import threading
from decimal import Decimal

import pytest
from sqlalchemy import text

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_plans_savepoints_20261207 import _seed_plans, _user


@pytest.fixture(autouse=True)
def plan_limits_restored(engine):
    """plan_limits has no FK to users, so the users TRUNCATE does not clear it and a test that edits a limit would leak
    it to later PG plans tests in the same run. Snapshot the table before and put it back after."""
    def snap():
        with engine.connect() as c:
            return {(r[0], r[1]): r[2] for r in c.execute(text("SELECT plan_code, limit_key, limit_value FROM plan_limits"))}
    before = snap()
    yield
    with engine.begin() as c:
        for (plan, key), val in snap().items():
            if (plan, key) not in before:
                c.execute(text("DELETE FROM plan_limits WHERE plan_code=:p AND limit_key=:k"), {"p": plan, "k": key})
        for (plan, key), val in before.items():
            c.execute(text("UPDATE plan_limits SET limit_value=:v WHERE plan_code=:p AND limit_key=:k"), {"v": val, "p": plan, "k": key})


def _trade(uid, ref):
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum

    return UserTrade(user_id=uid, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                     targets=[{"price": "105", "close_percent": 100}], status=UserTradeStatusEnum.ACTIVATED,
                     source_type="FORWARD", public_ref=ref)


def _limit_one(s, uid):
    _seed_plans(s)
    s.execute(text("UPDATE plan_limits SET limit_value = 1 WHERE plan_code = 'FREE' AND limit_key = 'ACTIVE_TRACKED_RECS'"))
    return _user(s, uid)


def test_sequential_second_trade_is_over_limit(factory):
    from capitalguard.application.services.entitlement_service import EntitlementService

    s = factory()
    try:
        u = _limit_one(s, 7701)
        svc = EntitlementService()
        s.add(_trade(u.id, "T-SEQ-1")); s.flush()
        assert svc.tracked_rec_decision(s, u.id).allowed is True
        s.add(_trade(u.id, "T-SEQ-2")); s.flush()
        d = svc.tracked_rec_decision(s, u.id)
        assert (d.allowed, d.used, d.limit) == (False, 2, 1)
    finally:
        s.rollback(); s.close()  # release locks even on failure


def test_concurrent_transactions_both_pass_the_unlocked_count(factory):
    from capitalguard.application.services.entitlement_service import EntitlementService

    setup = factory()
    u = _limit_one(setup, 7702)
    uid = u.id
    setup.commit(); setup.close()
    barrier = threading.Barrier(2, timeout=20)
    out, errs = {}, []

    def worker(n):
        s = factory()
        try:
            s.add(_trade(uid, f"T-CC-{n}")); s.flush()
            barrier.wait()  # both rows are flushed, neither is committed: each sees only its own
            out[n] = EntitlementService().tracked_rec_decision(s, uid)
            barrier.wait()
            s.commit()
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc)); s.rollback()
        finally:
            s.close()

    ts = [threading.Thread(target=worker, args=(i,)) for i in (1, 2)]
    [t.start() for t in ts]; [t.join(40) for t in ts]
    assert not errs, errs
    assert [out[i].allowed for i in (1, 2)] == [True, True] and [out[i].used for i in (1, 2)] == [1, 1]
    check = factory()
    assert EntitlementService().active_tracked_recs_used(check, uid) == 2  # committed count overshoots the limit of 1
    check.close()
