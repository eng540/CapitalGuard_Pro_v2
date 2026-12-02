"""A committed protective-stop edit must reach the in-memory trigger index without depending on the background loop.

Real LifecycleService + real AlertService (REAL schedule_rebuild_index, no stub) + real _symbol_worker.
Only the notifier/outbox and the Binance BE price are stubbed. Offline, fake candle: proves in-process behavior,
not the live runtime and not the cause of the 2026-11-29 rec 1 non-close."""
import asyncio
import contextlib
import logging
import threading
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

pytestmark = pytest.mark.asyncio


class _Cap:
    def __init__(self):
        self.records = []
        self.h = logging.Handler(logging.DEBUG)
        self.h.emit = self.records.append

    @property
    def text(self):
        return "\n".join(r.getMessage() for r in self.records)


@pytest.fixture
def caplog():
    """Handler attached to the exact module loggers: other tests (logging dictConfig) can disable/redirect parents."""
    c = _Cap()
    lgs = [logging.getLogger(n) for n in (als.__name__, "capitalguard.application.services.lifecycle_service")]
    saved = [(lg.level, lg.disabled, lg.propagate) for lg in lgs]
    for lg in lgs:
        lg.setLevel(logging.DEBUG)
        lg.disabled = False
        lg.addHandler(c.h)
    yield c
    for lg, (lv, dis, pr) in zip(lgs, saved):
        lg.removeHandler(c.h)
        lg.setLevel(lv)
        lg.disabled = dis
        lg.propagate = pr


SECRET = "postgresql://u:HUNTER2@db.internal/x"
KEY = "ETHUSDT:Futures"


class _Life:
    def __init__(self):
        self.calls = []

    async def close_recommendation_async(self, **kw):
        self.calls.append((kw["rec_id"], kw["reason"], kw["exit_price"]))

    def __getattr__(self, n):
        async def f(*a, **k):
            return None
        return f


