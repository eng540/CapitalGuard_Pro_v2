"""Protective-SL path on real DB rows: engine worker -> dispatcher -> REAL LifecycleService -> persisted stop."""
import asyncio
import contextlib
import logging
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as als
from capitalguard.application.services import lifecycle_service as lcs
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.domain.entities import OrderType, RecommendationStatus
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


import os

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

_PG = os.environ.get("CG_TEST_PG_URL", "")


@pytest.fixture(scope="module")
def _pg_engine():
    """Real PostgreSQL (disposable cg_test* cluster only; identity checked before any TRUNCATE)."""
    from tests.test_pg_migrations_roundtrip import _parse, _is_local
    from capitalguard.infrastructure.db.models.base import Base
    import capitalguard.infrastructure.db.models  # noqa: F401

    name, host = _parse(_PG)
    if not (_PG.startswith("postgresql") and name.startswith("cg_test") and _is_local(host)):
        pytest.skip("set CG_TEST_PG_URL to a local cg_test* PostgreSQL database")
    eng = create_engine(_PG, pool_size=5)
    with eng.connect() as c:
        actual = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    if actual != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID does not match the disposable cluster (refusing to TRUNCATE)")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def db_session(request):
    """Every test here runs on SQLite and, when configured, on real PostgreSQL (row locks, real commits)."""
    if request.param == "sqlite":
        eng = request.getfixturevalue("db_engine")
        conn = eng.connect()
        tx = conn.begin()
        sess = sessionmaker(bind=conn)()
        yield sess
        sess.close()
        if tx.is_active:
            tx.rollback()
        conn.close()
        return
    eng = request.getfixturevalue("_pg_engine")
    with eng.begin() as c:
        c.execute(text("TRUNCATE users CASCADE"))
    sess = sessionmaker(bind=eng, expire_on_commit=False)()
    yield sess
    sess.close()


def _mk(db_session, user, side="LONG", entry="100", stop="95", mode="TRAILING", status=RecommendationStatus.ACTIVE,
        active=True, asset="BTCUSDT", **kw):
    rec = Recommendation(
        analyst_id=user.id, asset=asset, side=side, entry=Decimal(entry), stop_loss=Decimal(stop),
        targets=[{"price": "200" if side == "LONG" else "10", "close_percent": 100}], status=status,
        order_type=OrderType.MARKET, profit_stop_mode=mode, profit_stop_trailing_value=Decimal("5"),
        profit_stop_active=active, **kw)
    db_session.add(rec)
    db_session.commit()
    return rec


def _life():
    life = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    return life


@pytest.fixture
def env(db_session, monkeypatch):
    @contextlib.contextmanager
    def sc():
        yield db_session

    monkeypatch.setattr(als, "session_scope", sc)
    monkeypatch.setattr(lcs, "session_scope", sc)
    user = UserRepository(db_session).find_or_create(telegram_id=8821, first_name="An")
    return user


def _worker_run(db_session, ticks, key="BTCUSDT:Futures"):
    """Real AlertService + real LifecycleService; returns (svc, life, dispatched_rec_ids)."""
    repo = RecommendationRepository()
    life = _life()
    svc = AlertService(life, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    svc._triggers_lock = asyncio.Lock()
    svc._workers_lock = asyncio.Lock()
    life.alert_service = svc
    svc.schedule_rebuild_index = lambda: True
    reached = []
    orig = life.update_protective_sl_async

    async def spy(*a, **k):
        if a:  # the service's own session_scope re-entry, not the dispatcher call
            return await orig(*a, **k)
        reached.append(("call", k.get("rec_id"), k.get("new_sl")))
        try:
            r = await orig(*a, **k)
            reached.append(("ok", k.get("rec_id")))
            return r
        except Exception as e:
            reached.append(("rejected", type(e).__name__, str(e)))
            raise

    life.update_protective_sl_async = spy
    asyncio.run(svc.build_triggers_index())

    async def go():
        q = asyncio.Queue()
        for t in ticks:
            q.put_nowait(t)
        task = asyncio.ensure_future(svc._symbol_worker(key, q))
        await asyncio.wait_for(q.join(), 10)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    return svc, life, reached


def _tick(high, low, close):
    return {"symbol": "BTCUSDT", "market": "Futures", "low": str(low), "high": str(high), "close": str(close)}


def test_long_trailing_profit_stop_is_persisted_through_worker_and_real_lifecycle(db_session, env):
    rec = _mk(db_session, env)
    _, _, reached = _worker_run(db_session, [_tick(120, 118, 119)])
    assert ("ok", rec.id) in reached, reached
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("114")  # above entry 100: a profit stop, persisted
    ev = db_session.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="SL_UPDATED").all()
    assert len(ev) == 1 and ev[0].event_data["mode"] == "TRAILING"


