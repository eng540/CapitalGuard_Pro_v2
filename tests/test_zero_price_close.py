"""A failed live-price fetch must never become a recorded close/partial price of 0."""
import asyncio
import types
from decimal import Decimal
from types import SimpleNamespace

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum
from capitalguard.interfaces.telegram import management_handlers as mh
from tests.test_financial_trading_reality_regression_matrix import _FakeRepo, _FakeSession


def _rec():
    return SimpleNamespace(id=1, public_ref="REC-1", status=RecommendationStatusEnum.ACTIVE, analyst_id=1,
                           open_size_percent=Decimal("100"), entry=Decimal("100"), side="LONG",
                           targets=[{"price": "110", "close_percent": 100}])


@pytest.mark.parametrize("bad", [Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_partial_close_service_refuses_invalid_price_without_mutation(bad):
    rec = _rec()
    service = LifecycleService(_FakeRepo(rec), SimpleNamespace())
    session = _FakeSession()

    async def no_sync(*a, **k):
        return None

    service._sync_tracked_trades_from_recommendation = no_sync
    with pytest.raises(ValueError, match="Exit price invalid."):
        asyncio.run(service.partial_close_async(1, None, Decimal("50"), bad, session, triggered_by="MANUAL"))
    assert rec.open_size_percent == Decimal("100")
    assert session.added == []


def test_partial_close_service_still_accepts_valid_price():
    rec = _rec()
    service = LifecycleService(_FakeRepo(rec), SimpleNamespace())
    session = _FakeSession()

    async def no_sync(*a, **k):
        return None

    async def no_notify(*a, **k):
        return None

    service._sync_tracked_trades_from_recommendation = no_sync
    service.notify_reply = no_notify

    async def commit(*a, **k):
        return None

    service._commit_and_dispatch = commit
    asyncio.run(service.partial_close_async(1, None, Decimal("50"), Decimal("110"), session, triggered_by="MANUAL"))
    assert rec.open_size_percent == Decimal("50")


def _sender(q):
    async def send_message(chat_id=None, text=None, **k):
        q.answers.append((text, False))  # the outcome is now a normal bot message, not a second callback answer
    return send_message


class _Q:
    def __init__(self):
        self.answers = []
        self.data = None
        self.message = SimpleNamespace(chat_id=1, message_id=2)

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


def _handler_ctx(price, calls):
    rec = SimpleNamespace(asset="BTC", market="Futures")

    class Life:
        repo = SimpleNamespace(get=lambda s, i: rec)

        async def close_recommendation_async(self, *a, **k):
            calls.append(("close", a))

        async def partial_close_async(self, *a, **k):
            calls.append(("partial", a))

    class Price:
        async def get_cached_price(self, *a, **k):
            return price

    return Life(), Price()


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [None, 0, 0.0])
async def test_close_market_handler_refuses_when_no_live_price(monkeypatch, price):
    calls = []
    life, pr = _handler_ctx(price, calls)
    monkeypatch.setattr(mh, "get_service", lambda c, name, *a, **k: life if name == "lifecycle_service" else pr)
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    q = _Q()
    upd = SimpleNamespace(callback_query=q)
    cb = TypedCallback("rec", mh.ManagementAction.CLOSE_MARKET.value, ["1"])
    await _unwrap(mh.PortfolioController.handle_immediate_action)(upd, SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=_sender(q))), None,
                                                                SimpleNamespace(id=1, telegram_user_id=1), cb)
    assert calls == []
    assert q.answers and "السعر الحي الموثّق غير متاح الآن؛ لم يُنفَّذ الإجراء. لم يتغيّر شيء." in q.answers[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [None, 0, 0.0])
