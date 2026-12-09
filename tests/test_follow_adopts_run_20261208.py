"""PR3+M4: Follow adopts the historical run (single source). No second walk over the candles, no second result card.
Real writer, real batch row; only the Telegram query and the service getter are stand-ins."""
import asyncio

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_watch_button_historical_card_20261208 import READING, T0, _batch, _offer
from tests.test_watch_first_caller_20261208 import _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

NOW0 = datetime.now(timezone.utc)
END = (NOW0 - timedelta(seconds=30)).replace(second=0, microsecond=0)   # a fresh card: inside the gap threshold


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW0 if tz is not None else NOW0.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _fresh_end(monkeypatch):
    # The press clock is frozen together with END: a slow or loaded run can never push the press past the gap threshold.
    global NOW0, END
    NOW0 = datetime.now(timezone.utc)
    END = (NOW0 - timedelta(seconds=30)).replace(second=0, microsecond=0)
    monkeypatch.setattr(h, "datetime", _FrozenDatetime)
    yield


_UNSET = object()


def _run_offer(end=_UNSET):
    end = END.isoformat() if end is _UNSET else end
    return {"reading": dict(READING), "published_at": T0.isoformat(), "channel": {"id": -100555, "title": "C"}, "raw_text": "t",
            "run": {"signal_id": 5, "replay_run_id": 9, "coverage_end": end, "lifecycle_status": "ACTIVE_POSITION"}}


def _press(monkeypatch, s, user, batch_id, card_text=None):
    svc = _svc()
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *a, **k: svc)
    q = MagicMock()
    q.answer, q.edit_message_reply_markup, q.message.reply_text = AsyncMock(), AsyncMock(), AsyncMock()
    q.message.text_html = card_text
    asyncio.run(h._watch_press(q, MagicMock(), s, user, batch_id))
    return q


def test_follow_writes_the_runs_coverage_end_as_the_marker_and_nothing_replays(registry, monkeypatch):
    monkeypatch.setenv("FOLLOW_RESULT_MESSAGE", "confirm")
    s = registry()
    u, _ = _analyst(s, 883001)
    b = _batch(s, u, offer=_run_offer())
    q = _press(monkeypatch, s, u, b.id)
    row = s.query(UserTrade).one()
    assert row.status == UserTradeStatus.WATCHLIST and row.replay_marker_at.replace(tzinfo=timezone.utc) == END
    s.refresh(b)
    assert b.metadata_json["watch_result"]["boundary"] == END.isoformat()
    text = q.message.reply_text.await_args.args[0]
    assert str(row.id) in text and END.strftime("%Y-%m-%d %H:%M UTC") in text


def test_no_coverage_end_means_no_marker_and_live_starts_now(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 883002)
    b = _batch(s, u, offer=_run_offer(end=None))
    q = _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).one().replay_marker_at is None
    assert "من الآن" in q.message.reply_text.await_args.args[0]


def test_offer_without_run_key_is_still_accepted(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 883003)
    o = _run_offer()
    o.pop("run")
    b = _batch(s, u, offer=o)
    _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).one().replay_marker_at is None


def test_a_garbage_coverage_end_never_undoes_the_created_item(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 883004)
    b = _batch(s, u, offer=_run_offer(end="not-a-date"))
    _press(monkeypatch, s, u, b.id)
    row = s.query(UserTrade).one()
    assert row.replay_marker_at is None and row.status == UserTradeStatus.WATCHLIST


def test_default_sends_the_one_existing_result_card_once_after_the_confirmation(registry, monkeypatch):
    monkeypatch.delenv("FOLLOW_RESULT_MESSAGE", raising=False)
    s = registry()
    u, _ = _analyst(s, 883005)
    q = _press(monkeypatch, s, u, _batch(s, u, offer=_run_offer()).id, card_text="CARD")
    assert q.message.reply_text.await_count == 2 and q.message.reply_text.await_args.args[0] == "CARD"


