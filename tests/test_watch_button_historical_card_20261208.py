"""M3: the WATCH button on the historical result card (the live forward path), behind WATCH_CREATION_ENABLED.
Real writer, real dedup ledger, real batch row. Only the Telegram query object and the service getter are stand-ins."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.infrastructure.db.models import HistoricalImportBatch, UserTrade
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_leverage_input_20261207 import _FWD_DATA
from tests.test_watch_first_caller_20261208 import _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

T0 = datetime(2026, 12, 8, 0, 25, 37, tzinfo=timezone.utc)
READING = {"asset": "ETHUSDT", "side": "LONG", "entry": "3000", "stop_loss": "2900",
           "targets": [{"price": "3100", "close_percent": 0}, {"price": "3200", "close_percent": 0}], "market": "Futures"}


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("WATCH_CREATION_ENABLED", "1")


def _batch(s, user, offer="default", status="DRY_RUN"):
    meta = {}
    if offer == "default":
        offer = {"reading": dict(READING), "published_at": T0.isoformat(), "channel": {"id": -100555, "title": "C"}, "raw_text": "t"}
    if offer is not None:
        meta["watch_offer"] = offer
    b = HistoricalImportBatch(batch_ref=f"b-{user.id}-{id(meta)}", source_kind="TELEGRAM_FORWARD", requested_by_user_id=user.id,
                              status=status, manifest_hash="x", metadata_json=meta)
    s.add(b)
    s.commit()
    return b


def _press(monkeypatch, s, user, batch_id):
    svc = _svc()
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *a, **k: svc)
    q = MagicMock()
    q.answer = AsyncMock()
    q.edit_message_reply_markup = AsyncMock()
    q.message.reply_text = AsyncMock()
    asyncio.run(h._watch_press(q, MagicMock(), s, user, batch_id))
    return q


def test_press_creates_one_watch_row_and_records_it(registry, flag_on, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 882001)
    b = _batch(s, u)
    q = _press(monkeypatch, s, u, b.id)
    row = s.query(UserTrade).one()
    assert row.tracking_kind == "WATCH" and row.original_published_at.replace(tzinfo=timezone.utc) == T0
    s.refresh(b)
    assert b.metadata_json["watch_result"]["trade_id"] == row.id and b.status == "DRY_RUN"
    q.edit_message_reply_markup.assert_awaited_once()


def test_a_second_press_creates_nothing(registry, flag_on, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 882002)
    b = _batch(s, u)
    _press(monkeypatch, s, u, b.id)
    q = _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).count() == 1
    assert "سبقت" in q.answer.await_args.args[0]


def test_a_missing_publish_time_is_refused_with_its_code(registry, flag_on, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 882003)
    b = _batch(s, u, offer={"reading": dict(READING), "published_at": None, "channel": None, "raw_text": "t"})
    q = _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).count() == 0
    assert "وقت نشر" in q.message.reply_text.await_args.args[0]
    s.refresh(b)
    assert "watch_result" not in b.metadata_json


def test_only_the_requester_can_press(registry, flag_on, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 882004)
    other, _ = _analyst(s, 882005)
    b = _batch(s, u)
    q = _press(monkeypatch, s, other, b.id)
    assert s.query(UserTrade).count() == 0 and q.answer.await_args.kwargs.get("show_alert") is True


def test_no_offer_means_no_creation(registry, flag_on, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 882006)
    b = _batch(s, u, offer=None)
    _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).count() == 0


def test_flag_off_press_creates_nothing(registry, monkeypatch):
    monkeypatch.delenv("WATCH_CREATION_ENABLED", raising=False)
    s = registry()
    u, _ = _analyst(s, 882007)
    b = _batch(s, u)
    q = _press(monkeypatch, s, u, b.id)
    assert s.query(UserTrade).count() == 0 and "غير مفعّلة" in q.message.reply_text.await_args.args[0]


def _offer(s, data, **kw):
    return h._watch_offer_for_single_card(s, [(data, {"metadata": {"source_message_timestamp": T0}}, "PARSED")], "Src")


def test_offer_only_with_flag_and_complete_reading(registry, monkeypatch):
    s = registry()
    data = dict(READING, semantic_status="SUCCESS")
    monkeypatch.delenv("WATCH_CREATION_ENABLED", raising=False)
    assert _offer(s, data) is None                                   # flag off: the card is unchanged
    monkeypatch.setenv("WATCH_CREATION_ENABLED", "1")
    o = _offer(s, data)
    assert o["reading"]["asset"] == "ETHUSDT" and o["published_at"] == T0.isoformat()
    assert _offer(s, dict(data, side="SIDEWAYS")) is None            # unusable reading: no button
    assert h._watch_offer_for_single_card(s, [], "Src") is None      # not a single card: no button


def test_the_card_shows_the_watch_button_only_when_offered():
    on = build_single_result_card(dict(READING), allowed_actions=["WATCH", "DISMISS"],
                                  callback_data_factory=lambda a: f"historical-preview:1:{a}")
    off = build_single_result_card(dict(READING), allowed_actions={"DISMISS"},
                                   callback_data_factory=lambda a: f"historical-preview:1:{a}")
    data = lambda v: [b.callback_data for r in v.reply_markup.inline_keyboard for b in r]
    assert data(on) == ["historical-preview:1:WATCH", "historical-preview:1:DISMISS"]
    assert data(off) == ["historical-preview:1:DISMISS"]
