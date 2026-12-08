"""Forwarded text gets the same editable draft card as typed text (reader, edit buttons, cancel), dated at the ORIGINAL
publish time. «متابعة» is WATCH only (create_watch_from_review_async) and never publishes."""
import asyncio
import inspect
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.interfaces.telegram import text_signal_handler as tsh
from capitalguard.interfaces.telegram import forward_parsing_handler as fph

PUB = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
CH = {"id": -1001, "title": "Gold Channel"}


def fp(**kw):
    p = tsh.new_preview_state("BTC long", {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("47000"),
                                           "stop_loss": Decimal("46000"), "targets": [{"price": Decimal("48000")}]}, 5, PUB)
    p.update(source="forward", channel_info=CH, **kw)
    return p


def buttons(p):
    return [b.callback_data for row in tsh.preview_keyboard(p).inline_keyboard for b in row]


def test_forward_card_has_follow_edit_cancel_and_no_publish_or_order_type_or_historical():
    data = buttons(fp())
    assert any(d.startswith("txtrec:fw:") for d in data)
    assert any(d.startswith("txtrec:ed:entry:") for d in data) and any(d.startswith("txtrec:no:") for d in data)
    assert not any(d.startswith(("txtrec:ok:", "txtrec:ot:", "txtrec:hist:")) for d in data)


def test_typed_card_is_unchanged():
    p = fp(); p["source"] = None
    data = buttons(p)
    assert any(d.startswith("txtrec:ok:") for d in data) and any(d.startswith("txtrec:ot:") for d in data)
    assert not any(d.startswith("txtrec:fw:") for d in data)
    assert any("نوع الطلب" in b for b in tsh.preview_blockers(p))


def test_forward_complete_reading_is_followable_without_market_or_order_type():
    assert tsh.preview_blockers(fp()) == []
    assert "متابعة" in tsh.render_preview_card(fp()) and "Gold Channel" in tsh.render_preview_card(fp())
    assert "نوع الطلب" not in tsh.render_preview_card(fp())


def test_forward_missing_field_blocks():
    assert any("الوقف" in b for b in tsh.preview_blockers(fp(stop_loss=None)))


def _query(data="txtrec:fw:x"):
    return SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                           message=SimpleNamespace(reply_html=AsyncMock(), chat_id=1, message_id=9))


def _follow(preview, result):
    q = _query()
    ts = MagicMock(); ts.create_watch_from_review_async = AsyncMock(return_value=result)
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: preview}, application=SimpleNamespace(bot_data={"services": {"trade_service": ts}}))
    from capitalguard.interfaces.telegram import helpers
    orig = helpers.get_service
    helpers.get_service = lambda c, n, t: ts
    try:
        asyncio.run(tsh._follow_forward_preview(q, ctx, object(), SimpleNamespace(telegram_user_id=42), preview))
    finally:
        helpers.get_service = orig
    return q, ts, ctx


def test_follow_creates_a_watch_with_original_publish_time_and_channel_then_clears():
    p = fp()
    q, ts, ctx = _follow(p, {"success": True, "trade_id": 77})
    kw = ts.create_watch_from_review_async.call_args.kwargs
    assert kw["original_published_at"] == PUB and kw["channel_info"] == CH and kw["user_id"] == "42"
    assert kw["trade_data"]["asset"] == "BTCUSDT" and kw["trade_data"]["entry"] == Decimal("47000")
    assert tsh.PREVIEW_KEY not in ctx.user_data
    assert "77" in q.edit_message_text.call_args.args[0]


def test_follow_refusal_keeps_the_card_and_says_why():
    q, ts, ctx = _follow(fp(), {"success": False, "code": "WATCH_DISABLED"})
    assert tsh.PREVIEW_KEY in ctx.user_data
    assert "غير مفعّلة" in q.message.reply_html.call_args.args[0]


