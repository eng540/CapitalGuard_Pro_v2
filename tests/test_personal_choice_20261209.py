"""M3 (v4.1 4d-1, lines 254-259): the explicit PERSONAL choice on the result card. Real writer, real batch row, real gate; only the Telegram query,
the service getter and (where stated) the gap walk are stand-ins. The clock is frozen with fa.END (see test_follow_adopts_run_20261208)."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

import tests.test_follow_adopts_run_20261208 as fa
from tests.test_follow_adopts_run_20261208 import _fresh_end  # noqa: F401  (autouse: the press clock and fa.END are frozen together)
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_watch_button_historical_card_20261208 import READING, _batch
from tests.test_watch_first_caller_20261208 import _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


@pytest.fixture(autouse=True)
def _open_gap(monkeypatch):
    """The gap is ALWAYS walked now (M3 retro). These tests are about the choice, not the walk (test_personal_retro_20261209 uses real candles):
    the walk answers OPEN unless a test installs its own."""
    async def open_(*a, **k):
        return {"status": "OPEN", "tp_events": []}
    monkeypatch.setattr(h, "_follow_gap_verdict", open_)


def _offer(age=30, reading=None, run=None):
    published = fa.NOW0 - timedelta(seconds=age)
    return {"reading": dict(reading or READING), "published_at": published.isoformat(), "channel": {"id": -100555, "title": "C"}, "raw_text": "t",
            "run": run if run is not None else {"signal_id": 5, "replay_run_id": 9, "coverage_end": fa.END.isoformat(), "lifecycle_status": "ACTIVE_POSITION"}}


def _call(monkeypatch, fn, s, user, batch_id):
    svc = _svc()
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *a, **k: svc)
    q = MagicMock()
    q.answer, q.edit_message_reply_markup, q.message.reply_text = AsyncMock(), AsyncMock(), AsyncMock()
    q.message.text_html = None
    asyncio.run(fn(q, MagicMock(), s, user, batch_id))
    return q


def _texts(q):
    return " | ".join(str(c.args[0]) for c in q.message.reply_text.await_args_list)


def test_a_fresh_open_card_becomes_one_personal_pending_row(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886001)
    b = _batch(s, u, offer=_offer())
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    row = s.query(UserTrade).one()
    assert row.status == UserTradeStatus.PENDING_ACTIVATION and row.is_personal and row.tracking_kind is None
    s.refresh(b)
    assert b.metadata_json["personal_result"]["trade_id"] == row.id and "صفقة شخصية" in _texts(q)


def test_nothing_is_created_before_a_press_and_a_second_press_creates_nothing(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886002)
    b = _batch(s, u, offer=_offer())
    assert s.query(UserTrade).count() == 0
    _call(monkeypatch, h._personal_press, s, u, b.id)
    q2 = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 1
    assert "سبق" in q2.answer.await_args.args[0]


def test_the_180s_limit_is_gone_a_young_open_card_is_created_and_a_missing_publish_time_is_refused(registry, monkeypatch):
    """Owner ruling (telegram 84812751): the criterion is a recommendation still open with a fresh simulation, not the post's age —
    bounded by the policy slice A windows: 12 h eligibility from the publish time and 30-minute card validity."""
    s = registry()
    u, _ = _analyst(s, 886003)
    b = _batch(s, u, offer=_offer(age=3600))
    _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).one().status == UserTradeStatus.PENDING_ACTIVATION
    assert h.personal_staleness(fa.NOW0 - timedelta(days=3), fa.NOW0) == "ELIGIBILITY_EXPIRED" and h.personal_staleness(None, fa.NOW0) == "PUBLISH_TIME_MISSING"


def test_the_gate_refuses_when_the_walk_finds_the_end_or_cannot_check_the_gap(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886004)
    old_end = (fa.NOW0 - timedelta(minutes=5)).replace(second=0, microsecond=0)
    run = {"signal_id": 5, "replay_run_id": 9, "coverage_end": old_end.isoformat(), "lifecycle_status": "ACTIVE_POSITION"}
    b = _batch(s, u, offer=_offer(run=run))
    async def ended(*a, **k):
        return {"status": "ENDED"}
    monkeypatch.setattr(h, "_follow_gap_verdict", ended)
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0 and "انتهت" in _texts(q)
    async def unchecked(*a, **k):
        return None
    monkeypatch.setattr(h, "_follow_gap_verdict", unchecked)
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0 and "المحاكاة" in _texts(q)
    async def still_open(*a, **k):
        return {"status": "OPEN", "tp_events": []}
    monkeypatch.setattr(h, "_follow_gap_verdict", still_open)
    _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).one().status == UserTradeStatus.PENDING_ACTIVATION


def test_a_card_with_no_run_is_refused_by_the_gate(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886005)
    b = _batch(s, u, offer=_offer(run={"signal_id": None, "replay_run_id": None, "coverage_end": None, "lifecycle_status": "ACTIVE_POSITION"}))
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0 and "المحاكاة" in _texts(q)


def test_one_choice_per_card_watch_then_personal_and_personal_then_watch(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886006)
    b = _batch(s, u, offer=_offer())
    fa._press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).one().tracking_kind == "WATCH"
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 1 and "سبقت" in q.answer.await_args.args[0]
    u2, _ = _analyst(s, 886007)
    b2 = _batch(s, u2, offer=_offer())
    _call(monkeypatch, h._personal_press, s, u2, b2.id)
    q2 = fa._press(monkeypatch, s, u2, b2.id)
    assert s.query(UserTrade).filter(UserTrade.user_id == u2.id).count() == 1 and "شخصية" in q2.answer.await_args.args[0]


def test_only_the_owner_of_the_batch_can_press(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886008)
    other, _ = _analyst(s, 886009)
    b = _batch(s, u, offer=_offer())
    q = _call(monkeypatch, h._personal_press, s, other, b.id)
    assert s.query(UserTrade).count() == 0 and q.answer.await_args.kwargs.get("show_alert") is True


def test_an_assumed_market_is_refused_and_has_no_button(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 886010)
    no_market = {k: v for k, v in READING.items() if k != "market"}
    b = _batch(s, u, offer=_offer(reading=no_market))
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0 and q.answer.await_args.kwargs.get("show_alert") is True


def test_the_card_offers_the_personal_button_beside_watch_with_no_default():
    view = build_single_result_card({}, temporal_route="LIVE_REVIEW", source_timestamp=None, source_title="S", internal_status="PARSED",
                                    allowed_actions=["WATCH", "PERSONAL", "DISMISS"], callback_data_factory=lambda a: f"hist:1:{a}")
    data = [b.callback_data for r in view.reply_markup.inline_keyboard for b in r]
    assert data == ["hist:1:WATCH", "hist:1:PERSONAL", "hist:1:DISMISS"]


def test_the_personal_button_is_absent_on_a_card_with_an_assumed_market():
    no_market = {k: v for k, v in READING.items() if k != "market"}
    assert h.watch_card_actions(_offer(reading=no_market)) == ["WATCH", "DISMISS"]
    assert h.watch_card_actions(_offer()) == ["WATCH", "PERSONAL", "DISMISS"]
    view = build_single_result_card({}, temporal_route="LIVE_REVIEW", source_timestamp=None, source_title="S", internal_status="PARSED",
                                    allowed_actions=h.watch_card_actions(_offer(reading=no_market)), callback_data_factory=lambda a: f"hist:1:{a}")
    assert "hist:1:PERSONAL" not in [b.callback_data for r in view.reply_markup.inline_keyboard for b in r]
