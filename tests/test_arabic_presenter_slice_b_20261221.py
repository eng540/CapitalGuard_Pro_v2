"""Slice B (inventory items 3-7): Arabic presenter, no fabricated refs/raw enums.

The shared display_presentation module is owned by a parallel path; these
tests assert only the contract used here (qualified ref or «المرجع غير متاح»,
Arabic labels without the raw enum/mode), not its exact label wording.
"""
import asyncio
import inspect
import types
from datetime import datetime, timezone
from decimal import Decimal

import pytest

UNAVAILABLE = "المرجع غير متاح"
QUALIFIED_TRADE = "TRD-" + "A" * 26
QUALIFIED_BATCH = "HIMP-" + "B" * 24


def _rec(**kw):
    base = dict(id=777, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
                created_at=datetime(2026, 12, 1, tzinfo=timezone.utc), public_ref=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_pending_reminder_never_prints_row_id_or_english():
    from capitalguard.application.services import pending_reminder_service as prs

    text = prs.reminder_text([_rec(), _rec(id=778, public_ref="REC-" + "C" * 26)])
    assert "#777" not in text and "#778" not in text
    assert UNAVAILABLE in text and "REC-" + "C" * 26 in text
    assert "Awareness" not in text and "pending since" not in text and "entry" not in text
    assert "شراء LONG" in text

    cmd = prs.pending_command_text(_rec(), 1, 1, remaining=2)
    assert "#777" not in cmd and "Pending recommendation" not in cmd and "Cancel" not in cmd


def test_tracked_reminder_never_prints_row_id_or_raw_status():
    from capitalguard.application.services import pending_reminder_service as prs

    trade = types.SimpleNamespace(
        id=55, asset="ETHUSDT", side="SHORT", tracking_kind="WATCH", status="WATCHLIST",
        original_published_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        created_at=datetime(2026, 11, 1, tzinfo=timezone.utc), public_ref=None,
    )
    text = prs.tracked_reminder_text([trade])
    assert "#55" not in text and "WATCHLIST" not in text and "Awareness" not in text
    assert UNAVAILABLE in text and "بيع SHORT" in text


def test_batch_summary_shows_qualified_ref_or_unavailable_never_numeric_id():
    # F face: no batch reference at all on the face — neither qualified,
    # raw, nor numeric/internal; identity stays in the record.
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary

    numeric = build_batch_summary(
        {"review_state": "DRY_RUN", "review_batch_id": 4242}, contract={"unavailable": True})
    assert "4242" not in numeric.text and "مرجع" not in numeric.text

    qualified = build_batch_summary(
        {"review_state": "DRY_RUN", "review_batch_ref": QUALIFIED_BATCH},
        contract={"unavailable": True})
    assert QUALIFIED_BATCH not in qualified.text and "مرجع" not in qualified.text


def test_log_review_text_is_arabic_without_raw_enum():
    from capitalguard.interfaces.telegram import log_handler

    text = log_handler._review_text({
        "asset": "BTCUSDT", "side": "SHORT", "entry": "100", "stop_loss": "110",
        "targets": [{"price": "90", "close_percent": 100}],
    })
    assert "WATCHLIST" not in text and "DIRECT_INPUT" not in text
    assert "بيع SHORT" in text


@pytest.mark.asyncio
async def test_log_success_with_fabricated_refs_shows_unavailable(monkeypatch):
    from capitalguard.interfaces.telegram import log_handler

    class _Trade:
        async def create_trade_from_forwarding_async(self, **kw):
            return {"success": True, "trade_id": 123, "display_ref": "TRD-123",
                    "public_ref": None, "status": "WATCHLIST"}

    monkeypatch.setattr(log_handler, "get_service", lambda *a, **k: _Trade())
    sent = {}

    class _Query:
        data = "log:confirm:abcdefghijkl"

        async def answer(self):
            pass

        async def edit_message_text(self, text, **kw):
            sent["text"] = text

    context = types.SimpleNamespace(user_data={log_handler.LOG_DRAFT_KEY: {
        "token": "abcdefghijkl" + "x" * 20, "trade_data": {"source_type": "DIRECT_INPUT"},
        "raw_text": "BTCUSDT LONG 100 90 110",
    }})
    update = types.SimpleNamespace(callback_query=_Query())
    user = types.SimpleNamespace(telegram_user_id=9)
    await inspect.unwrap(log_handler.log_confirmation_handler)(
        update, context, db_session=object(), db_user=user)
    assert "TRD-123" not in sent["text"] and UNAVAILABLE in sent["text"]
    assert "UserTrade" not in sent["text"] and "WATCHLIST" not in sent["text"]


@pytest.mark.asyncio
async def test_lifecycle_private_notice_arabic_without_fabricated_identity():
    from capitalguard.application.services.lifecycle_service import LifecycleService

    svc = LifecycleService.__new__(LifecycleService)
    svc.repo = types.SimpleNamespace(get=lambda session, rid: None)
    captured = {}

    async def capture(user_id, text, session=None):
        captured["text"] = text

    svc._notify_user_trade_update = capture
    trade = types.SimpleNamespace(
        id=31, user_id=7, user=types.SimpleNamespace(user_code=None),
        trader_sequence=None, public_ref=None, source_recommendation_id=None,
        watched_channel=None, source_type="DIRECT_INPUT",
    )
    await svc._notify_trade_event(object(), trade, "▶️ تفعّلت الصفقة", "الأصل: BTCUSDT", mode="AUTO")
    text = captured["text"]
    assert "USR-000007" not in text and "TRD-31" not in text and UNAVAILABLE in text
    assert "UserTrade" not in text and "Trader Log" not in text and "AUTO" not in text


@pytest.mark.asyncio
async def test_scalar_tracking_success_arabic_without_fabricated_source_ref(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    async def authorize(*a, **kw):
        return types.SimpleNamespace(source=types.SimpleNamespace(recommendation_id=88))

    class _Trade:
        async def create_trade_from_recommendation(self, *a, **kw):
            return {"success": True, "asset": "BTCUSDT", "status": "WATCHLIST",
                    "display_ref": None, "public_ref": QUALIFIED_TRADE,
                    "source_public_ref": None, "source_analyst_code": None,
                    "channel_code": None}

    monkeypatch.setattr(c, "authorize_scalar_source", authorize)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: _Trade())
    sent = {}

    async def reply_menu(update, context, text, **kw):
        sent["text"] = text

    monkeypatch.setattr(c, "_reply_with_menu", reply_menu)
    actor = 12345
    update = types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=actor),
        effective_chat=types.SimpleNamespace(type="private", id=actor),
        effective_message=types.SimpleNamespace(),
    )
    account = types.SimpleNamespace(telegram_user_id=actor, is_active=True,
                                    user_type=c.UserType.TRADER)
    await c._start_linked_scalar_monitor(update, types.SimpleNamespace(bot=object()),
                                         object(), "track_5", account)
    text = sent["text"]
    assert "REC-88" not in text and UNAVAILABLE in text and QUALIFIED_TRADE in text
    assert "Tracking Started" not in text and "WATCHLIST" not in text
    assert "Analyst Signal" not in text and "Channel not resolved" not in text


