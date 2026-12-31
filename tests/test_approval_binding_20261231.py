"""سلامة الاعتماد 2026-12-31: الاعتماد يخص النسخة المعروضة على البطاقة المضغوطة نفسها.

A preview card binds the exact content version it displayed (digest recorded
per card message at send/re-render). Approving from a superseded, duplicate,
or silently-mutated card is refused server-side and that card is shown
expired; the signed review audience is the only publication audience; written
target shares match numerically (trailing zeros never read as unread).
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.ext import ConversationHandler

from capitalguard.application.services.correction_blockers import _level_blockers
from capitalguard.interfaces.telegram import conversation_handlers as ch
from capitalguard.interfaces.telegram import text_signal_handler as tsh

_UID = 9100999


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _preview(**over):
    p = tsh.new_preview_state(
        "SOLUSDT LONG LIMIT 59.32 58.92 59.72@50 60.12@50",
        {"asset": "SOLUSDT", "side": "LONG", "entry": "59.32", "stop_loss": "58.92",
         "targets": [{"price": "59.72", "close_percent": 50},
                     {"price": "60.12", "close_percent": 50}],
         "market": "Futures"},
        42, None)
    p["order_type"] = "LIMIT"
    p.update(over)
    return p


def _ctx(preview):
    return SimpleNamespace(user_data={tsh.PREVIEW_KEY: preview},
                           bot=SimpleNamespace(edit_message_text=AsyncMock(),
                                               edit_message_reply_markup=AsyncMock()))


def _cb(data, message_id=111):
    q = SimpleNamespace(
        data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(message_id=message_id, chat_id=_UID,
                                reply_html=AsyncMock(return_value=SimpleNamespace(message_id=888)),
                                delete=AsyncMock()),
        from_user=SimpleNamespace(id=_UID))
    upd = SimpleNamespace(callback_query=q, message=None, effective_message=q.message,
                          effective_user=SimpleNamespace(id=_UID),
                          effective_chat=SimpleNamespace(id=_UID, type="private"))
    return upd, q


def _approve(ctx, preview, message_id=111, monkeypatch=None):
    shown = []

    async def _show(update, context):
        shown.append(1)
        return ch.AWAITING_REVIEW

    if monkeypatch is not None:
        monkeypatch.setattr(ch, "show_review_card", _show)
    upd, q = _cb(f"txtrec:ok:{preview['pid']}", message_id)
    result = asyncio.run(_unwrap(ch.text_signal_approve_entry)(
        upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    return result, q, shown


# ---- written shares: numeric forms, never a false "unread" ----

@pytest.mark.parametrize("raw,prices", [
    ("TP1 60.10 @50%\nTP2 62.55 @50%", ["60.10", "62.55"]),
    ("TP1 61000.0 @50%\nTP2 62000 @50%", ["61000", "62000"]),
    ("TP1 ٦٠٫١٠ @٥٠٪\nTP2 62.55 @50%", ["60.10", "62.55"]),
    ("TP1 61,000.00 @50%\nTP2 62,000 @50%", ["61000", "62000"]),
])
def test_written_shares_trailing_zero_price_is_read_as_written(raw, prices):
    entry = Decimal(prices[0]) - 2
    preview = {"raw_text": raw, "side": "LONG", "order_type": "LIMIT",
               "entry": entry, "stop_loss": entry - 1,
               "targets": [{"price": Decimal(p), "close_percent": 50} for p in prices]}
    assert _level_blockers(preview) == []


def test_written_shares_genuine_mismatch_still_blocks():
    preview = {"raw_text": "TP1 60.10 @60%\nTP2 62.55 @40%", "side": "LONG",
               "order_type": "LIMIT", "entry": Decimal("59"), "stop_loss": Decimal("58"),
               "targets": [{"price": Decimal("60.10"), "close_percent": 50},
                           {"price": Decimal("62.55"), "close_percent": 50}]}
    assert any("لم تُقرأ" in b for b in _level_blockers(preview))


# ---- approval binds the displayed version ----

def test_approve_unmutated_displayed_card_seeds_that_draft(monkeypatch):
    p = _preview()
    tsh.record_displayed_version(p, 111)
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, monkeypatch=monkeypatch)
    assert result == ch.AWAITING_REVIEW and shown
    assert ctx.user_data[ch.DRAFT_KEY]["asset"] == "SOLUSDT"


def test_approve_after_silent_mutation_is_refused_and_card_expired(monkeypatch):
    p = _preview()
    tsh.record_displayed_version(p, 111)
    p["entry"] = "58.00"  # mutated after display, card never re-rendered
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data
    assert q.edit_message_text.await_count >= 1  # pressed card shown expired


def test_two_concurrent_requests_older_card_cannot_approve_newer(monkeypatch):
    older = _preview()
    tsh.record_displayed_version(older, 111)
    newer = _preview(asset="XRPUSDT")
    tsh.record_displayed_version(newer, 222)
    ctx = _ctx(newer)  # newer request installed last, older card still visible
    result, q, shown = _approve(ctx, older, message_id=111, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data
    assert q.edit_message_text.await_count >= 1
    result, q, shown = _approve(ctx, newer, message_id=222, monkeypatch=monkeypatch)
    assert result == ch.AWAITING_REVIEW and shown
    assert ctx.user_data[ch.DRAFT_KEY]["asset"] == "XRPUSDT"


def test_duplicate_stale_card_refused_current_card_approves(monkeypatch):
    p = _preview()
    tsh.record_displayed_version(p, 111)
    p["entry"] = "59.00"
    tsh.record_displayed_version(p, 222)  # re-rendered on the current card only
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, message_id=111, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data
    result, q, shown = _approve(ctx, p, message_id=222, monkeypatch=monkeypatch)
    assert result == ch.AWAITING_REVIEW and shown
    assert str(ctx.user_data[ch.DRAFT_KEY]["entry"]) == "59.00"


def test_cancel_superseded_card_expires_even_when_first_edit_fails():
    newer = _preview(asset="XRPUSDT")
    ctx = _ctx(newer)
    upd, q = _cb("txtrec:no:deadbeef0000", message_id=111)
    q.edit_message_text = AsyncMock(side_effect=RuntimeError("not modified"))
    asyncio.run(_unwrap(tsh.text_signal_callback)(upd, ctx, db_user=SimpleNamespace(id=1)))
    # Fallback strips the buttons; the newer preview is untouched.
    assert q.edit_message_reply_markup.await_count >= 1
    assert ctx.user_data[tsh.PREVIEW_KEY] is newer


def test_guard_refuses_mutated_card_actions():
    p = _preview(review_only=True, source="forward",
                 channel_info={"id": -1001, "title": "C"},
                 review_actor=_UID, review_chat=_UID)
    tsh.record_displayed_version(p, 111)
    p["entry"] = "58.00"
    ctx = _ctx(p)
    upd, q = _cb(f"txtrec:cf:{p['pid']}", message_id=111)
    asyncio.run(_unwrap(tsh.text_signal_callback)(
        upd, ctx, db_session=MagicMock(), db_user=SimpleNamespace(id=1)))
    assert q.edit_message_text.await_count >= 1  # expired, never handed off


# ---- signed audience is the only publication audience (MARKET) ----

def test_market_publish_refuses_when_picker_moved_after_signed_card(monkeypatch):
    draft = {"token": "abcdef1234567890", "order_type": "MARKET",
             "asset": "SOLUSDT", "side": "LONG", "market": "Futures",
             "stop_loss": Decimal("58.92"),
             "targets": [{"price": Decimal("59.72"), "close_percent": 50}],
             "target_channel_ids": {-1001}}
    ctx = SimpleNamespace(user_data={
        ch.DRAFT_KEY: draft,
        ch.CHANNEL_PICKER_KEY: {-1002},  # picker moved after the signed card
        ch.LAST_ACTIVITY_KEY_CREATION: 10 ** 12})
    captured = {}

    async def _save(service, user_id, db_session, saved_draft):
        captured["channels"] = set(saved_draft["target_channel_ids"])
        return SimpleNamespace(id=7), {"activation_scheduled": True}

    monkeypatch.setattr(ch, "_save_reviewed_draft", _save)
    monkeypatch.setattr(ch, "get_service", lambda context, name, cls: SimpleNamespace())
    shown = []

    async def _show(update, context):
        shown.append(1)
        return ch.AWAITING_REVIEW

    monkeypatch.setattr(ch, "show_review_card", _show)
    upd, q = _cb("rec:publish:abcdef123456", message_id=333)
    asyncio.run(_unwrap(ch.review_handler)(upd, ctx, MagicMock(), SimpleNamespace(id=1)))
    # Neither the signed set nor the moved picker is published to; a fresh
    # signed card naming the new audience must be approved explicitly.
    assert captured == {} and shown
