"""M4 comparison gate: the replay and the live WATCH branch must reach the SAME verdict (reason + price, never timestamps) on the
same candles. Live = AlertService._evaluate_core_triggers fed one candle range at a time; replay = replay_watch_candles.
Declared by design (not compared): the candle that holds the post time (live can cancel on a touch inside it; replay starts
at the next candle), and expiry stamps (replay: the passing candle's open; live: the tick time).
Boundary half: for EVERY split of a series into replay-before-marker / live-from-marker, the combined result equals the single
walk, including a split exactly on the event candle (written once, by live, never lost, never twice)."""
import asyncio
import random
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import alert_service as alert_module
from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.alert_service import AlertService, WATCH_MAX_AGE
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as R, MarketCandle
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

M = timedelta(minutes=1)
PUB = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)


class _Life:
    def __init__(self):
        self.terminal = []

    async def process_watch_terminal_event(self, item_id, reason, price=None, **kw):
        self.terminal.append((reason, price))


class _Clock(datetime):
    current = PUB

    @classmethod
    def now(cls, tz=None):
        return cls.current


def _live_verdict(side, stop, tp, candles, monkeypatch):
    """Feed candles to the live branch in time order; the first terminal verdict ends it (as the status change does)."""
    monkeypatch.setattr(alert_module, "datetime", _Clock)
    life = _Life()
    svc = AlertService.__new__(AlertService)
    svc.lifecycle_service, svc._mark_mutated = life, (lambda t: None)
    for c in sorted(candles, key=lambda x: x.open_time):
        _Clock.current = c.open_time + M          # the tick arrives at the candle's close
        trig = {"id": 1, "item_type": "user_trade", "status": UserTradeStatus.WATCHLIST, "side": side, "tracking_kind": "WATCH",
                "entry": D("100"), "stop_loss": stop, "targets": [{"price": tp}], "processed_events": set(),
                "original_published_at": PUB}
        asyncio.run(svc._evaluate_core_triggers(trig, c.high, c.low, None))
        if life.terminal:
            return life.terminal[0]
    return None


def _replay_verdict(side, stop, tp, candles):
    ev = R.replay_watch_candles(side, stop, tp, candles, PUB, WATCH_MAX_AGE)["event"]
    return None if ev is None else (ev[0], ev[1])


def _series(rng, n, lo=88, hi=112):
    out = []
    for i in range(n):
        a, b = sorted(round(rng.uniform(lo, hi), 2) for _ in range(2))
        out.append(MarketCandle("X", "FUTURES", PUB + (i + 1) * M, D(str(a)), D(str(b)), D(str(a)), D(str(b)), D(1), "t"))
    return out


@pytest.mark.parametrize("side,stop,tp", [("LONG", D("90"), D("110")), ("SHORT", D("110"), D("90"))])
def test_live_and_replay_agree_on_random_series(side, stop, tp, monkeypatch):
    rng = random.Random(20261208)
    kinds = set()
    for _ in range(120):
        cs = _series(rng, rng.randint(1, 8), lo=rng.choice([85, 92, 96]), hi=rng.choice([104, 108, 115]))
        live, rep = _live_verdict(side, stop, tp, cs, monkeypatch), _replay_verdict(side, stop, tp, cs)
        assert live == rep, (side, [(c.low, c.high) for c in cs])
        kinds.add(live[0] if live else None)
    assert kinds == {"STOP_TOUCHED", "TARGET_REACHED", None}             # the sample really covers every verdict


@pytest.mark.parametrize("side,stop,tp,lo,hi,want", [
    ("LONG", D("90"), D("110"), "90", "100", "STOP_TOUCHED"),            # touch, not cross
    ("LONG", D("90"), D("110"), "90.01", "109.99", None),
    ("LONG", D("90"), D("110"), "95", "110", "TARGET_REACHED"),
    ("LONG", D("90"), D("110"), "89", "111", "STOP_TOUCHED"),            # same-candle tie: stop wins in both
    ("SHORT", D("110"), D("90"), "100", "110", "STOP_TOUCHED"),
    ("SHORT", D("110"), D("90"), "90", "100", "TARGET_REACHED"),
    ("SHORT", D("110"), D("90"), "89", "111", "STOP_TOUCHED"),
    ("SHORT", D("110"), D("90"), "90.01", "109.99", None),
])
def test_edge_cases_agree(side, stop, tp, lo, hi, want, monkeypatch):
    c = MarketCandle("X", "FUTURES", PUB + M, D(lo), D(hi), D(lo), D(hi), D(1), "t")
    live, rep = _live_verdict(side, stop, tp, [c], monkeypatch), _replay_verdict(side, stop, tp, [c])
    assert live == rep and (live[0] if live else None) == want


