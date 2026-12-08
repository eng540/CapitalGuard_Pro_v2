"""M2c (Smart Forwarding): the arrival price is captured once at the post time and never changes (vision v4.1, M2)."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.infrastructure.db.models.recommendation import ArrivalPriceImmutableError
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

AT = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)


def _create(s, tid, **extra):
    analyst, _ = _analyst(s, tid)

    async def go():
        return await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, **extra), original_text="fwd",
            db_session=s, status_to_set="WATCHLIST", original_published_at=None, channel_info=None)

    assert asyncio.run(go()).get("success") is True
    return s.query(UserTrade).one()


def test_creation_stores_the_captured_arrival(registry):
    s = registry()
    t = _create(s, 880801, arrival={"price": "61234.5", "source": "POST_TIME_CANDLE", "at": AT})
    assert (t.arrival_price, t.arrival_source) == (Decimal("61234.5"), "POST_TIME_CANDLE")
    assert t.arrival_at is not None


@pytest.mark.parametrize("n,arrival", [(1, None), (2, {}), (3, {"price": None}), (4, {"price": "abc"}), (5, {"price": "0"}), (6, {"price": "-5"}), (7, {"price": "NaN"}),
    (8, {"price": "1E+30", "source": "POST_TIME_CANDLE", "at": AT}), (9, {"price": "1e-9", "source": "POST_TIME_CANDLE", "at": AT}),
    (10, {"price": "100", "source": "POST_TIME_CANDLE", "at": "2026-12-07T09:00:00Z"}), (11, {"price": "100", "source": "POST_TIME_CANDLE", "at": 1765098000}),
    (12, {"price": "100", "source": "POST_TIME_CANDLE", "at": datetime(2026, 12, 7, 9, 0)}), (13, {"price": "100", "source": "", "at": AT}),
    (14, {"price": "100", "at": AT}), (15, {"price": "100", "source": "POST_TIME_CANDLE"})])
def test_no_or_unusable_arrival_is_not_stored_and_never_computed(registry, n, arrival):
    s = registry()
    t = _create(s, 880810 + n, **({} if arrival is None else {"arrival": arrival}))
    assert t.arrival_price is None and t.arrival_source is None and t.arrival_at is None


@pytest.mark.parametrize("field,value", [("arrival_price", Decimal("1")), ("arrival_source", "OTHER"), ("arrival_at", datetime(2020, 1, 1, tzinfo=timezone.utc))])
def test_arrival_cannot_change_once_set(registry, field, value):
    s = registry()
    t = _create(s, 880820, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT})
    s.commit()
    with pytest.raises(ArrivalPriceImmutableError):
        setattr(t, field, value)
    s.rollback()
    assert s.query(UserTrade).one().arrival_price == Decimal("100.00000000")


def test_other_columns_still_update_and_a_null_arrival_can_be_set_once(registry):
    s = registry()
    t = _create(s, 880830)
    t.stop_loss = Decimal("58000")
    t.arrival_price = Decimal("60500")  # first write on a row that had none
    s.flush()
    t.stop_loss = Decimal("57000")  # unrelated update after arrival is set
    s.flush()
    assert s.query(UserTrade).one().arrival_price == Decimal("60500.00000000")


def test_migration_is_three_nullable_columns_on_the_single_head():
    root = Path("alembic/versions")
    text = (root / "20261208b_add_user_trade_arrival.py").read_text()
    assert 'down_revision = "20261208a_add_user_trade_market_assumed"' in text
    assert text.count("add_column(") == 3 and text.count("nullable=True") == 3
    assert "server_default" not in text and "execute(" not in text
    kids = [p for p in root.glob("*.py") if 'down_revision = "20261208a_add_user_trade_market_assumed"' in p.read_text()]
    assert len(kids) == 1


@pytest.mark.parametrize("field,value", [("arrival_price", Decimal("999")), ("arrival_source", "OTHER"), ("arrival_at", datetime(2020, 1, 1, tzinfo=timezone.utc))])
def test_arrival_cannot_change_on_an_expired_instance(registry, field, value):
    """Waffar's bypass: after session.expire() the old value is not loaded, so a history-only check let 100 become 999."""
    s = registry()
    t = _create(s, 880840, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT})
    s.commit()
    s.expire(t)
    with pytest.raises(ArrivalPriceImmutableError):
        setattr(t, field, value)
    s.rollback()
    assert s.query(UserTrade).one().arrival_price == Decimal("100.00000000")


