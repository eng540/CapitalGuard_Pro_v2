"""Owner item 1c (v4.1 line 205): the owner of an assumed-market WATCH item says SPOT. The Spot series is walked from the publish time to
now by the one evaluator (replay_candles, market passed explicitly), nothing stored for Futures is reused, no cap and no PARTIAL: a missing
minute refuses the flip and writes nothing. The marker is the walk's own end. No Spot run is stored (declared). Real handler, real
confirm, real rows; only the Telegram transport and the candle provider are stand-ins (the provider serves a minute for ANY requested
range, so no wall-clock edge can change the result)."""
import asyncio
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import capitalguard.interfaces.telegram.management_handlers as mh
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import HistoricalImportBatch, HistoricalSignalEvent, UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

M = timedelta(minutes=1)
AGE = 2500            # minutes since the post: more than one UTC day (no 1000-minute cap, one page per day)


class SpotProvider:
    """Serves one 1m candle per minute of any requested [start, end); `special` maps minute-index (from the first grid minute) to (low, high);
    `holes` are indexes not served. Records every call."""
    def __init__(self, first, special=None, holes=()):
        self.first, self.special, self.holes, self.calls = first, special or {}, set(holes), []

    def fetch_minute_day(self, **kw):
        from capitalguard.domain.coverage import calculate_historical_coverage
        self.calls.append((kw["market"], kw["start"], kw["end"], threading.get_ident()))
        out, t = [], kw["start"]
        while t < kw["end"]:
            i = int((t - self.first) / M)
            if i not in self.holes:
                lo, hi = self.special.get(i, (D("96"), D("104")))
                out.append(MarketCandle("BTCUSDT", "SPOT", t, D(lo), D(hi), D(lo), D(hi), D(1), "t"))
            t += M
        cov = calculate_historical_coverage(requested_start=kw["start"], requested_end=kw["end"] - timedelta(microseconds=1),
                                            candle_times=[c.open_time for c in out], interval=M)
        return out, "ep", cov


def _setup(s, tg, stored_futures_tp=False):
    u, _ = _analyst(s, tg)
    svc = HistoricalSignalService()
    pub = (datetime.now(timezone.utc) - timedelta(minutes=AGE)).replace(second=0, microsecond=0)
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=pub, raw_text=f"flip {tg}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=pub, analyst_id=1, asset="BTCUSDT", side="LONG", entry=D("100"),
                            stop_loss=D("90"), targets=[{"price": "110", "close_percent": 0}, {"price": "120", "close_percent": 100}])
    if stored_futures_tp:     # the card's run (Futures series) already stored a TP1: the Spot walk must not read it
        svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=pub + M, dedup_key=f"a{tg}", market_as_of=pub + M, data_source="t", price=D("100"))
        svc.record_event(s, signal_id=sig.id, event_type="TP1", event_timestamp=pub + 2 * M, dedup_key=f"t{tg}", market_as_of=pub + 2 * M, data_source="t", price=D("110"))
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price": "110"}, {"price": "120"}],
                  status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH", original_published_at=pub, market="Futures", market_assumed=True)
    s.add(t); s.flush()
    b = HistoricalImportBatch(batch_ref=f"flip-{tg}", source_kind="TELEGRAM_FORWARD", requested_by_user_id=u.id, status="DRY_RUN", manifest_hash="x",
                              metadata_json={"watch_deferred": {"trade_id": t.id, "run": {"signal_id": sig.id, "coverage_end": pub.isoformat()}}})
    s.add(b); s.commit()
    return u, sig, t, b, pub + M


def _flip(monkeypatch, s, u, t, b, provider):
    from tests.test_watch_first_caller_20261208 import _svc
    svc = _svc()
    svc.lifecycle_service = MagicMock(process_watch_target_event=AsyncMock(), process_watch_terminal_event=AsyncMock())
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: svc)
    real = h.spot_flip_verdict
    monkeypatch.setattr(h, "spot_flip_verdict", lambda *a, **k: real(*a, provider=provider, **k))
    spy = MagicMock(side_effect=h._gap_targets_after_commit)
    monkeypatch.setattr(h, "_gap_targets_after_commit", spy)
    end = MagicMock(side_effect=h._end_after_commit)
    monkeypatch.setattr(h, "_end_after_commit", end)
    alerts = MagicMock()
    q = SimpleNamespace(data="", answer=AsyncMock(), message=SimpleNamespace(chat_id=1, message_id=2, reply_text=AsyncMock()))
    ctx = SimpleNamespace(bot_data={"services": {"alert_service": alerts}})
    data = f"pos:mkt:S:{t.id}:{b.id}"
    asyncio.run(mh.PortfolioController.confirm_market(SimpleNamespace(callback_query=q), ctx, s, u, mh.TypedCallback.parse(data)))
    return q, spy, end, alerts


