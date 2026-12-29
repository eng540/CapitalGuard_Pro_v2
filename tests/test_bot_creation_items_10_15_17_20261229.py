"""Reviewer items 10+15+17 (2026-12-28): bot creation doors.

10: /log bare target shares stay unstated and ask the explicit choice,
    unified with /newrec — no silent 0%/100% substitution.
15: an explicit labeled Notes line reaches the /newrec text preview.
17: returning from the channel picker replaces that card in place, so
    no stale picker buttons survive beside the new review card.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import log_handler as lh
from capitalguard.interfaces.telegram import text_signal_handler as tsh


# ---------- item 10 ----------

def test_log_bare_targets_stay_unstated_not_zero_hundred():
    parsed = lh._parse_log_text("BTCUSDT LONG 90000 89000 91000 92000")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [None, None]
    assert lh._shares_unstated(parsed) is True
    text = lh._review_text(parsed)
    assert "حصة غير مذكورة" in text
    assert "0%" not in text.replace("لن تُستبدل بـ0% و100%", "")
    assert "لن تُستبدل بـ0% و100% قبل اختيارك" in text
    buttons = [b.callback_data for row in lh._review_markup("tok123456789", parsed).inline_keyboard
               for b in row]
    assert any("shares_as_written" in (b or "") for b in buttons)
    assert any("shares_equal_separate" in (b or "") for b in buttons)
    assert any("shares_manual" in (b or "") for b in buttons)


def test_log_stated_shares_kept_and_no_choice_asked():
    parsed = lh._parse_log_text("BTCUSDT LONG 90000 89000 91000@40 92000@60")
    assert [t["close_percent"] for t in parsed["targets"]] == [40.0, 60.0]
    assert lh._shares_unstated(parsed) is False
    assert "40%" in lh._review_text(parsed)
    buttons = [b.callback_data for row in lh._review_markup("tok123456789", parsed).inline_keyboard
               for b in row]
    assert not any("shares_" in (b or "") for b in buttons)


def test_log_editor_bare_targets_unstated_and_notes_shown():
    parsed = lh._parse_log_text(
        "Asset: ETHUSDT\nSide: LONG\nEntry: 3000\nSL: 2900\nTPs: 3100 3200\nNotes: انتبه للسيولة")
    assert [t["close_percent"] for t in parsed["targets"]] == [None, None]
    assert "انتبه للسيولة" in lh._review_text(parsed)


def test_log_manual_shares_complete_then_review():
    parsed = lh._parse_log_text("BTCUSDT LONG 90000 89000 91000 92000")
    parsed["shares_choice"] = "manual"
    ctx = SimpleNamespace(user_data={lh.LOG_DRAFT_KEY: {
        "raw_text": "x", "trade_data": parsed, "token": "tok123456789"}})
    msg = SimpleNamespace(text="40 60", reply_html=AsyncMock())
    upd = SimpleNamespace(message=msg, effective_message=msg, callback_query=None)
    state = asyncio.run(lh.log_shares_handler(upd, ctx))
    assert state == lh.LOG_AWAIT_CONFIRM
    assert [t["close_percent"] for t in parsed["targets"]] == [40.0, 60.0]
    msg.reply_html.assert_awaited_once()
    assert "40%" in msg.reply_html.await_args.args[0]


def test_log_manual_shares_refuse_wrong_count_and_over_hundred():
    parsed = lh._parse_log_text("BTCUSDT LONG 90000 89000 91000 92000")
    ctx = SimpleNamespace(user_data={lh.LOG_DRAFT_KEY: {
        "raw_text": "x", "trade_data": parsed, "token": "tok123456789"}})
    for bad in ("50", "60 60", "0 100", "أ ب"):
        msg = SimpleNamespace(text=bad, reply_html=AsyncMock())
        upd = SimpleNamespace(message=msg, effective_message=msg, callback_query=None)
        assert asyncio.run(lh.log_shares_handler(upd, ctx)) == lh.LOG_AWAIT_SHARES
        assert [t["close_percent"] for t in parsed["targets"]] == [None, None]


# ---------- item 15 ----------

def test_explicit_notes_line_verbatim_only_when_labeled():
    assert tsh._explicit_notes_line("BTCUSDT LONG\nNotes: انتبه للسيولة عند الهدف") == "انتبه للسيولة عند الهدف"
    assert tsh._explicit_notes_line("الملاحظات: خروج جزئي مبكر") == "خروج جزئي مبكر"
    assert tsh._explicit_notes_line("BTCUSDT LONG 90000 بلا سطر معنون") is None
    assert tsh._explicit_notes_line("") is None


def test_new_preview_state_carries_reading_notes():
    preview = tsh.new_preview_state("x", {"asset": "BTCUSDT", "notes": "  ملاحظة  "}, 1, None)
    assert preview["notes"] == "ملاحظة"
    assert tsh.new_preview_state("x", {"asset": "BTCUSDT"}, 1, None)["notes"] is None


def test_build_preview_from_text_shows_explicit_notes(monkeypatch):
    decision = SimpleNamespace(
        stage=True, failure_class=None,
        data={"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("90000"),
              "stop_loss": Decimal("89000"), "market": "Futures", "order_type": "LIMIT",
              "targets": [{"price": Decimal("91000"), "close_percent": 100}]})

    async def fake_read(raw_text, user_id):
        return decision

    monkeypatch.setattr(tsh, "read_signal_text", fake_read)
    preview = asyncio.run(tsh.build_preview_from_text(
        "BTCUSDT LONG 90000 89000 91000\nNotes: انتبه للسيولة", 7, 1, None))
    assert preview is not None
    assert preview["notes"] == "انتبه للسيولة"
    assert "انتبه للسيولة" in tsh.render_preview_card(preview)
    draft = tsh.seed_draft_from_preview(preview)
    assert draft["notes"] == "انتبه للسيولة"


# ---------- item 17 ----------

@pytest.mark.asyncio
async def test_review_card_replaces_picker_card_in_place(db_session, monkeypatch):
    from contextlib import nullcontext

    from capitalguard.config import settings
    from capitalguard.interfaces.telegram import conversation_handlers as telegram
    from tests.test_webapp_analyst_preview_confirm import _analyst_and_channel, _creation_service

    actor = 12345
    _, channel = _analyst_and_channel(db_session, actor)
    monkeypatch.setattr(settings, "API_KEY", "fixture-preview-key")
    draft = {"asset": "BTCUSDT", "market": "Futures", "side": "LONG", "order_type": "LIMIT",
             "entry": Decimal("100"), "stop_loss": Decimal("90"), "notes": "reviewed",
             "targets": [{"price": Decimal("110"), "close_percent": 100}],
             "target_channel_ids": {channel.telegram_channel_id}, "token": "picker-token"}
    service = _creation_service(with_outbox=True)
    query = SimpleNamespace(
        edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock(),
        message=SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock()))
    message = SimpleNamespace(reply_html=AsyncMock(), reply_text=AsyncMock())
    context = SimpleNamespace(user_data={telegram.DRAFT_KEY: draft})
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=actor, is_bot=False),
        effective_message=message, message=message, callback_query=query)
    monkeypatch.setattr(telegram, "independent_read_session", lambda: nullcontext(db_session))
    monkeypatch.setattr(
        telegram, "get_service",
        lambda _, name, _type: service if name == "creation_service"
        else SimpleNamespace(get_cached_price=AsyncMock(return_value=None)))
    state = await telegram.show_review_card(update, context)
    assert state == telegram.AWAITING_REVIEW
    # The picker card itself became the review card: no fresh message,
    # so no stale picker buttons remain pressable beside it.
    query.edit_message_text.assert_awaited_once()
    message.reply_html.assert_not_awaited()
    assert draft["token"] != "picker-token"