def test_setting_the_same_arrival_again_is_allowed(registry):
    s = registry()
    t = _create(s, 880841, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT})
    s.commit()
    s.expire(t)
    t.arrival_price = Decimal("100")
    s.flush()


def test_a_bad_arrival_never_kills_the_trade(registry):
    s = registry()
    t = _create(s, 880842, arrival={"price": "1E+30", "source": "x", "at": "bad"})
    s.commit()
    assert t.id and t.arrival_price is None


def test_bounds_edges_are_stored(registry):
    s = registry()
    t = _create(s, 880843, arrival={"price": "0.00000001", "source": "POST_TIME_CANDLE", "at": AT})
    s.commit()
    assert t.arrival_price == Decimal("0.00000001")


# ---- M2e: the capture ----
import time
from types import SimpleNamespace

from capitalguard.application.services import creation_service as cs
from capitalguard.application.services.market_entry import capture_arrival

POST = datetime(2026, 12, 7, 9, 0, 30, tzinfo=timezone.utc)


def _create_at(s, tid, published, **extra):
    analyst, _ = _analyst(s, tid)

    async def go():
        return await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, **extra), original_text="fwd",
            db_session=s, status_to_set="WATCHLIST", original_published_at=published, channel_info=None)

    assert asyncio.run(go()).get("success") is True
    return s.query(UserTrade).one()


def _create_commit_wait(s, tid, published, commit=True, **extra):
    """Create, optionally commit, then let the background capture task finish (all inside one loop)."""
    analyst, _ = _analyst(s, tid)
    seen = {}

    async def go():
        out = await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, **extra), original_text="fwd",
            db_session=s, status_to_set="WATCHLIST", original_published_at=published, channel_info=None)
        assert out.get("success") is True
        seen["before_commit_tasks"] = len(cs._ARRIVAL_TASKS)
        if commit:
            s.commit()
        else:
            s.rollback()
        seen["after_commit_tasks"] = len(cs._ARRIVAL_TASKS)
        if cs._ARRIVAL_TASKS:
            await asyncio.gather(*list(cs._ARRIVAL_TASKS))

    asyncio.run(go())
    return seen


@pytest.fixture
def writer(registry, monkeypatch):
    """The background task writes through its own session; the test points that at the test database."""
    from contextlib import contextmanager
    import capitalguard.infrastructure.db.uow as uow

    @contextmanager
    def own():
        s2 = registry()
        try:
            yield s2
            s2.commit()
        finally:
            pass

    monkeypatch.setattr(uow, "independent_write_session", own)


def test_creation_captures_the_arrival_after_the_commit_not_before(registry, monkeypatch, writer):
    calls = []

    async def fake(asset, market, post_time):
        calls.append((asset, market, post_time))
        return {"price": "61000.5", "source": "POST_TIME_CANDLE", "at": post_time}

    monkeypatch.setattr(cs, "_capture_arrival", fake)
    s = registry()
    seen = _create_commit_wait(s, 880901, POST, market="Spot")
    assert seen == {"before_commit_tasks": 0, "after_commit_tasks": 1}  # nothing is scheduled until the commit
    assert calls == [("BTCUSDT", "Spot", POST)]  # the item's own market and the ORIGINAL post time
    t = s.query(UserTrade).one()
    s.refresh(t)
    assert (t.arrival_price, t.arrival_source) == (Decimal("61000.5"), "POST_TIME_CANDLE")


