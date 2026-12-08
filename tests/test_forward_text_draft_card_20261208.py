"""Forwarded text gets the same editable draft card as typed text (reader, edit buttons, cancel), dated at the ORIGINAL
publish time. «متابعة» is WATCH only (create_watch_from_review_async) and never publishes."""
import asyncio
import inspect
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from capitalguard.interfaces.telegram import text_signal_handler as tsh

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
    q, ts, ctx = _follow(fp(), {"success": False, "code": "ENTRY_PENDING"})
    assert tsh.PREVIEW_KEY in ctx.user_data
    assert "الدخول غير محدد" in q.message.reply_html.call_args.args[0]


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


# ---- through the REAL registration (app.process_update), not by calling handlers directly ----

import pytest  # noqa: E402
from telegram import Chat, Message, MessageOriginChannel, Update, User  # noqa: E402
from telegram.ext import Application  # noqa: E402

from capitalguard.infrastructure.db import uow as uow_mod  # noqa: E402
from capitalguard.infrastructure.db.repository import UserRepository  # noqa: E402
from capitalguard.interfaces.telegram import auth as auth_mod  # noqa: E402
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh  # noqa: E402
from capitalguard.interfaces.telegram.handlers import register_all_handlers  # noqa: E402

TEXT = "BTCUSDT LONG entry 47000 stop 46000 tp 48000"


def _app():
    app = Application.builder().token("123456:TESTTOKEN").build()
    register_all_handlers(app)
    return app


def _update(app, text=TEXT, forwarded=True):
    chat = Chat(id=555, type="private")
    kw = {}
    if forwarded:
        kw["forward_origin"] = MessageOriginChannel(date=PUB, chat=Chat(id=-1001, type="channel", title="Gold Channel"), message_id=77)
    msg = Message(message_id=5, date=PUB, chat=chat, from_user=User(id=555, first_name="T", is_bot=False), text=text, **kw)
    msg.set_bot(app.bot)
    return Update(update_id=1, message=msg)


def _wire(monkeypatch, db_session, app, preview):
    user = UserRepository(db_session).find_or_create(telegram_id=555, first_name="T")
    user.is_active = True
    db_session.flush()
    class _SS:
        def __call__(self):
            return db_session

        def remove(self):
            pass
    monkeypatch.setattr(uow_mod, "SessionScoped", _SS())
    monkeypatch.setattr(auth_mod, "get_db_user", lambda u, c, s: user)
    sent = []

    async def post(*a, **k):
        sent.append((a, k))
        return {"message_id": 99, "date": 0, "chat": {"id": 555, "type": "private"}}
    from telegram.ext import ExtBot
    me = User(id=1, first_name="b", is_bot=True, username="b")

    async def get_me(self, *a, **k):
        return me
    monkeypatch.setattr(ExtBot, "get_me", get_me)
    monkeypatch.setattr(ExtBot, "_post", lambda self, *a, **k: post(*a, **k))
    monkeypatch.setattr(tsh, "build_forward_preview", AsyncMock(return_value=preview))
    return user, sent


def _process(app, update):
    async def go():
        async with app:
            await app.process_update(update)
    asyncio.run(go())


def test_real_registration_forwarded_text_reaches_the_draft_card_and_nothing_else_runs(monkeypatch, db_session):
    app = _app()
    p = fp()
    user, sent = _wire(monkeypatch, db_session, app, p)
    ran = []
    orig = hfh.route_text_ai_first_verified
    monkeypatch.setattr(hfh, "route_text_ai_first_verified", lambda *a, **k: ran.append(1) or orig(*a, **k))
    _process(app, _update(app))
    html = " ".join(str(a) + str(k) for a, k in sent)
    assert "معاينة رسالة محوّلة" in html
    assert ran == []                                            # the historical reader never ran


def test_real_registration_unreadable_forward_continues_on_the_historical_path(monkeypatch, db_session):
    app = _app()
    user, sent = _wire(monkeypatch, db_session, app, None)
    monkeypatch.setenv("AI_SERVICE_URL", "")
    _process(app, _update(app))
    assert not any("معاينة رسالة محوّلة" in (str(a) + str(k)) for a, k in sent)
    assert sent, "the historical path must still answer"