async def _setup(db_session, monkeypatch):
    @contextlib.contextmanager
    def sc():
        yield db_session
    monkeypatch.setattr(als, "session_scope", sc)
    monkeypatch.setattr(als, "independent_read_session", sc)  # reconcile reads use the independent session
    user = UserRepository(db_session).find_or_create(telegram_id=7703, first_name="A")
    rec = Recommendation(analyst_id=user.id, asset="ETHUSDT", side="LONG", entry=Decimal("1668"), stop_loss=Decimal("1650"),
                         targets=[{"price": "1673", "close_percent": 0}, {"price": "1678", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, market="Futures")
    db_session.add(rec)
    db_session.commit()
    repo = RecommendationRepository()
    closer = _Life()
    svc = AlertService(closer, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life = LifecycleService(repo=repo, notifier=MagicMock())
    life.alert_service = svc

    async def _quiet(*a, **k):
        return None

    async def _be_price(asset, market):
        return Decimal("1700")
    monkeypatch.setattr(life, "notify_reply", _quiet)
    monkeypatch.setattr(life, "notify_card_update", _quiet)
    monkeypatch.setattr(life, "_fetch_breakeven_price", _be_price)
    await svc.build_triggers_index()
    assert svc._bg_loop is None  # REAL scheduler, background loop NOT running
    return user, rec, svc, life, closer


async def _tick(svc, low, high):
    q = asyncio.Queue()
    q.put_nowait({"symbol": "ETHUSDT", "market": "Futures", "low": low, "high": high, "close": low})
    task = asyncio.ensure_future(svc._symbol_worker(KEY, q))
    await asyncio.wait_for(q.join(), 5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _stop(svc):
    return svc.active_triggers[KEY][0]["stop_loss"]


async def test_be_move_patches_index_when_scheduler_returns_false(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    assert _stop(svc) == Decimal("1650")
    await life.move_sl_to_breakeven_async(rec.id, db_session)  # must not raise
    assert Decimal(str(rec.stop_loss)) == Decimal("1668.834")
    assert svc._rebuild_missed is True and "NOT scheduled" in caplog.text
    assert _stop(svc) == Decimal("1668.834")  # patched in place, no loop needed
    await _tick(svc, "1667.71", "1668.2")
    assert closer.calls == [(rec.id, "SL_HIT", Decimal("1667.71"))]


async def test_manual_sl_edit_patches_index_when_scheduler_returns_false(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    await life.update_sl_for_user_async(rec.id, "7703", Decimal("1667"), db_session)
    assert Decimal(str(rec.stop_loss)) == Decimal("1667")
    assert _stop(svc) == Decimal("1667")
    await _tick(svc, "1666.9", "1667.5")
    assert closer.calls == [(rec.id, "SL_HIT", Decimal("1666.9"))]


async def test_scheduler_raising_does_not_fail_or_rollback_the_committed_edit(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    def boom():
        raise RuntimeError(SECRET)
    monkeypatch.setattr(svc, "schedule_rebuild_index", boom)
    await life.update_sl_for_user_async(rec.id, "7703", Decimal("1667"), db_session)  # no exception
    db_session.expire_all()
    assert Decimal(str(db_session.get(Recommendation, rec.id).stop_loss)) == Decimal("1667")
    assert _stop(svc) == Decimal("1667")
    assert "HUNTER2" not in caplog.text and "Traceback" not in caplog.text
    assert "Index rebuild scheduling failed after commit (RuntimeError)" in caplog.text


async def test_post_commit_notify_failure_is_committed_success_with_warning_for_sl_edits(db_session, monkeypatch, caplog):
    """rev2: a failing card update AFTER the commit must not read as a failed edit (BE and manual SL)."""
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    async def bad_notify(*a, **k):
        raise OSError("telegram down " + SECRET)
    monkeypatch.setattr(life, "notify_card_update", bad_notify)
    ent = await life.update_sl_for_user_async(rec.id, "7703", Decimal("1667"), db_session)  # no exception
    assert ent is not None and Decimal(str(rec.stop_loss)) == Decimal("1667")
    assert _stop(svc) == Decimal("1667")
    assert "Stop edit COMMITTED; channel card update failed (OSError)" in caplog.text
    assert "HUNTER2" not in caplog.text and "telegram down" not in caplog.text
    await life.move_sl_to_breakeven_async(rec.id, db_session)  # BE path, same semantics
    assert Decimal(str(rec.stop_loss)) == Decimal("1668.834") and _stop(svc) == Decimal("1668.834")


async def test_dispatch_return_value_and_unflagged_callers_keep_raising(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    async def bad_notify(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(life, "notify_card_update", bad_notify)
    assert await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True) is False
    good = life.notify_card_update
    monkeypatch.setattr(life, "notify_card_update", lambda *a, **k: _noop())
    assert await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True) is True
    monkeypatch.setattr(life, "notify_card_update", good)
    with pytest.raises(OSError):  # every other caller keeps the old contract
        await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True)


async def _noop():
    return None


async def test_commit_failure_still_rolls_back_and_raises_even_when_notify_is_nonfatal(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    rolled = []

    def bad_commit():
        raise RuntimeError("commit failed")
    monkeypatch.setattr(db_session, "commit", bad_commit)
    monkeypatch.setattr(db_session, "rollback", lambda: rolled.append(1))
    with pytest.raises(RuntimeError):
        await life._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True)
    assert rolled == [1] and _stop(svc) == Decimal("1650")  # nothing patched for an uncommitted edit


async def test_patch_from_another_thread_is_visible_and_rebuild_keeps_it(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    rec.stop_loss = Decimal("1667")
    db_session.commit()
    res = []
    t = threading.Thread(target=lambda: res.append(svc.apply_committed_stop("recommendation", rec.id, "1667")))
    t.start()
    t.join()
    assert res == [True] and _stop(svc) == Decimal("1667")
    await svc.build_triggers_index()  # the realigning rebuild reads the committed value
    assert _stop(svc) == Decimal("1667")


@pytest.mark.parametrize("bad", [None, "0", "-5", "NaN", "Infinity", "abc", object()])
async def test_patch_rejects_invalid_stops_and_leaves_index_untouched(db_session, monkeypatch, bad):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    assert svc.apply_committed_stop("recommendation", rec.id, bad) is False
    assert _stop(svc) == Decimal("1650")


async def test_patch_only_touches_the_matching_item(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    assert svc.apply_committed_stop("user_trade", rec.id, "1667") is False  # same id, different item type
    assert svc.apply_committed_stop("recommendation", rec.id + 999, "1667") is False
    assert _stop(svc) == Decimal("1650")


async def test_rebuild_retries_a_failed_db_read_then_succeeds(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    sleeps = []

    async def fake_sleep(d):
        sleeps.append(d)
    monkeypatch.setattr(als.asyncio, "sleep", fake_sleep)
    real = svc.repo.list_all_active_triggers_data
    calls = {"n": 0}

    def flaky(session):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError(SECRET)
        return real(session)
    monkeypatch.setattr(svc.repo, "list_all_active_triggers_data", flaky)
    rec.stop_loss = Decimal("1667")
    db_session.commit()
    assert await svc._rebuild_with_retry() is True
    assert calls["n"] == 2 and sleeps == [1.0]
    assert _stop(svc) == Decimal("1667")


async def test_rebuild_gives_up_after_bounded_retries_and_keeps_old_index(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    async def fake_sleep(d):
        return None
    monkeypatch.setattr(als.asyncio, "sleep", fake_sleep)
    calls = {"n": 0}

    def always(session):
        calls["n"] += 1
        raise ConnectionError(SECRET)
    monkeypatch.setattr(svc.repo, "list_all_active_triggers_data", always)
    assert await svc._rebuild_with_retry() is False
    assert calls["n"] == 3
    assert _stop(svc) == Decimal("1650")
    assert "HUNTER2" not in caplog.text and "Traceback" not in caplog.text


async def test_missed_rebuild_is_honoured_when_the_loop_starts(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    rec.stop_loss = Decimal("1667")
    db_session.commit()
    svc._rebuild_missed = True
    await svc._rebuild_if_missed()
    assert svc._rebuild_missed is False and _stop(svc) == Decimal("1667")
    await svc._rebuild_if_missed()  # idempotent when nothing was missed


async def test_schedule_rebuild_index_never_raises_when_the_hop_itself_raises(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    def bad_hop(factory, op):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(svc, "_schedule_on_background_loop", bad_hop)
    assert svc.schedule_rebuild_index() is False
    assert svc._rebuild_missed is True
    assert "HUNTER2" not in caplog.text and "schedule_rebuild_index failed (RuntimeError)" in caplog.text


# ---- rev2: a rebuild that read the DB before an edit committed must not overwrite the patched stop ----

def _hook_read(svc, monkeypatch, during_read):
    real = svc.repo.list_all_active_triggers_data

    def read(session):
        rows = [dict(r) for r in real(session)]  # rows as of read time (stale for the edit below)
        during_read()  # the edit commits + is patched while this rebuild is "in flight"
        return rows
    monkeypatch.setattr(svc.repo, "list_all_active_triggers_data", read)


async def test_stale_read_rebuild_does_not_overwrite_a_stop_patched_during_the_read(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    _hook_read(svc, monkeypatch, lambda: svc.apply_committed_stop("recommendation", rec.id, "1667"))
    assert await svc.build_triggers_index() is True
    assert _stop(svc) == Decimal("1667")  # rebuilt dict carries the later committed stop, not the stale 1650
    assert svc._recent_patches == {} and svc._inflight_reads == []


async def test_latest_committed_edit_wins_in_both_directions(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    def two_edits():
        svc.apply_committed_stop("recommendation", rec.id, "1667")  # up (towards entry)
        svc.apply_committed_stop("recommendation", rec.id, "1640")  # then down: a later edit may legitimately move either way
    _hook_read(svc, monkeypatch, two_edits)
    await svc.build_triggers_index()
    assert _stop(svc) == Decimal("1640")


async def test_edit_committed_before_the_read_started_is_not_reapplied(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    svc.apply_committed_stop("recommendation", rec.id, "1667")  # no rebuild in flight: nothing recorded
    assert svc._recent_patches == {}
    rec.stop_loss = Decimal("1655")  # DB later changed by something else before the next read begins
    db_session.commit()
    await svc.build_triggers_index()
    assert _stop(svc) == Decimal("1655")  # the DB read wins when it started after the edit


async def test_overlapping_inflight_rebuild_keeps_patches_it_still_needs(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    svc._inflight_reads.append(svc._patch_seq)  # a slower rebuild A has started reading
    _hook_read(svc, monkeypatch, lambda: svc.apply_committed_stop("recommendation", rec.id, "1667"))
    await svc.build_triggers_index()  # rebuild B finishes first
    assert ("recommendation", rec.id) in svc._recent_patches  # A has not applied yet, so the patch must survive
    svc._inflight_reads.clear()


async def test_rebuild_failure_after_stale_read_leaves_the_patch_in_place(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    def edit_then_fail():
        svc.apply_committed_stop("recommendation", rec.id, "1667")
        raise ConnectionError(SECRET)
    monkeypatch.setattr(svc.repo, "list_all_active_triggers_data", lambda s: edit_then_fail())
    assert await svc.build_triggers_index() is False
    assert _stop(svc) == Decimal("1667") and svc._inflight_reads == [] and svc._recent_patches == {}


async def test_rebuild_repoints_the_streamer_at_the_live_index(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    seen = []

    class S:
        def set_active_triggers_ref(self, d):
            seen.append(d)
    svc.streamer = S()
    await svc.build_triggers_index()
    assert seen and seen[-1] is svc.active_triggers


# ---- rev2 additions: user_trade lifecycle path, refresh failure, concurrent dict mutation ----

async def test_user_trade_breakeven_patches_only_the_user_trade_even_when_a_rec_shares_the_id(db_session, monkeypatch):
    from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
    user, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    t = UserTrade(user_id=user.id, asset="ETHUSDT", side="LONG", entry=Decimal("1668"), stop_loss=Decimal("1650"),
                  targets=[{"price": "1673", "close_percent": 50}, {"price": "1678", "close_percent": 50}],
                  status=UserTradeStatusEnum.ACTIVATED, public_ref="TRD-STOPIDX0000000000000001",
                  open_size_percent=Decimal("100"), source_type="MANUAL")
    db_session.add(t)
    db_session.commit()
    await svc.build_triggers_index()
    # force an id collision between a recommendation trigger and the trade trigger (separate tables, equal ids happen)
    svc.active_triggers[KEY].append({"id": t.id, "item_type": "recommendation", "asset": "ETHUSDT", "market": "Futures",
                                     "stop_loss": Decimal("1111")})

    async def _q(*a, **k):
        return None
    monkeypatch.setattr(life, "_notify_trade_event", _q)
    await life.move_user_trade_stop_to_breakeven_async("7703", t.id, db_session)
    by_type = {x["item_type"]: x for x in svc.active_triggers[KEY] if x["id"] == t.id}
    assert by_type["user_trade"]["stop_loss"] == Decimal("1668")
    assert by_type["recommendation"]["stop_loss"] == Decimal("1111")  # untouched: wrong item_type must not match
    assert svc._rebuild_missed is True  # scheduler ran for real with no loop


async def test_refresh_failure_after_commit_cannot_lose_the_committed_stop(db_session, monkeypatch, caplog):
    """The (type, id, stop) is snapshotted before commit; a failing refresh and an expired instance whose reload
    fails afterwards must not skip the patch, and must not turn the committed edit into a failure."""
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    rid = rec.id
    rec.stop_loss = Decimal("1667")  # the value "committed" by the stand-in session below
    db_session.commit()
    st = {"dead": False}

    class FakeRec:
        @property
        def __class__(self):  # isinstance(x, Recommendation) is True
            return Recommendation

        @property
        def id(self):
            if st["dead"]:
                raise RuntimeError("expired instance reload failed " + SECRET)
            return rid

        @property
        def stop_loss(self):
            if st["dead"]:
                raise RuntimeError("expired instance reload failed " + SECRET)
            return Decimal("1667")

    class Sess:
        def commit(self):
            st["dead"] = True

        def refresh(self, o):
            raise RuntimeError("refresh failed " + SECRET)

        def rollback(self):
            raise AssertionError("must not roll back a committed edit")
    monkeypatch.setattr(life.repo, "_to_entity", lambda o: None)
    assert await life._commit_and_dispatch(Sess(), FakeRec(), rebuild_alerts=True, post_commit_notify_nonfatal=True) is True
    assert _stop(svc) == Decimal("1667")
    assert "HUNTER2" not in caplog.text


async def test_patch_survives_concurrent_dict_and_list_mutation_from_another_thread(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    stop = threading.Event()

    def churn():
        i = 0
        while not stop.is_set():
            i += 1
            k = f"CH{i % 50}USDT:Futures"
            svc.active_triggers.setdefault(k, []).append({"id": 10_000 + i, "item_type": "recommendation"})
            svc.active_triggers.pop(f"CH{(i + 25) % 50}USDT:Futures", None)
            svc.active_triggers[KEY].append({"id": 20_000 + i, "item_type": "user_trade"})
            if len(svc.active_triggers[KEY]) > 40:
                del svc.active_triggers[KEY][1:20]
    t = threading.Thread(target=churn)
    t.start()
    try:
        results = [svc.apply_committed_stop("recommendation", rec.id, "1667") for _ in range(3000)]
    finally:
        stop.set()
        t.join()
    assert all(results)


async def test_patch_iterates_snapshots_deterministic_mutation_during_scan(db_session, monkeypatch):
    """A trigger whose .get() adds a new symbol to the live index mid-scan (what the loop thread can do): a live
    dict iteration would raise 'changed size during iteration' and silently lose the patch."""
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    class Hook(dict):
        def get(self, k, d=None):
            if not getattr(self, "fired", False):
                self.fired = True
                svc.active_triggers["NEWUSDT:Futures"] = []
            return dict.get(self, k, d)
    svc.active_triggers[KEY][0] = Hook(svc.active_triggers[KEY][0])
    svc.active_triggers["ZZZUSDT:Futures"] = []  # a later key, so a live iterator would step past the mutation
    assert svc.apply_committed_stop("recommendation", rec.id, "1667") is True
    assert Decimal(str(svc.active_triggers[KEY][0]["stop_loss"])) == Decimal("1667")


async def test_reapply_after_stale_read_matches_item_type(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    real = svc.repo.list_all_active_triggers_data

    def read(session):
        rows = [dict(r) for r in real(session)]
        rows.append({"id": rec.id, "item_type": "user_trade", "asset": "ETHUSDT", "market": "Futures", "stop_loss": Decimal("1111")})
        svc.apply_committed_stop("recommendation", rec.id, "1667")
        return rows
    monkeypatch.setattr(svc.repo, "list_all_active_triggers_data", read)
    await svc.build_triggers_index()
    got = {t["item_type"]: t["stop_loss"] for t in svc.active_triggers[KEY]}
    assert got["recommendation"] == Decimal("1667") and got["user_trade"] == Decimal("1111")


async def test_only_patches_made_after_the_read_started_are_reapplied(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    svc._inflight_reads.append(svc._patch_seq)  # slower rebuild A is reading
    svc.apply_committed_stop("recommendation", rec.id, "1667")  # patch #1 recorded for A
    rec.stop_loss = Decimal("1655")  # DB later changed by a writer that does not patch
    db_session.commit()
    await svc.build_triggers_index()  # B starts after patch #1, so its read already reflects the DB
    assert _stop(svc) == Decimal("1655")
    svc._inflight_reads.clear()