async def test_partial_close_fixed_handler_refuses_when_no_live_price(monkeypatch, price):
    calls = []
    life, pr = _handler_ctx(price, calls)
    monkeypatch.setattr(mh, "get_service", lambda c, name, *a, **k: life if name == "lifecycle_service" else pr)
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    q = _Q()
    upd = SimpleNamespace(callback_query=q)
    cb = TypedCallback("rec", "pc", ["1", "25"])
    await _unwrap(mh.PortfolioController.handle_partial_close_fixed)(upd, SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=_sender(q))), None,
                                                                    SimpleNamespace(id=1, telegram_user_id=1), cb)
    assert calls == []
    assert any("السعر الحي الموثّق غير متاح الآن؛ لم يُنفَّذ الإجراء. لم يتغيّر شيء." in (a[0] or "") for a in q.answers)


def _unwrap(f):
    import inspect
    return inspect.unwrap(f)


# ---- ORM rows (SQLite session) and real PostgreSQL ----
import os
from unittest.mock import AsyncMock

from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository


async def _partial_zero_on(session, tg_id, ref):
    user = UserRepository(session).find_or_create(telegram_id=tg_id, user_type=UserType.ANALYST, first_name="Z")
    rec = Recommendation(public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                         stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}],
                         status=RecommendationStatusEnum.ACTIVE, open_size_percent=Decimal("100"))
    session.add(rec)
    session.commit()
    life = LifecycleService(RecommendationRepository(), notifier=None)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life.notify_reply = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    with pytest.raises(ValueError, match="Exit price invalid."):
        await life.partial_close_async(rec.id, str(tg_id), Decimal("50"), Decimal("0"), session, "MANUAL")
    session.expire_all()
    fresh = session.get(Recommendation, rec.id)
    assert fresh.open_size_percent == Decimal("100.00")
    assert session.query(RecommendationEvent).filter(RecommendationEvent.recommendation_id == rec.id,
                                                     RecommendationEvent.event_type == "PARTIAL").count() == 0
    life.notify_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_orm_partial_close_zero_price_refused_without_mutation(db_session):
    await _partial_zero_on(db_session, 77101, "REC-77101/1")


_PGURL = os.environ.get("CG_TEST_PG_URL", "")


@pytest.mark.asyncio
async def test_pg_partial_close_zero_price_refused_without_mutation():
    from tests.test_pg_migrations_roundtrip import _parse, _is_local
    name, host = _parse(_PGURL)
    if not (_PGURL.startswith("postgresql") and name.startswith("cg_test") and _is_local(host)):
        pytest.skip("needs local cg_test* PostgreSQL")
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    import capitalguard.infrastructure.db.models  # noqa: F401
    from capitalguard.infrastructure.db.models.base import Base
    eng = create_engine(_PGURL)
    with eng.connect() as c:
        actual = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    if actual != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        eng.dispose()
        pytest.skip("cluster id mismatch")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("TRUNCATE users, scoped_identity_counters CASCADE"))
    session = sessionmaker(bind=eng, expire_on_commit=False)()
    try:
        await _partial_zero_on(session, 77102, "REC-77102/1")
    finally:
        session.close()
        eng.dispose()


# ---- AUTO path: process_tp_hit_event with a bad stored target price ----
import contextlib

from capitalguard.application.services import lifecycle_service as ls_mod


def _scope_for(session):
    @contextlib.contextmanager
    def scope():
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise

    return scope


