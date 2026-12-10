"""A real G6 run with zero candles at ingest, then a real personal callback and replay evaluator."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
from capitalguard.infrastructure.db.models import HistoricalMarketEvidence, HistoricalReplayRun, HistoricalSignal, HistoricalSignalEvent, UserTrade
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_g6_annual_macro_replay import AdaptiveFakeProvider, _setup, c
from tests.test_p1_unified_activation_20261206 import _analyst
from tests.test_personal_retro_20261209 import _Prov, world  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401
from tests.test_watch_button_historical_card_20261208 import _batch
from tests.test_watch_first_caller_20261208 import _svc

PUBLISHED = datetime(2025, 1, 1, 13, 8, 5, tzinfo=timezone.utc)
MIN = timedelta(minutes=1)
FIRST = PUBLISHED.replace(second=0) + MIN
PRESS = datetime(2025, 1, 1, 13, 11, 37, tzinfo=timezone.utc)


def _exercise(world, monkeypatch, candles, press=PRESS, change=None, published=PUBLISHED, pending_state="PENDING_ORDER", offer_change=None, stored_event=False, foreign_signal=False, initial_seconds=23):
    s, life = world
    signal, bridge = _setup(s)
    signal.decision_timestamp = published
    signal.entry, signal.stop_loss = Decimal(100), Decimal(90)
    signal.targets = [{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}]
    result = HistoricalMarketReplayService().replay_g6(
        s, signal_id=signal.id, materialization_id=bridge.id, start=published,
        replay_end=published + timedelta(seconds=initial_seconds), provider=AdaptiveFakeProvider([], []))
    row = result["run"]
    assert (row.status, row.coverage_status, row.coverage_ratio, row.actual_start, row.actual_end) == (
        "COMPLETED", "PARTIAL_WINDOW", 0, None, None)
    uid = signal.id
    item = {"replay_run_id": row.id, "lifecycle_status": pending_state}
    if change:
        for name, value in change.items():
            setattr(row, name, value)
    offer = {"reading": {"asset": signal.asset, "side": signal.side, "entry": str(signal.entry),
                         "stop_loss": str(signal.stop_loss), "targets": signal.targets, "market": "Futures"},
             "published_at": published.isoformat(), "channel": {"id": -100555, "title": "C"},
             "raw_text": "t", "run": h._run_for_offer(s, item)}
    if offer_change:
        offer.update(offer_change)
    if foreign_signal:
        other = HistoricalSignal(public_ref="foreign-signal", evidence_id=signal.evidence_id, asset=signal.asset,
                                 side=signal.side, entry=signal.entry, stop_loss=signal.stop_loss, targets=signal.targets,
                                 decision_timestamp=published, market=signal.market)
        s.add(other)
        s.flush()
        offer["run"]["signal_id"] = other.id
    if stored_event:
        s.add(HistoricalSignalEvent(signal_id=row.signal_id, replay_run_id=row.id, event_type="ACTIVATED",
                                    event_timestamp=published, dedup_key="fresh-existing"))
    assert offer["run"]["coverage_end"] is None
    user, _ = _analyst(s, 889980)
    b = _batch(s, user, offer=offer)
    _Prov.candles = candles

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return press

    monkeypatch.setattr(h, "datetime", Clock)
    svc = _svc()
    svc.lifecycle_service = life
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *args: svc)
    before = (s.query(HistoricalReplayRun).count(), s.query(HistoricalSignalEvent).count(), s.query(HistoricalMarketEvidence).count())
    q = MagicMock()
    q.answer, q.edit_message_reply_markup, q.message.reply_text = AsyncMock(), AsyncMock(), AsyncMock()
    asyncio.run(h._personal_press(q, MagicMock(), s, user, b.id))
    s.commit()
    assert before == (s.query(HistoricalReplayRun).count(), s.query(HistoricalSignalEvent).count(), s.query(HistoricalMarketEvidence).count())
    assert row.actual_end is None and row.signal_id == uid  # no fabricated stored coverage
    return s, q.message.reply_text.await_args.args[0]


def test_late_press_replays_and_creates_one_personal_trade(world, monkeypatch):
    s, text = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN), c(FIRST + 2 * MIN, low=80)])
    row = s.query(UserTrade).one()
    assert row.is_personal and row.activated_at.replace(tzinfo=timezone.utc) == FIRST
    assert row.replay_marker_at.replace(tzinfo=timezone.utc) == PRESS.replace(second=0)
    assert _Prov.calls == [(FIRST, PRESS.replace(second=0))]
    assert "بأثر رجعي" in text


@pytest.mark.parametrize("case", ["no_full_minute", "missing_minute", "off_grid"])
def test_incomplete_window_is_refused_with_its_own_reason(world, monkeypatch, case):
    if case == "no_full_minute":
        s, text = _exercise(world, monkeypatch, [], press=FIRST + timedelta(seconds=40))
        assert _Prov.calls == [] and "شمعة دقيقة مكتملة بعد نشر" in text
    else:
        candles = [c(FIRST), c(FIRST + MIN + timedelta(seconds=1))] if case == "off_grid" else [c(FIRST)]
        s, text = _exercise(world, monkeypatch, candles)
        assert "ثقب في بيانات" in text
    assert not s.query(UserTrade).count()


@pytest.mark.parametrize(("change", "reason"), [({"coverage_status": "GAPPED"}, "فجوة"),
    ({"coverage_status": "UNAVAILABLE"}, "غير متاحة"), ({"coverage_ratio": 0.5}, "غير مكتملة"),
    ({"window_end": PUBLISHED + 2 * MIN}, "غير مكتملة"), ({"window_end": PUBLISHED}, "غير مكتملة"),
    ({"status": "FAILED"}, "غير مكتملة"), ({"interval": "5m"}, "غير مكتملة"),
    ({"coverage_status": "FULL"}, "غير مكتملة"), ({"actual_start": PUBLISHED}, "غير مكتملة")])
def test_damaged_or_nonfresh_run_is_not_restarted(world, monkeypatch, change, reason):
    s, text = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN)], change=change)
    assert not s.query(UserTrade).count() and not _Prov.calls and reason in text


def test_stop_seen_by_the_existing_evaluator_blocks_adoption(world, monkeypatch):
    s, text = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN, low=85)])
    assert not s.query(UserTrade).count() and "لُمس وقف" in text


def test_on_grid_publication_uses_its_own_minute(world, monkeypatch):
    published = FIRST - MIN
    s, _ = _exercise(world, monkeypatch, [c(published), c(FIRST), c(FIRST + MIN)], published=published)
    row = s.query(UserTrade).one()
    assert row.activated_at.replace(tzinfo=timezone.utc) == published
    assert _Prov.calls == [(published, PRESS.replace(second=0))]


def test_provider_failure_names_the_missing_data(world, monkeypatch):
    def fail(self, **kwargs):
        raise RuntimeError("test provider outage")

    monkeypatch.setattr(_Prov, "fetch_with_coverage", fail)
    s, text = _exercise(world, monkeypatch, [])
    assert not s.query(UserTrade).count() and "تعذر جلب بيانات" in text


@pytest.mark.parametrize("kw", [
    {"pending_state": "ACTIVE_POSITION"}, {"offer_change": {"published_at": (PUBLISHED - MIN).isoformat()}},
    {"foreign_signal": True}, {"stored_event": True},
])
def test_fresh_fallback_requires_the_same_unstarted_run(world, monkeypatch, kw):
    s, _ = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN)], **kw)
    assert not s.query(UserTrade).count() and not _Prov.calls


def test_empty_window_over_one_minute_can_still_be_rechecked(world, monkeypatch):
    # 13:08:05 to 13:09:15 is 70 seconds but 13:09's first eligible candle closes at 13:10.
    s, _ = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN)], initial_seconds=70)
    assert s.query(UserTrade).one().activated_at.replace(tzinfo=timezone.utc) == FIRST


def test_empty_window_at_first_eligible_close_is_missing_data(world, monkeypatch):
    s, text = _exercise(world, monkeypatch, [c(FIRST), c(FIRST + MIN)], initial_seconds=115)
    assert not s.query(UserTrade).count() and not _Prov.calls and "غير مكتملة" in text
