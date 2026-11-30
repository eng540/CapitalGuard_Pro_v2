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


async def test_post_commit_notify_failure_keeps_edit_and_index(db_session, monkeypatch):
    """Existing semantic, unchanged: a failing card notification after commit still surfaces to the caller.
    The committed stop and the index must already be correct by then (the error does not mean the edit failed)."""
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)

    async def bad_notify(*a, **k):
        raise OSError("telegram down")
    monkeypatch.setattr(life, "notify_card_update", bad_notify)
    with pytest.raises(OSError):
        await life.update_sl_for_user_async(rec.id, "7703", Decimal("1667"), db_session)
    # (the test session is a rolled-back fixture transaction, so the DB row is not re-read here; the point is that the
    # index was already patched before the notification step raised)
    assert _stop(svc) == Decimal("1667")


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
