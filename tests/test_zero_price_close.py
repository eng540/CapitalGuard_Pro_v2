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
                           open_size_percent=Decimal("100"), entry=Decimal("100"), side="LONG")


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
    await _unwrap(mh.PortfolioController.handle_immediate_action)(upd, SimpleNamespace(user_data={}, bot=None), None,
                                                                SimpleNamespace(id=1, telegram_user_id=1), cb)
    assert calls == []
    assert q.answers and "Trusted market price is unavailable" in q.answers[-1][0]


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
    await _unwrap(mh.PortfolioController.handle_partial_close_fixed)(upd, SimpleNamespace(user_data={}, bot=None), None,
                                                                    SimpleNamespace(id=1, telegram_user_id=1), cb)
    assert calls == []
    assert any("Trusted market price is unavailable" in (a[0] or "") for a in q.answers)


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