@pytest.mark.asyncio
async def test_events_title_and_lines_arabic_without_row_id_or_raw_event(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    class _Audit:
        def get_user_trade_events_for_user(self, *a, **kw):
            return [{"type": "ACTIVATED", "timestamp": "2026-12-21 00:00 UTC",
                     "data": {"mode": "AUTO"}}]

    monkeypatch.setattr(c, "get_service", lambda *a, **k: _Audit())
    monkeypatch.setattr(c, "_resolve_events_target", lambda *a, **k: 42)
    sent = []

    async def reply(message, text, *, result=False):
        sent.append(text)

    monkeypatch.setattr(c, "_events_reply", reply)

    class _Query:
        def filter(self, *a):
            return self

        def scalar(self):
            return None

    session = types.SimpleNamespace(query=lambda *a: _Query())
    user = types.SimpleNamespace(user_type=c.UserType.TRADER, telegram_user_id=9, id=3)
    update = types.SimpleNamespace(message=object(),
                                   effective_chat=types.SimpleNamespace(type="private"))
    await inspect.unwrap(c.events_cmd)(update, types.SimpleNamespace(args=["42"]),
                                       db_session=session, db_user=user)
    text = "\n".join(sent)
    assert "#42" not in text and "UserTrade" not in text and "Events" not in text
    assert "ACTIVATED" not in text and "AUTO" not in text and UNAVAILABLE in text


@pytest.mark.asyncio
async def test_historical_decision_receipt_arabic_without_batch_id_or_raw_status(monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    batch = types.SimpleNamespace(id=64, batch_ref=QUALIFIED_BATCH, status="DRY_RUN")

    class _Service:
        def apply_preview_decision(self, *a, **kw):
            return batch

    monkeypatch.setattr(h, "HistoricalForwardingService", _Service)
    sent = {}

    class _Message:
        async def reply_text(self, text, **kw):
            sent["text"] = text

    class _Query:
        data = "hist_preview:64:TRACK_ONLY"
        message = _Message()

        async def answer(self, *a, **kw):
            pass

        async def edit_message_reply_markup(self, **kw):
            pass

    # Callback prefix is part of the transport contract; use the real one.
    _Query.data = f"{h.PREVIEW_ACTION_PREFIX}:64:TRACK_ONLY"
    update = types.SimpleNamespace(callback_query=_Query())
    user = types.SimpleNamespace(id=4)
    await inspect.unwrap(h.historical_preview_decision_callback)(
        update, types.SimpleNamespace(), db_session=object(), db_user=user)
    text = sent["text"]
    assert "batch_id" not in text and "64" not in text and "DRY_RUN" not in text
    assert QUALIFIED_BATCH in text and "Replay" not in text
