"""M4.3b: the WATCH replay executor. Writes only through process_watch_terminal_event (source REPLAY) and the marker/partial
helpers under the row lock; no session is open during the fetch; a second concurrent replay of one item gives one event set."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

PUB = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
M = timedelta(minutes=1)
NOW = PUB + 10 * M


def cd(i, lo, hi):
    return MarketCandle("BTCUSDT", "FUTURES", PUB + i * M, D(lo), D(hi), D(lo), D(hi), D(1), "t")


class Prov:
    def __init__(self, candles=None, boom=False, probe=None):
        self.candles, self.boom, self.calls, self.probe = candles or [], boom, 0, probe

    def fetch_with_coverage(self, **kw):
        self.calls += 1
        if self.probe:
            self.probe()
        if self.boom:
            raise RuntimeError("provider down")
        return self.candles, "ep", None


@pytest.fixture
def life(monkeypatch, db_session):
    depth = {"n": 0}

    class Scope:
        def __enter__(self):
            depth["n"] += 1
            return db_session

        def __exit__(self, *a):
            depth["n"] -= 1
            if a[0] is None:
                db_session.commit()                                                   # like the real scope

    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: Scope())
    LifecycleService._watch_replay_sem = None
    LifecycleService._watch_replay_inflight = set()
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    svc._depth = depth
    return svc


def _watch(db_session, tid, published=PUB, **kw):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="B")
    f = dict(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
             targets=[{"price": "110", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST,
             tracking_kind="WATCH", original_published_at=published)
    f.update(kw)
    t = UserTrade(**f)
    db_session.add(t)
    db_session.commit()
    return t


def _state(db_session, t):
    db_session.expire_all()
    row = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    return row, [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]


def _full(i_hit=None, lo=95, hi=105, hit=(80, 105)):
    return [cd(i, *(hit if i == i_hit else (lo, hi))) for i in range(10)]


def _run(life, t, prov, **kw):
    return asyncio.run(life.replay_watch_item_async(t.id, provider=prov, now=NOW, **kw))


def test_stop_in_the_replay_ends_the_item_at_the_candle_time(db_session, life):
    t = _watch(db_session, 94001)
    r = _run(life, t, Prov(_full(3)))
    row, evs = _state(db_session, t)
    assert r["status"] == "ENDED" and r["reason"] == "STOP_TOUCHED"
    assert row.status == UserTradeStatus.CANCELLED and evs == ["WATCH_STOP_TOUCHED"]
    assert row.closed_at.replace(tzinfo=timezone.utc) == PUB + 3 * M and row.close_price is None and row.pnl_percentage is None


def test_full_coverage_without_event_writes_the_marker_and_stays_watching(db_session, life):
    t = _watch(db_session, 94002)
    r = _run(life, t, Prov(_full()))
    row, evs = _state(db_session, t)
    assert r["status"] == "MARKED" and row.status == UserTradeStatus.WATCHLIST and evs == []
    assert row.replay_marker_at.replace(tzinfo=timezone.utc) == PUB + 10 * M
    assert _run(life, t, Prov(_full()))["code"] == "NOT_REPLAYABLE"                 # a marked item is never replayed again


def test_gap_in_the_data_is_partial_no_marker_no_end_and_a_retry_writes_nothing_twice(db_session, life):
    t = _watch(db_session, 94003)
    gappy = _full()[:4] + _full()[6:]                                                # candles 4,5 missing; 6..9 would hit nothing
    for _ in range(2):
        r = _run(life, t, Prov(gappy))
    row, evs = _state(db_session, t)
    assert r["status"] == "PARTIAL" and row.replay_marker_at is None and row.status == UserTradeStatus.WATCHLIST
    assert evs == ["WATCH_REPLAY_PARTIAL"]


def test_event_after_a_gap_is_not_claimed(db_session, life):
    t = _watch(db_session, 94004)
    cs = [cd(0, 95, 105), cd(1, 95, 105), cd(5, 80, 120)]
    assert _run(life, t, Prov(cs))["status"] == "PARTIAL"
    assert _state(db_session, t)[0].status == UserTradeStatus.WATCHLIST


def test_provider_failure_is_partial_not_an_error(db_session, life):
    t = _watch(db_session, 94005)
    assert _run(life, t, Prov(boom=True))["status"] == "PARTIAL"
    row, evs = _state(db_session, t)
    assert row.replay_marker_at is None and evs == ["WATCH_REPLAY_PARTIAL"]


def test_data_that_ends_early_is_partial_not_a_marker(db_session, life):
    t = _watch(db_session, 94006)
    assert _run(life, t, Prov(_full()[:5]))["status"] == "PARTIAL"                   # 5 of 10 minutes: no false completeness
    assert _state(db_session, t)[0].replay_marker_at is None


def test_skips_missing_publish_time_personal_and_closed(db_session, life):
    for i, kw in enumerate([dict(original_published_at=None), dict(tracking_kind=None),
                            dict(status=UserTradeStatus.CANCELLED)]):
        t = _watch(db_session, 94010 + i, **kw)
        p = Prov(_full())
        assert _run(life, t, p)["status"] == "SKIPPED" and p.calls == 0


def test_no_session_is_open_while_fetching(db_session, life):
    t = _watch(db_session, 94020)
    seen = []
    _run(life, t, Prov(_full(), probe=lambda: seen.append(life._depth["n"])))
    assert seen == [0]


def test_two_concurrent_replays_of_one_item_give_one_event_set_with_the_limiter(db_session, life):
    t = _watch(db_session, 94030)
    p = Prov(_full(2))

    async def both():
        return await asyncio.gather(life.replay_watch_item_async(t.id, provider=p, now=NOW),
                                    life.replay_watch_item_async(t.id, provider=p, now=NOW))
    a, b = asyncio.run(both())
    assert sorted([a["status"], b["status"]]) == ["ENDED", "IN_FLIGHT"] and p.calls == 1
    assert _state(db_session, t)[1] == ["WATCH_STOP_TOUCHED"]


def test_two_concurrent_replays_still_give_one_event_set_without_the_limiter(db_session, life):
    t = _watch(db_session, 94031)
    p = Prov(_full(2))

    async def both():
        return await asyncio.gather(life.replay_watch_item_async(t.id, provider=p, now=NOW, use_limiter=False),
                                    life.replay_watch_item_async(t.id, provider=p, now=NOW, use_limiter=False))
    asyncio.run(both())
    assert p.calls == 2 and _state(db_session, t)[1] == ["WATCH_STOP_TOUCHED"]       # the keys and the status guard hold


def test_marker_is_not_written_once_live_has_already_ended_the_item(db_session, life):
    t = _watch(db_session, 94032)
    t.status = UserTradeStatus.CANCELLED
    db_session.commit()
    assert LifecycleService._write_replay_marker(t.id, PUB)["code"] == "NOT_REPLAYABLE"
    assert _state(db_session, t)[0].replay_marker_at is None


def test_replay_never_inserts_events_outside_the_existing_writers():
    import inspect
    src = inspect.getsource(LifecycleService._replay_watch_item) + inspect.getsource(LifecycleService.replay_watch_item_async)
    assert "UserTradeEvent(" not in src and "process_watch_terminal_event" in src and 'source="REPLAY"' in src


def test_no_candles_at_all_is_partial(db_session, life):
    t = _watch(db_session, 94040)
    assert _run(life, t, Prov([]))["status"] == "PARTIAL"
    assert _state(db_session, t)[0].replay_marker_at is None


def test_partial_event_key_does_not_depend_on_how_much_was_covered(db_session, life):
    t = _watch(db_session, 94041)
    assert _run(life, t, Prov(_full()[:3]))["status"] == "PARTIAL"
    assert _run(life, t, Prov(_full()[:6]))["status"] == "PARTIAL"                   # more coverage on the retry, same event
    assert _state(db_session, t)[1] == ["WATCH_REPLAY_PARTIAL"]


def test_both_writers_take_the_row_lock():
    import inspect
    for fn in (LifecycleService._write_replay_marker, LifecycleService._write_replay_partial):
        assert "with_for_update()" in inspect.getsource(fn)


def test_coverage_one_minute_short_of_now_is_still_complete_but_two_is_partial(db_session, life):
    # the last CLOSED candle opens at floor(now) - 1m, so covered_until == floor(now); one minute less is tolerated (provider lag)
    a = _watch(db_session, 94050)
    assert _run(life, a, Prov(_full()[:9]))["status"] == "MARKED"                    # covered_until = now - 1m
    b = _watch(db_session, 94051)
    assert _run(life, b, Prov(_full()[:8]))["status"] == "PARTIAL"                   # now - 2m
