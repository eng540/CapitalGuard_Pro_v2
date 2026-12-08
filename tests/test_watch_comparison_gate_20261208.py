"""PR3+M4 comparison gate. The WATCH-only evaluator (replay_watch_candles) is deleted: the single evaluator is replay_candles, and a
followed item adopts the historical run's boundary. Gate = BEFORE/AFTER on the same candles: for the same series, the live WATCH
branch (AlertService._evaluate_core_triggers, unchanged) and replay_candles give the same stop/target verdict whenever the entry was
touched in the first candle. Declared differences (not compared): replay_candles also checks the entry (the deleted evaluator did not),
reports every target, and treats a stop and a target in one candle as AMBIGUOUS (live: the stop wins, a conservative verdict).
Boundary half: for EVERY split of a series into run-before-marker / live-from-marker, an event is written once, by the owner of that
instant (the writer refuses the other side), never lost, never twice."""
import asyncio
import random
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import alert_service as alert_module
from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as R, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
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


def _oracle(candles):
    """Event oracle for the boundary half only: the first touch of stop 90 / target 110 (LONG), stop first. Same touch rule as live."""
    for c in sorted(candles, key=lambda x: x.open_time):
        if c.low <= D("90"):
            return ("STOP_TOUCHED", D("90"), c.open_time, False)
        if c.high >= D("110"):
            return ("TARGET_REACHED", D("110"), c.open_time, False)
    return None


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


def _series(rng, n, lo=88, hi=112):
    out = []
    for i in range(n):
        a, b = sorted(round(rng.uniform(lo, hi), 2) for _ in range(2))
        out.append(MarketCandle("X", "FUTURES", PUB + (i + 1) * M, D(str(a)), D(str(b)), D(str(a)), D(str(b)), D(1), "t"))
    return out


def _historical_verdict(db_session, n, side, stop, tp, candles):
    """The SAME candles through the single evaluator, replay_candles, for an entry-100 signal. SL -> STOP_TOUCHED, TP1 -> TARGET_REACHED."""
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB, raw_text=f"gate {n}")
    sig = svc.create_signal(db_session, evidence_id=ev.id, decision_timestamp=PUB, analyst_id=1, asset="BTCUSDT", side=side,
                            entry=D("100"), stop_loss=stop, targets=[{"price": str(tp), "close_percent": 100}])
    events = R().replay_candles(db_session, signal_id=sig.id, candles=candles, replay_end=candles[-1].open_time + M, interval="1m",
                                fetched_at=candles[-1].open_time + 2 * M)
    kinds = [e.event_type for e in events]
    if "SL" in kinds:
        return ("STOP_TOUCHED", None)
    if "TP1" in kinds:
        return ("TARGET_REACHED", None)
    return None


def _series_through_entry(rng, n, side):
    cs = _series(rng, n)
    first = cs[0]
    cs[0] = MarketCandle("BTCUSDT", "FUTURES", first.open_time, D("100"), D("100.5"), D("99.5"), D("100"), D(1), "t")   # entry touched
    return [MarketCandle("BTCUSDT", "FUTURES", c.open_time, c.open, c.high, c.low, c.close, c.volume, c.data_source) for c in cs]


@pytest.mark.parametrize("side,stop,tp", [("LONG", D("90"), D("110")), ("SHORT", D("110"), D("90"))])
def test_live_branch_and_the_single_evaluator_agree_after_the_entry(side, stop, tp, db_session, monkeypatch):
    rng = random.Random(20261208)
    kinds, compared = set(), 0
    for i in range(60):
        cs = _series_through_entry(rng, rng.randint(2, 7), side)
        # keep to series where stop and target are never in ONE candle (declared difference: replay_candles reports AMBIGUOUS)
        if any(((c.low <= min(stop, tp) and c.high >= max(stop, tp))) for c in cs[1:]):
            continue
        live = _live_verdict(side, stop, tp, cs[1:], monkeypatch)
        hist = _historical_verdict(db_session, f"{side}{i}", side, stop, tp, cs)
        assert (live[0] if live else None) == (hist[0] if hist else None), (side, [(c.low, c.high) for c in cs])
        kinds.add(live[0] if live else None)
        compared += 1
    assert compared >= 20 and kinds == {"STOP_TOUCHED", "TARGET_REACHED", None}


def test_declared_difference_the_single_evaluator_checks_the_entry_the_deleted_one_did_not(db_session):
    """BEFORE (deleted evaluator): a stop touch with the entry never reached ended the item. AFTER: replay_candles ignores a stop
    touched before the entry (the trade never opened)."""
    cs = [MarketCandle("BTCUSDT", "FUTURES", PUB + (i + 1) * M, D("95"), D("96"), D("89"), D("90"), D(1), "t") for i in range(2)]
    assert _historical_verdict(db_session, "noentry", "LONG", D("90"), D("110"), cs) is None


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
    whole = _oracle(cs)
    assert whole[0] == "TARGET_REACHED"
    event_time = whole[2]
    for k in range(len(cs) + 1):
        marker = PUB + (k + 1) * M                                              # live owns candle k and after
        t = _item(db_session, 95000 + k, marker)
        for c in cs:                                                            # the same event stream goes to BOTH writers
            hit = _oracle([c])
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