async def _auto_probe(session, tg_id, ref, monkeypatch, with_outbox, target_price):
    user = UserRepository(session).find_or_create(telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(public_ref=ref, analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                         stop_loss=Decimal("95"), targets=[{"price": target_price, "close_percent": 50}, {"price": "120", "close_percent": 50}],
                         status=RecommendationStatusEnum.ACTIVE, open_size_percent=Decimal("100"))
    session.add(rec)
    session.commit()
    rec_id = rec.id
    sent = []
    outbox = SimpleNamespace(enqueue_operation=lambda *a, **k: sent.append(("outbox", a[3], k.get("payload")))) if with_outbox else None
    life = LifecycleService(RecommendationRepository(), notifier=None, outbox_service=outbox) if outbox else \
        LifecycleService(RecommendationRepository(), notifier=None)
    life._sync_tracked_trades_from_recommendation = AsyncMock()
    life._commit_and_dispatch = AsyncMock()
    life._send_reply = AsyncMock(side_effect=lambda *a, **k: sent.append(("direct", a)))
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(session))
    err = None
    try:
        await life.process_tp_hit_event(rec_id, 1, Decimal(str(target_price)))
    except Exception as e:  # noqa: BLE001
        err = e
    session.expire_all()
    fresh = session.get(Recommendation, rec_id)
    events = [e.event_type for e in session.query(RecommendationEvent).filter(RecommendationEvent.recommendation_id == rec_id)]
    return err, str(fresh.open_size_percent), events, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("with_outbox", [True, False])
async def test_auto_tp_hit_with_bad_stored_target_price_is_fully_rolled_back(pg_session, monkeypatch, with_outbox):
    err, size, events, sent = await _auto_probe(pg_session, 77200 + with_outbox, f"REC-7720{int(with_outbox)}/1", monkeypatch, with_outbox, "0")
    print("PROBE", with_outbox, type(err).__name__, size, events, sent)
    assert isinstance(err, ValueError)
    assert Decimal(size) == Decimal("100")
    assert "TP1_HIT" not in events
    assert sent == []


@pytest.mark.asyncio
async def test_auto_tp_hit_with_valid_target_unchanged(pg_session, monkeypatch):
    err, size, events, sent = await _auto_probe(pg_session, 77210, "REC-77210/1", monkeypatch, False, "110")
    assert err is None
    assert Decimal(size) == Decimal("50")
    assert events.count("TP1_HIT") == 1 and events.count("PARTIAL") == 1


@pytest.fixture
def pg_session():
    from tests.test_pg_migrations_roundtrip import _parse, _is_local
    name, host = _parse(_PGURL)
    if not (_PGURL.startswith("postgresql") and name.startswith("cg_test") and _is_local(host)):
        pytest.skip("needs local cg_test* PostgreSQL")
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    import capitalguard.infrastructure.db.models  # noqa: F401
    from capitalguard.infrastructure.db.models.base import Base
    eng = create_engine(_PGURL)
    with eng.connect() as c:
        actual = str(c.execute(text("select system_identifier from pg_control_system()")).scalar())
    if actual != os.environ.get("CG_TEST_PG_CLUSTER_ID", ""):
        eng.dispose()
        pytest.skip("cluster id mismatch")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("TRUNCATE users, scoped_identity_counters CASCADE"))
    session = sessionmaker(bind=eng, expire_on_commit=False)()
    yield session
    session.close()
    eng.dispose()


def test_partial_close_none_price_is_exact_valueerror_before_mutation():
    rec = _rec()
    service = LifecycleService(_FakeRepo(rec), SimpleNamespace())
    session = _FakeSession()
    with pytest.raises(ValueError) as ei:
        asyncio.run(service.partial_close_async(1, None, Decimal("50"), None, session, triggered_by="MANUAL"))
    assert ei.value.args == ("Exit price invalid.",)
    assert rec.open_size_percent == Decimal("100") and session.added == []


@pytest.mark.asyncio
async def test_alert_tp_hit_bad_trigger_price_raises_before_session_scope(monkeypatch):
    """Trigger prices are refused before any session is opened, so nothing can commit."""
    opened = []
    monkeypatch.setattr(ls_mod, "session_scope", lambda: opened.append(1) or (_ for _ in ()).throw(AssertionError("opened")))
    life = LifecycleService(_FakeRepo(_rec()), SimpleNamespace())
    for bad in (Decimal("0"), Decimal("-5"), Decimal("NaN"), None):
        with pytest.raises(ValueError, match="Exit price invalid."):
            await life.process_tp_hit_event(1, 1, bad)
    assert opened == []