def test_spot_flip_walks_spot_from_the_publish_time_in_pages_and_marks_now(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885001)
    prov = SpotProvider(first, special={5: (D("99"), D("101")), 7: (D("100"), D("111"))})       # entry touched, then TP1
    q, spy, end, alerts = _flip(monkeypatch, s, u, t, b, prov)
    s.refresh(t); s.refresh(b)
    assert t.market == "Spot" and t.market_assumed is False
    assert {c[0] for c in prov.calls} == {"SPOT"} and len(prov.calls) >= 2                                            # one page per UTC day, Spot only
    assert prov.calls[0][1] == first - M and all(a[2] == bn[1] for a, bn in zip(prov.calls, prov.calls[1:]))       # from the decision time, contiguous
    marker = t.replay_marker_at.replace(tzinfo=timezone.utc)
    assert marker == prov.calls[-1][2] and b.metadata_json["watch_result"]["boundary"] == marker.isoformat()         # the marker is the walk's own end
    assert b.metadata_json["watch_result"]["gap"] == "OPEN" and b.metadata_json["watch_result"]["trade_id"] == t.id
    verdict = spy.call_args.args[3]
    assert [e["index"] for e in verdict["tp_events"]] == [1] and end.call_count == 0
    assert alerts.schedule_rebuild_index.call_count == 1 and t.id is not None
    assert s.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id == sig.id).count() == 0      # nothing stored on the signal


def test_the_stored_futures_events_are_not_read_so_a_target_is_never_counted_twice(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885002, stored_futures_tp=True)
    n_sig = s.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id == sig.id).count()
    prov = SpotProvider(first, special={4: (D("99"), D("101")), 6: (D("100"), D("111"))})      # Spot touches TP1 once
    q, spy, end, alerts = _flip(monkeypatch, s, u, t, b, prov)
    verdict = spy.call_args.args[3]
    assert [e["index"] for e in verdict["tp_events"]] == [1]                                   # exactly one TP1: the Futures TP1 is not re-read
    assert s.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id == sig.id).count() == n_sig
    q2, spy2, _, alerts2 = _flip(monkeypatch, s, u, t, b, prov)                               # a second tap writes nothing again
    assert spy2.call_count == 0 and alerts2.schedule_rebuild_index.call_count == 0


def test_a_stop_in_the_spot_walk_ends_the_item(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885003)
    prov = SpotProvider(first, special={3: (D("99"), D("101")), 1500: (D("89"), D("100"))})    # the stop is touched 25h after the post (a later page)
    q, spy, end, alerts = _flip(monkeypatch, s, u, t, b, prov)
    s.refresh(b)
    assert end.call_count == 1 and end.call_args.args[3]["reason"] == "STOP_TOUCHED"
    assert b.metadata_json["watch_result"]["gap"] == "ENDED"


def test_a_missing_minute_refuses_the_flip_and_writes_nothing(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885004)
    prov = SpotProvider(first, holes={1200})                                                  # one minute is missing
    q, spy, end, alerts = _flip(monkeypatch, s, u, t, b, prov)
    s.refresh(t); s.refresh(b)
    assert t.market == "Futures" and t.market_assumed is True and t.replay_marker_at is None
    assert "watch_result" not in b.metadata_json and s.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0
    assert alerts.schedule_rebuild_index.call_count == 0 and "لم يُغيَّر شيء" in q.answer.await_args.args[0]


def test_the_same_market_confirm_never_walks_spot(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885005)
    prov = SpotProvider(first)
    from tests.test_watch_first_caller_20261208 import _svc
    monkeypatch.setattr(mh, "get_service", lambda *a, **k: _svc())
    q = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(chat_id=1, message_id=2, reply_text=AsyncMock()))
    ctx = SimpleNamespace(bot_data={"services": {"alert_service": MagicMock()}})
    asyncio.run(mh.PortfolioController.confirm_market(SimpleNamespace(callback_query=q), ctx, s, u, mh.TypedCallback.parse(f"pos:mkt:F:{t.id}:{b.id}")))
    assert prov.calls == [] and s.get(UserTrade, t.id).market == "Futures"


def test_every_fetch_market_caller_sees_the_confirmed_market_inside_a_thread_and_no_override_stays_futures(registry, monkeypatch):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES", raising=False)
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, series_override
    s = registry()
    u, sig, t, b, first = _setup(s, 885006)
    R = HistoricalMarketReplayService()
    signal = s.get(__import__("capitalguard.infrastructure.db.models", fromlist=["HistoricalSignal"]).HistoricalSignal, sig.id)
    assert signal.market is None
    plain = asyncio.run(asyncio.to_thread(R._fetch_market, signal))
    assert str(plain).upper() == "FUTURES"                                  # no override: the policy assumption, unchanged

    async def inside():
        with series_override("SPOT"):
            return await asyncio.to_thread(R._fetch_market, signal)
    assert asyncio.run(inside()) == "SPOT"                                  # the thread got a copy of the context
    assert str(asyncio.run(asyncio.to_thread(R._fetch_market, signal))).upper() == "FUTURES"      # and it does not leak after the block