def test_expiry_is_checked_before_stop_and_target_in_both(monkeypatch):
    late = MarketCandle("X", "FUTURES", PUB + WATCH_MAX_AGE + 2 * M, D("80"), D("120"), D("80"), D("120"), D(1), "t")
    monkeypatch.setattr(alert_module, "datetime", _Clock)
    _Clock.current = late.open_time + M
    life = _Life()
    svc = AlertService.__new__(AlertService)
    svc.lifecycle_service, svc._mark_mutated = life, (lambda t: None)
    trig = {"id": 1, "item_type": "user_trade", "status": UserTradeStatus.WATCHLIST, "side": "LONG", "tracking_kind": "WATCH",
            "entry": D("100"), "stop_loss": D("90"), "targets": [{"price": D("110")}], "processed_events": set(), "original_published_at": PUB}
    asyncio.run(svc._evaluate_core_triggers(trig, late.high, late.low, None))
    rep = R.replay_watch_candles("LONG", D("90"), D("110"), [late], PUB, WATCH_MAX_AGE)["event"]
    assert life.terminal[0][0] == "EXPIRED" and rep[0] == "EXPIRED"


# ---- boundary half: replay owns strictly before the marker, live owns the marker and after ----
@pytest.fixture
def life(monkeypatch, db_session):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    return svc


def _item(db_session, tid, marker):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="G")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH",
                  original_published_at=PUB, replay_marker_at=marker)
    db_session.add(t)
    db_session.commit()
    return t


def test_every_split_gives_exactly_the_single_walk_result_including_the_event_candle(db_session, life):
    cs = [MarketCandle("X", "FUTURES", PUB + (i + 1) * M, D("95"), D("105") if i != 3 else D("111"),
                       D("95"), D("105"), D(1), "t") for i in range(7)]       # the target is touched at candle index 3
    whole = R.replay_watch_candles("LONG", D("90"), D("110"), cs, PUB, WATCH_MAX_AGE)["event"]
    assert whole[0] == "TARGET_REACHED"
    event_time = whole[2]
    for k in range(len(cs) + 1):
        marker = PUB + (k + 1) * M                                              # live owns candle k and after
        t = _item(db_session, 95000 + k, marker)
        for c in cs:                                                            # the same event stream goes to BOTH writers
            hit = R.replay_watch_candles("LONG", D("90"), D("110"), [c], c.open_time - M, WATCH_MAX_AGE)["event"]
            if hit is None:
                continue
            src = "REPLAY" if c.open_time < marker else "LIVE"                  # who owns this instant by convention
            for other in ("REPLAY", "LIVE"):                                    # and the non-owner is refused by the writer
                asyncio.run(life.process_watch_terminal_event(t.id, hit[0], hit[1], event_time=c.open_time, source=other))
                db_session.expire_all()
                if other != src:
                    assert db_session.get(UserTrade, t.id).status == UserTradeStatus.WATCHLIST, (k, other)
                else:
                    break
        db_session.expire_all()
        evs = [e.event_type for e in db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()]
        assert evs == ["WATCH_TARGET_REACHED"], (k, evs)                        # once: never lost, never twice
        assert db_session.get(UserTrade, t.id).closed_at.replace(tzinfo=timezone.utc) == event_time


def test_candle_opening_exactly_at_the_limit_expires_in_both_even_on_a_stop_touch(monkeypatch):
    prev = MarketCandle("X", "FUTURES", PUB + WATCH_MAX_AGE - M, D("95"), D("105"), D("95"), D("105"), D(1), "t")
    edge = MarketCandle("X", "FUTURES", PUB + WATCH_MAX_AGE, D("85"), D("105"), D("85"), D("105"), D(1), "t")
    rep = R.replay_watch_candles("LONG", D("90"), D("110"), [prev, edge], PUB, WATCH_MAX_AGE)["event"]
    live = _live_verdict("LONG", D("90"), D("110"), [prev, edge], monkeypatch)
    assert rep[0] == "EXPIRED" and live[0] == "EXPIRED"