def test_confirm_mode_sends_the_short_confirmation_only(registry, monkeypatch):
    monkeypatch.setenv("FOLLOW_RESULT_MESSAGE", "confirm")
    s = registry()
    u, _ = _analyst(s, 883006)
    q = _press(monkeypatch, s, u, _batch(s, u, offer=_run_offer()).id, card_text="CARD")
    assert q.message.reply_text.await_count == 1 and "CARD" not in q.message.reply_text.await_args.args[0]


def test_no_card_text_means_no_second_message_in_default_mode(registry, monkeypatch):
    monkeypatch.delenv("FOLLOW_RESULT_MESSAGE", raising=False)
    s = registry()
    u, _ = _analyst(s, 883008)
    q = _press(monkeypatch, s, u, _batch(s, u, offer=_run_offer()).id, card_text=None)
    assert q.message.reply_text.await_count == 1


def test_the_offer_carries_the_run_of_the_progression_item(registry):
    s = registry()
    item = {"signal_id": 5, "replay_run_id": 9, "coverage_end": END.isoformat(), "lifecycle_status": "ACTIVE_POSITION", "extra": 1}
    data = dict(READING, semantic_status="SUCCESS")
    o = h._watch_offer_for_single_card(s, [(data, {"metadata": {"source_message_timestamp": T0}}, "PARSED")], "Src", progression_item=item)
    assert o["run"] == {"signal_id": 5, "replay_run_id": 9, "coverage_end": END.isoformat(), "lifecycle_status": "ACTIVE_POSITION"}


def test_the_boundary_writer_refuses_a_second_marker_a_personal_row_and_a_closed_row(registry):
    s = registry()
    u, _ = _analyst(s, 883007)
    mk = lambda **k: UserTrade(user_id=u.id, asset="ETHUSDT", side="LONG", entry=3000, stop_loss=2900, targets=[{"price": "3100"}],
                               status=k.pop("status", UserTradeStatus.WATCHLIST), tracking_kind=k.pop("tk", "WATCH"), **k)
    a, p, c = mk(), mk(tk="PERSONAL"), mk(status=UserTradeStatus.CANCELLED)
    s.add_all([a, p, c])
    s.commit()
    f = LifecycleService.adopt_historical_run_boundary
    assert f(s, a.id, END) is True and f(s, a.id, END + timedelta(hours=1)) is False
    assert f(s, p.id, END) is False and f(s, c.id, END) is False and f(s, a.id, None) is False
    s.refresh(a)
    assert a.replay_marker_at.replace(tzinfo=timezone.utc) == END


def test_an_unknown_switch_value_falls_back_to_the_card_default(monkeypatch):
    for v in ("garbage", "", "CARD", " card "):
        monkeypatch.setenv("FOLLOW_RESULT_MESSAGE", v)
        assert h._repeat_result_card_enabled() is True
    monkeypatch.setenv("FOLLOW_RESULT_MESSAGE", " Confirm ")
    assert h._repeat_result_card_enabled() is False


def test_a_press_logs_item_gap_state_and_marker_only(monkeypatch, registry, caplog):
    s = registry()
    user, _ = _analyst(s, 885001)
    b = _batch(s, user, _run_offer())
    with caplog.at_level("INFO"):
        _press(monkeypatch, s, user, b.id)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Follow press:")]
    assert len(lines) == 1 and "gap_state=FRESH" in lines[0] and "marker=20" in lines[0] and "run_has_end=True" in lines[0]
    assert "BTCUSDT" not in lines[0] and "47000" not in lines[0]


def test_a_refused_adoption_logs_which_condition_refused_it(registry, caplog):
    from capitalguard.infrastructure.db.models import UserTrade as _UT
    s = registry()
    user, _ = _analyst(s, 885002)
    t = _UT(user_id=user.id, asset="BTCUSDT", side="LONG", entry=1, stop_loss=0.5, targets=[{"price": 2}], status=UserTradeStatus.WATCHLIST,
            tracking_kind="WATCH", original_published_at=T0, replay_marker_at=T0)
    s.add(t)
    s.commit()
    with caplog.at_level("INFO"):
        assert LifecycleService.adopt_historical_run_boundary(s, t.id, T0) is False
    msg = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Follow adopt refused")]
    assert len(msg) == 1 and "found=True" in msg[0] and "personal=False" in msg[0] and "marker_set=True" in msg[0]
