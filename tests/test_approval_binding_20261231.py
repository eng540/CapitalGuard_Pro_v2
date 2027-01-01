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


# ---- reviewer 19920/19926: unbound real card never passes; digest covers all ----

def test_restart_persisted_card_without_version_map_is_refused(monkeypatch):
    # Restart shape: conversations cleared, user/chat/bot/callback state
    # persisted — the old card's txtrec:ok handler starts again with a real
    # card_message_id but no recorded _card_versions. It must not approve.
    p = _preview(card_message_id=111)
    assert "_card_versions" not in p
    assert tsh.displayed_version_matches(p, 111) is False
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, message_id=111, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data
    assert q.edit_message_text.await_count >= 1  # pressed card shown expired


def test_callback_without_message_id_refused_when_card_exists(monkeypatch):
    p = _preview()
    tsh.record_displayed_version(p, 111)
    assert tsh.displayed_version_matches(p, None) is False
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, message_id=None, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data


def test_legacy_preview_never_sent_as_card_keeps_existing_gates(monkeypatch):
    # The fallback survives ONLY here: no card was ever sent for this
    # preview, so pid/freshness/blockers remain its gates and it approves.
    p = _preview()
    assert not p.get("card_message_id") and "_card_versions" not in p
    assert tsh.displayed_version_matches(p, None) is True
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, message_id=None, monkeypatch=monkeypatch)
    assert result == ch.AWAITING_REVIEW and shown
    assert ctx.user_data[ch.DRAFT_KEY]["asset"] == "SOLUSDT"


# Every field added to the digest: changing it alone after display refuses
# approval from that card. (field, base overrides, mutated value)
_DIGEST_MUTATIONS = [
    ("stop_direction", {"stop_close": "1h", "stop_direction": "BELOW"}, "ABOVE"),
    ("entry_unread", {}, True),
    ("unread_numbers", {}, ["61.5"]),
    ("stop_condition_unread", {}, True),
    ("entry_market_conflict", {}, "مستوى لا يتفق"),
    ("order_type_chosen", {}, True),
    ("order_type_inferred", {}, True),
    ("raw_text", {}, "SOLUSDT LONG LIMIT 59.32 58.92 59.72@60 60.12@40"),
    ("entry_note", {}, "ملاحظة دخول"),
    ("reading_source", {}, "local_fallback"),
    ("reader_failure", {}, "provider_down"),
    ("entry_market_source", {}, {"price": "59.00", "asset": "SOLUSDT"}),
    ("entry_resolved_from_market", {}, True),
    ("inferred", {}, {"side": True}),
    ("inference_notes", {}, ["استنتاج"]),
    ("inference_conflicts", {}, ["تعارض"]),
    ("values_edited", {}, True),
    ("channel_info", {}, {"id": -1001, "title": "C"}),
    ("message_id", {}, 999),
    ("message_date", {}, "2026-12-31T00:00:00+00:00"),
    ("source_message_id", {}, 555),
    ("original_source", {}, {"receipt_id": 7}),
    ("review_structure", {}, {"issues": [["MULTI_ENTRY", "entry"]]}),
    ("review_missing", {}, ["market"]),
    ("review_conflicts", {}, ["side"]),
    ("review_field_evidence", {}, {"entry": "text"}),
    ("review_market_resolution", {}, "Futures"),
    ("review_actor", {}, _UID),
    ("review_chat", {}, _UID),
    ("form_actor", {}, _UID),
    ("edit_batch_id", {}, 12),
    ("prior_values", {}, {"entry": "59.00"}),
]


@pytest.mark.parametrize("field,base,mutated", _DIGEST_MUTATIONS,
                         ids=[m[0] for m in _DIGEST_MUTATIONS])
def test_digest_field_change_after_display_refuses_approval(
        field, base, mutated, monkeypatch):
    p = _preview(**base)
    tsh.record_displayed_version(p, 111)
    assert tsh.displayed_version_matches(p, 111) is True
    p[field] = mutated
    assert tsh.displayed_version_matches(p, 111) is False
    ctx = _ctx(p)
    result, q, shown = _approve(ctx, p, message_id=111, monkeypatch=monkeypatch)
    assert result == ConversationHandler.END and not shown
    assert ch.DRAFT_KEY not in ctx.user_data