def test_short_trailing_profit_stop_is_persisted(db_session, env):
    rec = _mk(db_session, env, side="SHORT", stop="105")
    _, _, reached = _worker_run(db_session, [_tick(82, 80, 81)])
    assert ("ok", rec.id) in reached, reached
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("84")  # below entry 100


def test_policy_continues_after_the_first_profit_move_and_repeated_ticks_do_not_loosen(db_session, env):
    rec = _mk(db_session, env)
    _, _, reached = _worker_run(db_session, [_tick(120, 118, 119), _tick(130, 125, 128), _tick(121, 120, 120)])
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("123.5")  # second tick tightened past entry; third (lower) did not loosen
    # engine dict is stale in this harness (index not rebuilt), so the lower third tick still emits a candidate
    # (114.95 vs stale 95); the DB-side monotonic guard is what rejects it.
    assert [r[0] for r in reached if r[0] != "call"] == ["ok", "ok", "rejected"], reached
    assert reached[-1][2] == "Invalid protective SL: must tighten the current stop."


def test_break_even_moves_stop_to_entry_plus_configured_buffer_then_trailing_may_tighten(db_session, env):
    rec = _mk(db_session, env, mode="BREAK_EVEN", break_even_after_profit_pct=Decimal("5"), break_even_buffer=Decimal("0.5"))
    _, _, reached = _worker_run(db_session, [_tick(106, 104, 105)])
    assert ("ok", rec.id) in reached, reached
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("100.5")  # owner-configured buffer unchanged
    ev = db_session.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="SL_UPDATED").one()
    assert ev.event_data["mode"] == "BREAK_EVEN"


def test_stale_engine_dict_cannot_loosen_a_tighter_manual_db_stop(db_session, env):
    rec = _mk(db_session, env)
    svc, life, _ = _worker_run(db_session, [])  # builds index with stop 95
    rec.stop_loss = Decimal("118")  # manual DB tightening after the index was built
    db_session.commit()
    with pytest.raises(ValueError) as ei:
        asyncio.run(life.update_protective_sl_async(rec.id, str(env.telegram_user_id), Decimal("114"), "TRAILING", db_session))
    assert str(ei.value) == "Invalid protective SL: must tighten the current stop."
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("118")
    assert db_session.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="SL_UPDATED").count() == 0


def _expect(life, db_session, rec, user_id, new_sl, msg):
    with pytest.raises(ValueError) as ei:
        asyncio.run(life.update_protective_sl_async(rec.id, user_id, new_sl, "TRAILING", db_session))
    assert str(ei.value) == msg
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal(rec.stop_loss)


def test_rejections_ownership_status_inactive_and_non_finite(db_session, env):
    other = UserRepository(db_session).find_or_create(telegram_id=9932, first_name="Bo")
    life = _life()
    rec = _mk(db_session, env)
    uid = str(env.telegram_user_id)
    before = rec.stop_loss
    cases = [
        (str(other.telegram_user_id), Decimal("114"), "Access Denied"),
        (None, Decimal("114"), "Access Denied"),
        ("not-a-number", Decimal("114"), "Access Denied"),
        (uid, Decimal("NaN"), "Invalid protective SL: price must be positive and finite."),
        (uid, Decimal("Infinity"), "Invalid protective SL: price must be positive and finite."),
        (uid, Decimal("0"), "Invalid protective SL: price must be positive and finite."),
        (uid, Decimal("-3"), "Invalid protective SL: price must be positive and finite."),
        (uid, Decimal("95"), "Invalid protective SL: must tighten the current stop."),
        (uid, Decimal("90"), "Invalid protective SL: must tighten the current stop."),
    ]
    for u, sl, msg in cases:
        with pytest.raises(ValueError) as ei:
            asyncio.run(life.update_protective_sl_async(rec.id, u, sl, "TRAILING", db_session))
        assert str(ei.value) == msg, (u, sl)
    for status in (RecommendationStatus.PENDING, RecommendationStatus.CLOSED):
        r2 = _mk(db_session, env, status=status)
        with pytest.raises(ValueError) as ei:
            asyncio.run(life.update_protective_sl_async(r2.id, uid, Decimal("114"), "TRAILING", db_session))
        assert str(ei.value) == "Invalid protective SL: recommendation is not active."
    r3 = _mk(db_session, env, active=False)
    with pytest.raises(ValueError) as ei:
        asyncio.run(life.update_protective_sl_async(r3.id, uid, Decimal("114"), "TRAILING", db_session))
    assert str(ei.value) == "Invalid protective SL: no active profit stop."
    r4 = _mk(db_session, env, mode="NONE")
    with pytest.raises(ValueError):
        asyncio.run(life.update_protective_sl_async(r4.id, uid, Decimal("114"), "TRAILING", db_session))
    with pytest.raises(ValueError) as ei:
        asyncio.run(life.update_protective_sl_async(999999, uid, Decimal("114"), "TRAILING", db_session))
    assert str(ei.value) == "Not found"
    db_session.refresh(rec)
    assert rec.stop_loss == before
    assert db_session.query(RecommendationEvent).filter_by(event_type="SL_UPDATED").count() == 0


