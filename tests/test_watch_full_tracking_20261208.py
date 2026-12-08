"""P3 (the switch is removed; this is the one behaviour): every target touch before the last is its own non-terminal event;
the item ends at the stop, the LAST target or age."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services import alert_service as alert_module
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from tests.test_watch_expiry_sweep_20261208 import _state, _watch, life  # noqa: F401

PUB = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
TPS = [{"price": D("110")}, {"price": D("120")}, {"price": D("130")}]


class _Life:
    def __init__(self):
        self.calls = []

    async def process_watch_terminal_event(self, item_id, reason, price=None, **kw):
        self.calls.append(("END", reason, price, kw.get("detail")))

    async def process_watch_target_event(self, item_id, index, price):
        self.calls.append(("TP", index, price))


def _tick(low, high, processed=(), targets=TPS, side="LONG", stop=D("90")):
    life_ = _Life()
    svc = AlertService.__new__(AlertService)
    svc.lifecycle_service, svc._mark_mutated = life_, (lambda t: None)
    now = datetime.now(timezone.utc)
    trig = {"id": 1, "item_type": "user_trade", "status": UserTradeStatus.WATCHLIST, "side": side, "tracking_kind": "WATCH",
            "entry": D("100"), "stop_loss": stop, "targets": targets, "processed_events": set(processed),
            "original_published_at": now - timedelta(days=1)}
    asyncio.run(svc._evaluate_core_triggers(trig, D(str(high)), D(str(low)), None))
    return life_.calls


def test_first_target_is_recorded_not_terminal():
    assert _tick(95, 111) == [("TP", 1, D("110"))]


def test_second_target_after_the_first():
    assert _tick(105, 121, processed={"WATCH_TP1_HIT"}) == [("TP", 2, D("120"))]


def test_last_target_ends_with_full_detail():
    assert _tick(105, 131, processed={"WATCH_TP1_HIT", "WATCH_TP2_HIT"}) == [
        ("END", "TARGET_REACHED", D("130"), {"tracking": "FULL", "targets_total": 3})]


def test_one_wide_candle_records_every_target_in_order_then_ends():
    assert _tick(95, 135) == [("TP", 1, D("110")), ("TP", 2, D("120")), ("END", "TARGET_REACHED", D("130"), {"tracking": "FULL", "targets_total": 3})]


def test_a_target_not_touched_stops_the_walk():
    assert _tick(95, 105) == []
    assert _tick(95, 115, processed={"WATCH_TP1_HIT"}) == []          # TP2 not reached: nothing new, TP3 never looked at


def test_stop_after_a_target_ends_as_a_stop_and_a_tie_goes_to_the_stop():
    assert _tick(89, 105, processed={"WATCH_TP1_HIT"})[0][:2] == ("END", "STOP_TOUCHED")
    assert _tick(89, 111)[0][:2] == ("END", "STOP_TOUCHED")             # stop and TP1 in one candle: stop wins, no target recorded
    assert _tick(89, 111) == [("END", "STOP_TOUCHED", D("90"), None)]


def test_short_side():
    sh = [{"price": D("90")}, {"price": D("80")}]
    assert _tick(89, 105, targets=sh, side="SHORT", stop=D("110")) == [("TP", 1, D("90"))]
    assert _tick(79, 85, targets=sh, side="SHORT", stop=D("110"), processed={"WATCH_TP1_HIT"})[0][:2] == ("END", "TARGET_REACHED")


def test_a_single_target_item_ends_at_its_only_target():
    assert _tick(95, 111, targets=[{"price": D("110")}]) == [
        ("END", "TARGET_REACHED", D("110"), {"tracking": "FULL", "targets_total": 1})]


# ---- the writers (real rows) ----
def test_target_event_is_written_once_and_never_closes(db_session, life):
    t = _watch(db_session, 96001, targets=[{"price": "110"}, {"price": "120"}], original_published_at=PUB)
    assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"))) is True
    assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"))) is False
    row, evs = _state(db_session, t)
    assert evs == ["WATCH_TP1_HIT"] and row.status == UserTradeStatus.WATCHLIST and row.closed_at is None


def test_a_replayed_touch_is_written_at_its_own_time_and_an_index_is_written_once_across_sources(db_session, life):
    """REPLAY writes WATCH_TP{i}_HIT under its own minute; the same index is written once across LIVE and REPLAY
    (a live touch first, then the gap fill, or two replay runs with different minutes, never write it twice)."""
    t = _watch(db_session, 96006, targets=[{"price": "110"}, {"price": "120"}], original_published_at=PUB)
    at = PUB + timedelta(minutes=3)
    assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"), event_time=at, source="REPLAY")) is True
    db_session.expire_all()
    ev = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).one()
    assert ev.event_type == "WATCH_TP1_HIT" and ev.event_data["at"] == at.isoformat() and ev.event_data["tracking"] == "FULL"
    assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"), event_time=at + timedelta(minutes=1), source="REPLAY")) is False
    assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"))) is False          # the live path finds it too
    row, evs = _state(db_session, t)
    assert evs == ["WATCH_TP1_HIT"] and row.status == UserTradeStatus.WATCHLIST
    t2 = _watch(db_session, 96007, targets=[{"price": "110"}, {"price": "120"}], original_published_at=PUB)
    assert asyncio.run(life.process_watch_target_event(t2.id, 1, D("110"))) is True           # live first ...
    assert asyncio.run(life.process_watch_target_event(t2.id, 1, D("110"), event_time=PUB + timedelta(minutes=2), source="REPLAY")) is False  # ... blocks the replay


def test_target_event_refuses_personal_closed_and_before_the_marker(db_session, life):
    p = _watch(db_session, 96002, tracking_kind="PERSONAL")
    c = _watch(db_session, 96003, status=UserTradeStatus.CANCELLED)
    m = _watch(db_session, 96004, replay_marker_at=datetime.now(timezone.utc) + timedelta(hours=1))
    for t in (p, c, m):
        assert asyncio.run(life.process_watch_target_event(t.id, 1, D("110"))) is False
        assert _state(db_session, t)[1] == []


def test_terminal_detail_is_merged_but_never_overrides_the_reason(db_session, life):
    t = _watch(db_session, 96005)
    asyncio.run(life.process_watch_terminal_event(t.id, "TARGET_REACHED", D("110"), detail={"tracking": "FULL", "reason": "HACK"}))
    db_session.expire_all()
    ev = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).one()
    assert ev.event_type == "WATCH_TARGET_REACHED" and ev.event_data["reason"] == "TARGET_REACHED" and ev.event_data["tracking"] == "FULL"


def test_the_channel_evaluation_ignores_the_target_events(db_session):
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository as P
    assert "WATCH_TP1_HIT" not in P._WATCH_END_EVENTS


def test_targets_are_taken_in_order_a_later_one_never_counts_before_an_earlier_one():
    odd = [{"price": D("130")}, {"price": D("110")}, {"price": D("120")}]          # out of order: TP1 (130) not reached yet
    assert _tick(95, 125, targets=odd) == []