def test_a_rolled_back_trade_captures_nothing(registry, monkeypatch, writer):
    async def boom(*a, **k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(cs, "_capture_arrival", boom)
    seen = _create_commit_wait(registry(), 880905, POST, commit=False)
    assert seen["after_commit_tasks"] == 0


def test_store_arrival_once_never_overwrites(registry):
    s = registry()
    t = _create(s, 880906, arrival={"price": "100", "source": "POST_TIME_CANDLE", "at": AT})
    s.commit()
    first = cs._store_arrival_once(s, t.id, {"arrival_price": Decimal("999"), "arrival_source": "X", "arrival_at": AT}, "Futures")
    s.commit()
    s.expire_all()
    assert first == 0 and s.query(UserTrade).one().arrival_price == Decimal("100.00000000")
    t2 = _create_for_null(s)
    assert cs._store_arrival_once(s, t2.id, {"arrival_price": Decimal("7"), "arrival_source": "X", "arrival_at": AT}, "Futures") == 1


def _create_for_null(s):
    t = UserTrade(user_id=s.query(UserTrade).one().user_id, asset="ETHUSDT", side="LONG", entry=Decimal("1"), stop_loss=Decimal("0.5"),
                  targets=[{"price": "2", "close_percent": 100.0}])
    s.add(t)
    s.commit()
    return t


def test_a_caller_supplied_arrival_is_kept_and_nothing_is_fetched(registry, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("must not fetch")

    monkeypatch.setattr(cs, "_capture_arrival", boom)
    t = _create_at(registry(), 880902, POST, arrival={"price": "5", "source": "X", "at": AT})
    assert t.arrival_price == Decimal("5") and not cs._ARRIVAL_TASKS


def test_no_post_time_means_no_arrival_and_no_fetch_that_matters(registry):
    t = _create_at(registry(), 880903, None)
    assert t.arrival_price is None


def test_a_failed_capture_never_blocks_the_trade(registry, monkeypatch):
    async def none(*a, **k):
        return None

    monkeypatch.setattr(cs, "_capture_arrival", none)
    t = _create_at(registry(), 880904, POST)
    assert t.id and t.arrival_price is None


class _Prov:
    def __init__(self, candles=None, exc=None, delay=0.0):
        self.candles, self.exc, self.delay, self.kw = candles or [], exc, delay, None

    def fetch_with_coverage(self, **kw):
        self.kw = kw
        time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.candles, "ep", None


def _c(minutes, seconds, o):
    return SimpleNamespace(open_time=datetime(2026, 12, 7, 9, minutes, seconds, tzinfo=timezone.utc), open=o)


def test_capture_takes_the_decision_candle_open_on_the_items_market():
    p = _Prov([_c(0, 0, "1"), _c(1, 0, "60000"), _c(2, 0, "60100")])
    out = asyncio.run(capture_arrival("btcusdt", "Spot", POST, provider=p))
    assert out == {"price": "60000", "source": "POST_TIME_CANDLE", "at": POST}
    assert p.kw["market"] == "SPOT" and p.kw["asset"] == "BTCUSDT" and p.kw["interval"] == "1m"
    p2 = _Prov([_c(1, 0, "7")])
    asyncio.run(capture_arrival("ETHUSDT", "Futures", POST, provider=p2))
    assert p2.kw["market"] == "FUTURES"


@pytest.mark.parametrize("name,prov,post", [
    ("no candle", _Prov([]), POST), ("provider error", _Prov(exc=RuntimeError("x")), POST),
    ("no post time", _Prov([_c(1, 0, "9")]), None), ("bad price", _Prov([_c(1, 0, "0")]), POST),
])
def test_capture_returns_none_never_raises(name, prov, post):
    assert asyncio.run(capture_arrival("BTCUSDT", "Futures", post, provider=prov)) is None


def test_capture_has_a_hard_time_limit():
    async def go():
        t0 = time.monotonic()  # measured inside the loop: asyncio.run itself waits for the worker thread at shutdown
        out = await capture_arrival("BTCUSDT", "Futures", POST, timeout=0.2, provider=_Prov([_c(1, 0, "9")], delay=1.0))
        return out, time.monotonic() - t0

    out, took = asyncio.run(go())
    assert out is None and took < 0.9


def test_the_exchange_client_is_limited_to_one_short_request(monkeypatch):
    """The abandoned worker thread cannot be cancelled, so it must end on its own: one request, 3 s, no backoff retries."""
    from capitalguard.application.services import market_entry as me
    from capitalguard.infrastructure.market.binance_client import BinanceClient
    seen = {}
    monkeypatch.setattr(BinanceClient, "get_historical_ohlcv", lambda self, **kw: seen.update(kw) or [])
    me._bounded_provider().client.get_historical_ohlcv(symbol="BTCUSDT", interval="1m", start=POST, end=POST, market="FUTURES", limit=10,
                                                       timeout_seconds=30, max_retries=8)
    assert seen["timeout_seconds"] == 3.0 and seen["max_retries"] == 0


def test_a_failing_capture_or_write_is_swallowed(registry, monkeypatch, writer):
    async def boom(*a, **k):
        raise RuntimeError("exchange down")

    monkeypatch.setattr(cs, "_capture_arrival", boom)
    s = registry()
    _create_commit_wait(s, 880907, POST)  # would raise out of gather() if the task let the error escape
    assert s.query(UserTrade).one().arrival_price is None