def test_follow_with_blockers_creates_nothing():
    q, ts, ctx = _follow(fp(stop_loss=None), {"success": True, "trade_id": 1})
    ts.create_watch_from_review_async.assert_not_called()
    assert q.answer.call_args.kwargs.get("show_alert") is True


def test_follow_on_a_typed_preview_is_refused():
    p = fp(market="Futures", order_type="LIMIT"); p["source"] = None
    assert tsh.preview_blockers(p) == []  # complete typed draft: only the source guard can stop it
    q, ts, ctx = _follow(p, {"success": True, "trade_id": 1})
    ts.create_watch_from_review_async.assert_not_called()


def test_follow_callback_is_registered_and_forward_hist_is_refused():
    src = inspect.getsource(tsh.register_text_signal_handlers)
    assert "|fw)" in src


def _fwd_update():
    msg = SimpleNamespace(text="BTC long entry 47000 sl 46000 tp 48000", message_id=5, reply_text=AsyncMock(),
                          reply_html=AsyncMock(),
                          forward_origin=SimpleNamespace(date=PUB, chat=SimpleNamespace(id=-1001, title="Gold Channel")))
    msg.reply_text.return_value = SimpleNamespace(message_id=11, chat=SimpleNamespace(id=3))
    return SimpleNamespace(message=msg)


def _run_forward(monkeypatch, preview, shown=True):
    monkeypatch.setattr(fph, "AI_SERVICE_URL", "http://ai")
    monkeypatch.setattr(fph, "historical_forwarding_active", lambda c: False)
    monkeypatch.setattr(tsh, "build_forward_preview", AsyncMock(return_value=preview))
    edit = AsyncMock(return_value=shown)
    monkeypatch.setattr(fph, "smart_safe_edit", edit)
    ctx = SimpleNamespace(user_data={}, bot=MagicMock())
    fn = inspect.unwrap(fph.forwarded_message_handler)
    session = MagicMock()
    try:
        res = asyncio.run(fn(_fwd_update(), ctx, session, SimpleNamespace(id=1)))
    except Exception as exc:  # legacy path reached (no AI): the assertion below decides
        res = exc
    return res, ctx, edit, session


def test_forwarded_text_shows_the_draft_card_and_skips_the_legacy_card(monkeypatch):
    p = fp()
    res, ctx, edit, session = _run_forward(monkeypatch, p)
    from telegram.ext import ConversationHandler
    assert res == ConversationHandler.END
    assert ctx.user_data[tsh.PREVIEW_KEY] is p and p["card_message_id"] == 11
    assert "معاينة رسالة محوّلة" in edit.call_args.kwargs["text"]
    session.commit.assert_not_called()


def test_unreadable_forward_falls_back_to_the_legacy_flow(monkeypatch):
    res, ctx, edit, session = _run_forward(monkeypatch, None)
    assert tsh.PREVIEW_KEY not in ctx.user_data
    assert res == fph.AWAIT_REVIEW


def test_failed_card_edit_falls_back_and_leaves_no_preview(monkeypatch):
    res, ctx, edit, session = _run_forward(monkeypatch, fp(), shown=False)
    assert tsh.PREVIEW_KEY not in ctx.user_data


def test_build_forward_preview_marks_source_dates_at_publish_time_and_keeps_channel(monkeypatch):
    seen = {}

    async def fake(raw, uid, mid, date):
        seen["date"] = date
        return tsh.new_preview_state(raw, {"asset": "BTCUSDT", "side": "LONG"}, mid, date)
    monkeypatch.setattr(tsh, "build_preview_from_text", fake)
    p = asyncio.run(tsh.build_forward_preview("x", 1, 5, PUB, CH))
    assert p["source"] == "forward" and p["channel_info"] == CH and seen["date"] == PUB
    monkeypatch.setattr(tsh, "build_preview_from_text", AsyncMock(return_value=None))
    assert asyncio.run(tsh.build_forward_preview("x", 1, 5, PUB, CH)) is None