def test_the_walk_evaluates_from_an_initial_state_not_from_stored_events(registry, monkeypatch):
    import inspect
    from capitalguard.application.services.lifecycle_service import LifecycleService
    src = inspect.getsource(LifecycleService.evaluate_follow_gap)
    branch = "\n".join(l.split("#")[0] for l in src.split("if from_publish:")[1].split("else:")[0].splitlines())
    assert "LifecycleState(" in branch and "activated=False" in branch and "HistoricalSignalEvent" not in branch and "stored" not in branch


def test_a_stale_walk_end_is_refused(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885007)
    prov = SpotProvider(first)
    real_now = datetime.now(timezone.utc)
    ok = asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=real_now))
    assert ok is not None and (real_now - ok[1]).total_seconds() <= h.FOLLOW_GAP_THRESHOLD_SECONDS           # fresh: marker = the walk end
    monkeypatch.setattr(h, "FOLLOW_GAP_THRESHOLD_SECONDS", -1)                                                  # any walk end is now too old
    assert asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=real_now)) is None


def test_the_service_refuses_a_watch_flip_unless_the_caller_supplied_the_spot_walk(registry):
    from capitalguard.application.services.creation_service import confirm_user_trade_market
    s = registry()
    u, sig, t, b, first = _setup(s, 885008)
    res = confirm_user_trade_market(s, u.id, t.id, "Spot", allow_watch=True)
    s.refresh(t)
    assert res == {"ok": False, "reason": "watch_flip_pending", "watch": True} and t.market == "Futures" and t.market_assumed is True



def test_a_slow_walk_is_refused_inside_the_budget(registry, monkeypatch):
    import time
    s = registry()
    u, sig, t, b, first = _setup(s, 885010)
    prov = SpotProvider(first)
    orig = prov.fetch_minute_day
    def slow(**kw):
        time.sleep(0.2)
        return orig(**kw)
    prov.fetch_minute_day = slow
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    assert asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=now)) is not None      # two or more pages, each 0.2 s: inside the budget
    monkeypatch.setattr(h, "FOLLOW_SPOT_WALK_BUDGET", 0.25)                                              # the budget now fits one page only
    assert asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=now)) is None


def test_the_end_of_the_walk_is_judged_on_the_real_clock(registry):
    s = registry()
    u, sig, t, b, first = _setup(s, 885011)
    prov = SpotProvider(first)
    old = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=5)      # the walk ends 5 minutes ago by the real clock
    assert asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=old)) is None


def test_the_user_is_told_at_once_and_a_refused_walk_writes_nothing(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885012)
    prov = SpotProvider(first, holes={50})
    q, spy, end, alerts = _flip(monkeypatch, s, u, t, b, prov)
    s.refresh(t)
    assert "جارٍ فحص" in q.message.reply_text.await_args_list[0].args[0] and "لم يُغيَّر شيء" in q.answer.await_args.args[0]
    assert t.market == "Futures" and t.market_assumed is True


def test_one_slow_page_is_cut_at_the_walk_budget_not_at_the_page_timeout(registry, monkeypatch):
    import time
    s = registry()
    u, sig, t, b, first = _setup(s, 885013)
    prov = SpotProvider(first)
    orig = prov.fetch_minute_day
    def very_slow(**kw):
        time.sleep(0.8)
        return orig(**kw)
    prov.fetch_minute_day = very_slow
    monkeypatch.setattr(h, "FOLLOW_SPOT_WALK_BUDGET", 0.25)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    async def timed():
        t0 = time.monotonic()
        out = await h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=now)
        return out, time.monotonic() - t0
    out, elapsed = asyncio.run(timed())
    assert out is None and elapsed < 0.6        # cut at the budget (0.25 s), not after the 0.8 s page (a 30 s page timeout would wait for it)


def test_an_exhausted_budget_starts_no_fetch_at_all(registry, monkeypatch):
    s = registry()
    u, sig, t, b, first = _setup(s, 885014)
    prov = SpotProvider(first)
    monkeypatch.setattr(h, "FOLLOW_SPOT_WALK_BUDGET", -1)           # already spent before the first page
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    assert asyncio.run(h.spot_flip_verdict(s, u, t.id, b.id, provider=prov, now=now)) is None
    assert prov.calls == []                                           # no page was requested
