"""M4.2: one boundary convention. A replay owns every event strictly BEFORE replay_marker_at; live owns the marker and
everything after. A stop or target touch on exactly the boundary candle is tested from both sides, so it is written once by
live and never by the replay. Writes go through the existing process_watch_terminal_event (no parallel insert)."""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

MARKER = datetime(2026, 12, 8, 1, 0, 0, tzinfo=timezone.utc)
US = timedelta(microseconds=1)
EVENTS = [("STOP_TOUCHED", "WATCH_STOP_TOUCHED", D("90")), ("TARGET_REACHED", "WATCH_TARGET_REACHED", D("110"))]


@pytest.fixture
def life(monkeypatch, db_session):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc.alert_service.remove_single_trigger = AsyncMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    return svc


def _watch(db_session, tid, marker=MARKER):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="B")
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110", "close_percent": 100.0}], status=UserTradeStatus.WATCHLIST,
                  tracking_kind="WATCH", replay_marker_at=marker)
    db_session.add(t)
    db_session.commit()
    return t


def _go(life, t, reason, price, at, source):
    asyncio.run(life.process_watch_terminal_event(t.id, reason, price, event_time=at, source=source))


def _state(db_session, t):
    db_session.expire_all()
    row = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    evs = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()
    return row, evs


@pytest.mark.parametrize("reason,event,price", EVENTS)
def test_on_the_boundary_candle_live_writes_and_replay_does_not(db_session, life, reason, event, price):
    r = _watch(db_session, 93001 + (reason == "TARGET_REACHED"))
    _go(life, r, reason, price, MARKER, "REPLAY")
    row, evs = _state(db_session, r)
    assert row.status == UserTradeStatus.WATCHLIST and evs == []                  # the replay never owns the marker instant
    live = _watch(db_session, 93011 + (reason == "TARGET_REACHED"))
    _go(life, live, reason, price, MARKER, "LIVE")
    row, evs = _state(db_session, live)
    assert row.status == UserTradeStatus.CANCELLED and [e.event_type for e in evs] == [event]


@pytest.mark.parametrize("reason,event,price", EVENTS)
def test_one_tick_before_the_boundary_replay_writes_and_live_does_not(db_session, life, reason, event, price):
    r = _watch(db_session, 93021 + (reason == "TARGET_REACHED"))
    _go(life, r, reason, price, MARKER - US, "REPLAY")
    row, evs = _state(db_session, r)
    assert row.status == UserTradeStatus.CANCELLED and [e.event_type for e in evs] == [event]
    live = _watch(db_session, 93031 + (reason == "TARGET_REACHED"))
    _go(life, live, reason, price, MARKER - US, "LIVE")
    row, evs = _state(db_session, live)
    assert row.status == UserTradeStatus.WATCHLIST and evs == []                  # live never owns an instant before the marker


@pytest.mark.parametrize("source", ["REPLAY", "LIVE"])
def test_one_tick_after_the_boundary_only_live_writes(db_session, life, source):
    t = _watch(db_session, 93041 + (source == "LIVE"))
    _go(life, t, "STOP_TOUCHED", D("90"), MARKER + US, source)
    row, evs = _state(db_session, t)
    assert (row.status == UserTradeStatus.CANCELLED) == (source == "LIVE") and len(evs) == (source == "LIVE")


@pytest.mark.parametrize("source", ["REPLAY", "LIVE"])
def test_without_a_marker_either_side_may_write(db_session, life, source):
    t = _watch(db_session, 93051 + (source == "LIVE"), marker=None)
    _go(life, t, "STOP_TOUCHED", D("90"), MARKER, source)
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and len(evs) == 1


def test_a_plain_live_tick_without_an_event_time_ignores_the_marker(db_session, life):
    """The existing live call (no event_time) is unchanged: it is a tick at 'now', always after a past marker."""
    t = _watch(db_session, 93060)
    asyncio.run(life.process_watch_terminal_event(t.id, "STOP_TOUCHED", D("90")))
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and len(evs) == 1 and evs[0].event_key is None


def test_a_replayed_event_carries_its_own_time_and_a_deterministic_key(db_session, life):
    t = _watch(db_session, 93070)
    at = MARKER - timedelta(minutes=5)
    _go(life, t, "TARGET_REACHED", D("110"), at, "REPLAY")
    row, evs = _state(db_session, t)
    e = evs[0]
    assert e.event_timestamp.replace(tzinfo=timezone.utc) == at and row.closed_at.replace(tzinfo=timezone.utc) == at
    assert e.event_data["at"] == at.isoformat() and e.event_key == LifecycleService.event_key(t.id, "WATCH_TARGET_REACHED", at)


def test_an_already_stored_event_key_stops_the_write_without_changing_the_item(db_session, life):
    t = _watch(db_session, 93080)
    at = MARKER - timedelta(minutes=5)
    assert LifecycleService.add_keyed_event(db_session, t, "WATCH_STOP_TOUCHED", at, {}) is True
    db_session.commit()
    _go(life, t, "STOP_TOUCHED", D("90"), at, "REPLAY")
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.WATCHLIST and len(evs) == 1


def test_a_naive_event_time_is_read_as_utc(db_session, life):
    t = _watch(db_session, 93090)
    _go(life, t, "STOP_TOUCHED", D("90"), (MARKER - US).replace(tzinfo=None), "REPLAY")
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and len(evs) == 1


def test_an_unknown_source_is_refused(db_session, life):
    t = _watch(db_session, 93091)
    with pytest.raises(ValueError):
        _go(life, t, "STOP_TOUCHED", D("90"), MARKER, "SOMEONE")
    assert _state(db_session, t)[0].status == UserTradeStatus.WATCHLIST


def test_a_replay_without_its_own_event_time_is_refused(db_session, life):
    t = _watch(db_session, 93092)
    with pytest.raises(ValueError):
        asyncio.run(life.process_watch_terminal_event(t.id, "STOP_TOUCHED", D("90"), source="REPLAY"))
    assert _state(db_session, t)[0].status == UserTradeStatus.WATCHLIST


def test_the_migration_is_additive_and_chained():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261208d_add_user_trade_replay_marker.py").read_text()
    up = text.split("def upgrade")[1].split("def downgrade")[0]
    assert 'down_revision = "20261208c_add_user_trade_event_key"' in text
    assert 'add_column("user_trades", sa.Column("replay_marker_at", sa.DateTime(timezone=True), nullable=True))' in up
    assert "create_index" not in up and "execute" not in up and "server_default" not in up