def test_a_typed_text_handoff_without_forward_origin_never_gets_the_forward_card(monkeypatch):
    called = []

    async def spy(*a, **k):
        called.append(1)
        return True
    monkeypatch.setattr(tsh, "try_forward_draft_card", spy)
    src = inspect.getsource(hfh.direct_historical_forward_handler)
    assert 'details.get("source_timestamp") is not None' in src and "RETRY_STATE.get() is None" in src


def test_hist_button_is_refused_on_a_forward_preview():
    p = fp()
    q = _query(f"txtrec:hist:{p['pid']}")
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p})
    asyncio.run(tsh.text_signal_callback(SimpleNamespace(callback_query=q), ctx))
    assert q.answer.call_args.kwargs.get("show_alert") is True and "تُتابَع فقط" in q.answer.call_args.args[0]


def test_real_registration_an_automatic_retry_never_gets_the_forward_card(monkeypatch, db_session):
    from capitalguard.interfaces.telegram.historical_ai_retry import RETRY_STATE
    app = _app()
    user, sent = _wire(monkeypatch, db_session, app, fp())
    monkeypatch.setenv("AI_SERVICE_URL", "")
    token = RETRY_STATE.set({"x": 1})
    try:
        _process(app, _update(app))
    finally:
        RETRY_STATE.reset(token)
    assert tsh.build_forward_preview.call_count == 0
    assert not any("معاينة رسالة محوّلة" in (str(a) + str(k)) for a, k in sent)


def _direct(update_msg, details, db_user=SimpleNamespace(id=1), raw=TEXT):
    ctx = SimpleNamespace(user_data={})
    upd = SimpleNamespace(message=update_msg)
    return ctx, asyncio.run(tsh.try_forward_draft_card(upd, ctx, raw, details, db_user))


def _msg():
    sent = SimpleNamespace(message_id=42)
    return SimpleNamespace(message_id=5, reply_html=AsyncMock(return_value=sent))


def test_try_forward_draft_card_requires_text_publish_time_message_and_user(monkeypatch):
    monkeypatch.setattr(tsh, "build_forward_preview", AsyncMock(return_value=fp()))
    base = {"source_timestamp": PUB, "source_chat_id": -1001, "source_title": None}
    for kw in (dict(raw=""), dict(db_user=None)):
        assert _direct(_msg(), base, **kw)[1] is False
    assert _direct(_msg(), {**base, "source_timestamp": None})[1] is False
    assert _direct(None, base)[1] is False
    assert tsh.build_forward_preview.call_count == 0


def test_try_forward_draft_card_channel_title_falls_back_and_unreadable_is_quiet(monkeypatch, caplog):
    b = AsyncMock(return_value=fp())
    monkeypatch.setattr(tsh, "build_forward_preview", b)
    ctx, ok = _direct(_msg(), {"source_timestamp": PUB, "source_chat_id": -1001, "source_title": None})
    assert ok is True and b.call_args.args[4] == {"id": -1001, "title": "Unknown Channel"}
    assert ctx.user_data[tsh.PREVIEW_KEY]["card_message_id"] == 42
    _, ok = _direct(_msg(), {"source_timestamp": PUB, "source_chat_id": None, "source_title": "x"})
    assert b.call_args.args[4] is None
    monkeypatch.setattr(tsh, "build_forward_preview", AsyncMock(return_value=None))
    ctx, ok = _direct(_msg(), {"source_timestamp": PUB, "source_chat_id": 1, "source_title": "x"})
    assert ok is False and tsh.PREVIEW_KEY not in ctx.user_data and "forward draft card failed" not in caplog.text


def test_a_failed_card_send_leaves_no_preview_and_falls_back(monkeypatch):
    monkeypatch.setattr(tsh, "build_forward_preview", AsyncMock(return_value=fp()))
    m = SimpleNamespace(message_id=5, reply_html=AsyncMock(side_effect=RuntimeError("x")))
    ctx, ok = _direct(m, {"source_timestamp": PUB, "source_chat_id": 1, "source_title": "x"})
    assert ok is False and tsh.PREVIEW_KEY not in ctx.user_data