def test_short_must_tighten_downwards_and_loosening_is_rejected(db_session, env):
    rec = _mk(db_session, env, side="SHORT", stop="105")
    life = _life()
    uid = str(env.telegram_user_id)
    with pytest.raises(ValueError):
        asyncio.run(life.update_protective_sl_async(rec.id, uid, Decimal("106"), "TRAILING", db_session))
    asyncio.run(life.update_protective_sl_async(rec.id, uid, Decimal("99"), "TRAILING", db_session))  # below entry: profit stop
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("99")
    with pytest.raises(ValueError):
        asyncio.run(life.update_protective_sl_async(rec.id, uid, Decimal("99.5"), "TRAILING", db_session))


def test_manual_update_still_uses_the_initial_sl_rule(db_session, env):
    rec = _mk(db_session, env)
    with pytest.raises(ValueError) as ei:
        asyncio.run(_life().update_sl_for_user_async(rec.id, str(env.telegram_user_id), Decimal("114"), db_session))
    assert str(ei.value) == "Invalid SL: LONG SL must be < Entry."
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("95")


def test_rejected_dispatch_logs_type_only(db_session, env):
    rec = _mk(db_session, env)
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = H(level=logging.DEBUG)
    als.log.addHandler(h)
    old = (als.log.level, als.log.disabled)
    als.log.setLevel(logging.DEBUG)
    als.log.disabled = False
    # a stored DB stop already tighter than the engine's candidate: dispatch is rejected
    repo = RecommendationRepository()
    svc, life, _ = _worker_run(db_session, [])
    rec.stop_loss = Decimal("118")
    db_session.commit()
    from capitalguard.application.strategy.engine import MoveSLAction
    try:
        asyncio.run(svc._dispatch_actions([MoveSLAction(rec_id=rec.id, new_sl=Decimal("114"), metadata={"mode": "TRAILING"})],
                                          [{"item_type": "recommendation", "id": rec.id, "user_id": str(env.telegram_user_id)}]))
    finally:
        als.log.removeHandler(h)
        als.log.setLevel(old[0])
        als.log.disabled = old[1]
    msgs = " ".join(r.getMessage() for r in records)
    assert "ValueError" in msgs and "tighten" not in msgs
    db_session.refresh(rec)
    assert rec.stop_loss == Decimal("118")


def test_both_trigger_builders_carry_break_even_fields_for_recommendations(db_session, env):
    rec = _mk(db_session, env, mode="BREAK_EVEN", break_even_after_profit_pct=Decimal("5"), break_even_buffer=Decimal("0.5"))
    plain = _mk(db_session, env, asset="ETHUSDT")  # no BE config: pct must stay None, buffer 0
    repo = RecommendationRepository()
    life = _life()
    svc = AlertService(life, MagicMock(), repo, StrategyEngine(lifecycle_service=None))
    by_repo = {t["id"]: t for t in repo.list_all_active_triggers_data(db_session) if t["item_type"] == "recommendation"}
    by_svc = {rid: svc.build_trigger_data_from_orm(db_session.get(Recommendation, rid)) for rid in (rec.id, plain.id)}
    for src in (by_repo, by_svc):
        assert src[rec.id]["break_even_after_profit_pct"] == Decimal("5")
        assert src[rec.id]["break_even_buffer"] == Decimal("0.5")
        assert src[plain.id]["break_even_after_profit_pct"] is None
        assert src[plain.id]["break_even_buffer"] == Decimal("0")
