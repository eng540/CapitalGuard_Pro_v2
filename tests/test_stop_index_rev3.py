"""rev3: tracked-follower stops patched in the same commit scope, patch-then-verify against the DB, deterministic
two-thread interleavings (including a failing verification read). Offline; proves in-process behavior only."""
import contextlib
import random
import threading
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from tests.test_stop_index_hardening import _setup, KEY, _stop, SECRET, caplog  # noqa: F401
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum

D = Decimal


class FakeDB:
    """Committed stop of item 1, read through the REAL reconcile_stop_from_db via a patched session_scope."""

    def __init__(self, v):
        self.v = D(v)
        self.lock = threading.Lock()
        self.fail_reads = 0
        self.after_read = None  # hook run right after a read returned (a commit can land here)

    @contextlib.contextmanager
    def scope(self):
        db = self

        class Q:
            def filter(self, *a):
                return self

            def first(self):
                if db.fail_reads:
                    db.fail_reads -= 1
                    raise ConnectionError(SECRET)
                with db.lock:
                    val = db.v
                if db.after_read:
                    hook, db.after_read = db.after_read, None
                    hook()
                return (val,)

        class S:
            def query(self, *a):
                return Q()
        yield S()


def mk(monkeypatch, db, start="1650"):
    monkeypatch.setattr(als, "session_scope", db.scope)
    monkeypatch.setattr(als, "independent_read_session", db.scope)  # reconcile reads use the independent session
    s = AlertService(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    s.active_triggers = {KEY: [{"id": 1, "item_type": "recommendation", "asset": "ETHUSDT", "market": "Futures",
                                "stop_loss": D(start)}]}
    return s


def cur(s):
    return s.active_triggers[KEY][0]["stop_loss"]


def commit_and_patch(s, db, v, reconcile=True):
    with db.lock:
        db.v = D(v)  # the DB commit
    s.apply_committed_stop("recommendation", 1, v)
    return s.reconcile_stop_from_db("recommendation", 1) if reconcile else None


def test_out_of_order_patches_converge_to_the_latest_commit_with_verification(monkeypatch):
    db = FakeDB("1650")
    s = mk(monkeypatch, db)
    with db.lock:
        db.v = D("1667")  # C1
    with db.lock:
        db.v = D("1640")  # C2, the latest
    s.apply_committed_stop("recommendation", 1, "1640")  # patch of C2 arrives first
    assert s.reconcile_stop_from_db("recommendation", 1) == "ok"
    s.apply_committed_stop("recommendation", 1, "1667")  # late patch of C1
    assert cur(s) == D("1667")  # the transient wrong state exists (same as rev2)
    assert s.reconcile_stop_from_db("recommendation", 1) == "ok"  # C1's own verification corrects it
    assert cur(s) == D("1640")


def test_negative_control_without_verification_the_late_patch_wins(monkeypatch):
    db = FakeDB("1650")
    s = mk(monkeypatch, db)
    with db.lock:
        db.v = D("1640")
    s.apply_committed_stop("recommendation", 1, "1640")
    s.apply_committed_stop("recommendation", 1, "1667")
    assert cur(s) == D("1667") != db.v


def test_commit_landing_between_the_verification_read_and_the_apply_is_fixed_by_its_own_patcher(monkeypatch):
    db = FakeDB("1667")
    s = mk(monkeypatch, db)

    def later_commit():  # C2 commits right after A's verification read; its patcher B runs completely
        commit_and_patch(s, db, "1640")
    db.after_read = later_commit
    s.apply_committed_stop("recommendation", 1, "1667")  # A
    s.reconcile_stop_from_db("recommendation", 1)  # A read 1667 (cache 1667 = ok), then B ran inside the hook
    assert cur(s) == db.v == D("1640")


def test_verification_read_failure_is_a_documented_residual_not_a_closure(monkeypatch, caplog):
    db = FakeDB("1640")
    s = mk(monkeypatch, db)
    s.apply_committed_stop("recommendation", 1, "1667")  # late patch of an older commit
    db.fail_reads = 3
    verdict = s.reconcile_stop_from_db("recommendation", 1)
    assert verdict == "read_failed"
    assert cur(s) == D("1667")  # stale: ONLY the scheduled rebuild can correct it now
    assert "HUNTER2" not in caplog.text and "Stop reconcile read failed (ConnectionError)" in caplog.text


def test_not_in_index_and_unknown_type_never_raise(monkeypatch):
    db = FakeDB("1650")
    s = mk(monkeypatch, db)
    s.active_triggers = {}
    assert s.reconcile_stop_from_db("recommendation", 1) == "not_in_index"
    assert s.reconcile_stop_from_db("bogus", 1) == "not_in_index"


def test_unsettled_after_bounded_rounds_when_the_db_keeps_moving(monkeypatch):
    db = FakeDB("1650")
    s = mk(monkeypatch, db)
    n = {"i": 0}
    s.apply_committed_stop("recommendation", 1, "1600")  # cache differs from the DB so verification has work to do
    real = s.apply_committed_stop

    def moving(t, i, v):
        r = real(t, i, v)
        n["i"] += 1
        with db.lock:
            db.v = D(1000 + n["i"])  # another commit lands during every verification round
        return r
    monkeypatch.setattr(s, "apply_committed_stop", moving)
    assert s.reconcile_stop_from_db("recommendation", 1, max_rounds=3) == "unsettled"
    assert n["i"] == 3  # bounded


@pytest.mark.parametrize("seed", range(5))
def test_two_thread_stress_final_cache_equals_final_db(monkeypatch, seed):
    db = FakeDB("1650")
    s = mk(monkeypatch, db)
    rnd = random.Random(seed)
    barrier = threading.Barrier(2)

    def writer(base):
        barrier.wait()
        for i in range(150):
            commit_and_patch(s, db, str(base + i))
            if rnd.random() < 0.3:
                threading.Event().wait(0.0001)
    t1 = threading.Thread(target=writer, args=(2000,))
    t2 = threading.Thread(target=writer, args=(3000,))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert cur(s) == db.v  # every writer verifies after its own apply, so the last verifier fixes any reorder


# ---- follower closure through the real lifecycle ----

async def _follower_setup(db_session, monkeypatch, with_follower=True):
    user, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    t = UserTrade(user_id=user.id, asset="ETHUSDT", side="LONG", entry=D("1668"), stop_loss=D("1650"),
                  targets=[{"price": "1673", "close_percent": 50}, {"price": "1678", "close_percent": 50}],
                  status=UserTradeStatusEnum.ACTIVATED, public_ref="TRD-REV300000000000000000001",
                  open_size_percent=D("100"), source_type="TRACKED_RECOMMENDATION", source_recommendation_id=rec.id)
    db_session.add(t)
    db_session.commit()
    await svc.build_triggers_index()
    from capitalguard.application.services import lifecycle_service as ls
    from capitalguard.infrastructure.db.models import UserTradeEvent as _UTE
    # the test engine has no Decimal-aware JSON serializer (the production engines do, db/base.py): stringify here
    monkeypatch.setattr(ls, "UserTradeEvent", lambda **kw: _UTE(**{**kw, "event_data": {k: (str(v) if isinstance(v, D) else v) for k, v in (kw.get("event_data") or {}).items()}}))

    async def _q(*a, **k):
        return None
    monkeypatch.setattr(life, "_notify_trade_event", _q)
    return user, rec, t, svc, life


def _follower(svc):
    return [x for x in svc.active_triggers[KEY] if x["item_type"] == "user_trade"][0]


@pytest.mark.asyncio
async def test_manual_sl_edit_patches_tracked_followers_in_the_same_commit_scope_loop_down(db_session, monkeypatch):
    user, rec, t, svc, life = await _follower_setup(db_session, monkeypatch)
    assert svc._bg_loop is None
    await life.update_sl_for_user_async(rec.id, "7703", D("1667"), db_session)
    assert D(str(t.stop_loss)) == D("1667")  # DB mirrored
    assert _follower(svc)["stop_loss"] == D("1667")  # index patched without a loop
    assert _stop(svc) == D("1667")
    assert db_session.info.get("cg_follower_stops") in (None, [])  # consumed


@pytest.mark.asyncio
async def test_breakeven_does_not_mirror_to_followers_and_does_not_touch_their_index_entry(db_session, monkeypatch):
    """Actual semantics: only the manual SL path mirrors the source stop to followers; BE leaves them alone."""
    user, rec, t, svc, life = await _follower_setup(db_session, monkeypatch)
    await life.move_sl_to_breakeven_async(rec.id, db_session)
    assert D(str(t.stop_loss)) == D("1650")
    assert _follower(svc)["stop_loss"] == D("1650")
    assert _stop(svc) == D("1668.834")


@pytest.mark.asyncio
async def test_failed_commit_clears_recorded_follower_stops_and_patches_nothing(db_session, monkeypatch):
    user, rec, t, svc, life = await _follower_setup(db_session, monkeypatch)
    db_session.info["cg_follower_stops"] = [("user_trade", t.id, D("1111"))]
    monkeypatch.setattr(db_session, "commit", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setattr(db_session, "rollback", lambda: None)
    with pytest.raises(RuntimeError):
        await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True)
    assert "cg_follower_stops" not in db_session.info
    assert _follower(svc)["stop_loss"] == D("1650")


@pytest.mark.asyncio
async def test_retried_edit_in_one_session_uses_the_last_recorded_follower_stop(db_session, monkeypatch):
    user, rec, t, svc, life = await _follower_setup(db_session, monkeypatch)
    db_session.info["cg_follower_stops"] = [("user_trade", t.id, D("1111")), ("user_trade", t.id, D("1667"))]
    t.stop_loss = D("1667")
    await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True)
    assert _follower(svc)["stop_loss"] == D("1667")


@pytest.mark.asyncio
async def test_lifecycle_runs_verification_after_a_wrong_late_patch(db_session, monkeypatch):
    """Simulates the late patch of an older commit inside the real lifecycle path: the verification must correct it."""
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    real = svc.apply_committed_stop
    calls = []

    def late_old(t, i, v):
        calls.append(v)
        return real(t, i, "1500") if len(calls) == 1 else real(t, i, v)  # first patch arrives with an OLDER value
    monkeypatch.setattr(svc, "apply_committed_stop", late_old)
    await life.update_sl_for_user_async(rec.id, "7703", D("1667"), db_session)
    assert _stop(svc) == D("1667")
    assert calls[0] == D("1667") and len(calls) >= 2  # reconcile re-patched with the DB value


@pytest.mark.asyncio
async def test_retried_edit_last_wins_is_visible_even_when_verification_read_fails(db_session, monkeypatch):
    """With reconcile unable to read (read_failed), the pre-patch value is what stays: it must be the LAST recorded one.
    (With a working read the reconcile would mask a first-wins dedupe, which is why the earlier test could not see it.)"""
    user, rec, t, svc, life = await _follower_setup(db_session, monkeypatch)
    monkeypatch.setattr(svc, "reconcile_stop_from_db", lambda *a, **k: "read_failed")
    db_session.info["cg_follower_stops"] = [("user_trade", t.id, D("1111")), ("user_trade", t.id, D("1667"))]
    t.stop_loss = D("1667")
    await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True)
    assert _follower(svc)["stop_loss"] == D("1667")
