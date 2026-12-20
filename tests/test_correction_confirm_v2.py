"""Correction-confirm v2: reviewer blockers 1-7 (draft kept, structure, real handoff contract,
presser identity, single claim, source/scheduler preservation, CSS)."""
import hashlib, hmac, json, time, uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import httpx, pytest
from fastapi import FastAPI

from capitalguard.infrastructure.db.models import UserType
from capitalguard.interfaces.api.routers import preview_values as api
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

TOKEN = "synthetic-token"; ACTOR = 913


class FakeJobQueue:
    """Public JobQueue interface only (run_once + jobs), like python-telegram-bot 21.4."""

    def __init__(self, scheduled):
        self._scheduled = scheduled
        self._jobs = []

    def run_once(self, callback, when=None, name=None, **kwargs):
        job = NS(name=name)
        self._jobs.append(job)
        self._scheduled.append(name)
        return job

    def jobs(self):
        return tuple(self._jobs)

    def get_jobs_by_name(self, name):
        return tuple(job for job in self._jobs if job.name == name)


def draft(**kw):
    p = tsh.forward_preview_from_reading("BTCUSDT بيع العقود الآجلة Futures", {
        "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
        "market": "Futures",
        "targets": [{"price": "46464.7842", "close_percent": 30},
                    {"price": "46418.2263", "close_percent": 50},
                    {"price": "46371.6684", "close_percent": 20}]},
        451, datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc),
        {"id": -1009999999999, "title": "Synthetic Test Channel", "message_id": 777})
    p.update(pid=uuid.uuid4().hex[:12], review_only=True, review_actor=ACTOR, review_chat=ACTOR,
             card_message_id=901, form_actor=ACTOR, source_message_id=777)
    p.update(kw); return p


# --- blocker 2: full structure gate ---
@pytest.mark.parametrize("kw,needle", [
    ({"targets": [{"price": "46464", "close_percent": 130},
                  {"price": "46418", "close_percent": -30}]}, "حصة كل هدف"),
    ({"targets": [{"price": "46464", "close_percent": 100},
                  {"price": "46418", "close_percent": 0}]}, "حصة كل هدف"),
    ({"entry_high": "46600"}, "غير محسوم بسعرين"),
    ({"entry_kind": "ZONE"}, "غير محسوم بسعرين"),
    ({"entry_terms": [{"price": "46568", "price_to": "46600"}]}, "غير محسوم بسعرين"),
    ({"entry_unread": True}, "غير محسوم"),
    ({"entry_kind": "LADDER", "entry_terms": [{"price": "46568", "weight": 60}]}, "غير مكتمل"),
    ({"entry_terms": [{"price": "46568", "weight": 60},
                      {"price": "46650", "weight": -40}]}, "حصة كل دخول"),
    ({"entry_terms": [{"price": "46568", "weight": 60},
                      {"price": "46650", "weight": 30}]}, "مجموع حصص الدخول"),
])
def test_structure_blocker_one_arabic_reason(kw, needle):
    blockers = tsh.correction_blockers(draft(**kw))
    assert len(blockers) == 1 and needle in blockers[0]


def test_weighted_second_entry_kept_with_share():
    p = draft(entry_terms=[{"price": "46568", "weight": 60},
                           {"price": "46650", "weight": 40}], entry_kind="LADDER")
    assert tsh.correction_blockers(p) == []
    text = tsh.render_forward_text(p)
    assert "Entry: 46568 (60%)" in text and "Entry 2: 46650 (40%)" in text
    assert "TP1: 46464.7842 (30%)" in text


# --- blockers 1+5: failure keeps draft, retry once, single claim blocks edits ---
def press(p, action="cf"):
    q = NS(data=f"txtrec:{action}:{p['pid']}", answer=AsyncMock(), edit_message_text=AsyncMock(),
           message=NS(chat_id=ACTOR, chat=NS(type="private"), message_id=901), from_user=NS(id=ACTOR))
    return NS(callback_query=q, effective_chat=NS(id=ACTOR), effective_user=NS(id=ACTOR)), q


@pytest.mark.asyncio
async def test_bot_handoff_failure_keeps_draft_retry_succeeds_once(monkeypatch):
    p = draft(); ctx = NS(user_data={tsh.PREVIEW_KEY: p}, bot=NS(send_message=AsyncMock()),
                          job_queue=NS())
    calls = []

    async def flaky(bot, chat_id, actor, db_session, db_user, preview, **kw):
        calls.append(preview["pid"])
        if len(calls) == 1:
            raise RuntimeError("delivery down")
        return {"accepted": True, "replies": 1}
    monkeypatch.setattr(tsh, "run_historical_handoff", flaky)
    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), object(), p)
    assert tsh.get_preview(ctx) is p and p["entry"] == "46568"  # corrected draft kept
    assert not tsh.preview_edit_in_progress(p["pid"])  # claim released for retry
    update, q = press(p)
    await tsh._handoff_to_historical(update, ctx, object(), object(), p)
    assert tsh.get_preview(ctx) is None and len(calls) == 2
    # A third confirm of the same pid cannot deliver again.
    assert tsh.claim_preview_handoff(p["pid"]) is False


@pytest.mark.asyncio
async def test_single_claim_blocks_second_confirm_and_edits():
    p = draft()
    assert tsh.claim_preview_handoff(p["pid"]) is True
    assert tsh.claim_preview_handoff(p["pid"]) is False
    assert tsh.preview_edit_in_progress(p["pid"]) is True
    saved = await tsh.save_preview_values({tsh.PREVIEW_KEY: p}, AsyncMock(), ACTOR, p, dict(p))
    assert saved is False  # no Web/bot edit during delivery
    tsh.release_preview_handoff(p["pid"])
    assert tsh.preview_edit_in_progress(p["pid"]) is False


# --- blockers 3+6: real decorated-handler contract, source + scheduler + one receipt ---
@pytest.mark.asyncio
async def test_real_handoff_contract_source_scheduler_ack(db_session, monkeypatch):
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.infrastructure.db.uow import SessionScoped, uow_transaction
    from capitalguard.interfaces.telegram.auth import require_active_user

    seen, scheduled = [], []

    @uow_transaction
    @require_active_user
    async def direct(update, context, db_session, db_user, **kwargs):
        # The real transaction/auth contract: db_session/db_user arrive by name, never positional.
        seen.append((update, context, db_session, db_user, kwargs))
        context.job_queue.run_once(lambda c: None, when=0, name="result")
        await update.message.reply_text("📥 جارٍ استخراج القيم وتجهيز النتيجة…")
    monkeypatch.setattr(hfh, "direct_historical_forward_handler", direct)

    session = SessionScoped()
    try:
        db_user = UserRepository(session).find_or_create(telegram_id=ACTOR, first_name="T")
        db_user.is_active = True
        session.commit()
        p = draft(entry_terms=[{"price": "46568", "weight": 60},
                               {"price": "46650", "weight": 40}], entry_kind="LADDER")
        bot = NS(send_message=AsyncMock(return_value=NS(message_id=5)))
        job_queue = FakeJobQueue(scheduled)
        ctx = NS(bot=bot, job_queue=job_queue, user_data={}, application=NS(bot_data={}))
        ack = await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), session, db_user, p,
                                               context=ctx)
    finally:
        SessionScoped.remove()
    assert ack["accepted"] is True and ack["source_message_id"] == 777
    assert len(seen) == 1 and scheduled == ["result"]  # one receipt, scheduler provided
    update, context, _sess, user, supplied = seen[0]
    origin = update.message.forward_origin
    assert origin.chat.id == -1009999999999 and origin.message_id == 777
    assert origin.date == datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)
    assert update.message.text is None
    assert supplied["corrected_reading"]["entry_terms"][1] == {"price": "46650", "weight": 40}
    assert update.message.message_id == 901  # stable receiver identity for dedup retry
    assert user.telegram_user_id == ACTOR


@pytest.mark.asyncio
async def test_handoff_without_ack_or_scheduler_keeps_claim_released(monkeypatch):
    p = draft()
    bot = NS(send_message=AsyncMock())
    with pytest.raises(tsh.HandoffNotAcknowledged):
        await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), object(), p,
                                         context=NS(bot=bot, user_data={}))  # no job_queue
    assert not tsh.preview_edit_in_progress(p["pid"])

    async def silent(update, context, db_session=None, db_user=None, **kwargs):
        return None  # no receipt/result/refusal reply: not an acknowledgement
    monkeypatch.setattr(hfh, "direct_historical_forward_handler", silent)
    with pytest.raises(tsh.HandoffNotAcknowledged):
        await tsh.run_historical_handoff(bot, ACTOR, NS(id=ACTOR), object(), NS(id=1), p,
                                         context=NS(bot=bot, job_queue=NS(), user_data={}))
    assert not tsh.preview_edit_in_progress(p["pid"])  # retry possible, draft kept by caller


# --- blocker 4: Web button binds to the pressing user, not the bot card author ---
@pytest.mark.asyncio
async def test_saved_correction_web_button_binds_presser(monkeypatch):
    monkeypatch.setattr(tsh, "_preview_form_url",
                        lambda p: "https://synthetic.example/preview/values?draft=" + p["pid"])
    p = draft(form_actor=None)
    sent = NS(message_id=902)
    message = NS(chat_id=ACTOR, chat=NS(type="private"), message_id=901,
                 from_user=NS(id=999000),  # the bot authored the card message
                 reply_html=AsyncMock(return_value=sent), reply_text=AsyncMock())
    ctx = NS(user_data={}, bot=NS())
    await tsh.show_forward_draft(message, ctx, p, actor_id=ACTOR)
    assert p["form_actor"] == ACTOR
    labels = [b.text for row in message.reply_html.await_args.kwargs["reply_markup"].inline_keyboard
              for b in row]
    assert "🌐 تعديل عبر صفحة Web" in labels


# --- blockers 1+5+6 on Web: failure keeps latest values, reopen returns them ---
def signature(user=ACTOR):
    args = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user})}
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    args["hash"] = hmac.new(key, "\n".join(f"{k}={v}" for k, v in sorted(args.items())).encode(),
                            hashlib.sha256).hexdigest()
    return urlencode(args)


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(api.settings, "TELEGRAM_BOT_TOKEN", TOKEN)
    preview = draft(market=None, form_actor=ACTOR)
    user_data = {tsh.PREVIEW_KEY: preview}
    app = FastAPI(); app.include_router(api.router); app.state.ready = True
    app.state.ptb_app = NS(user_data={ACTOR: user_data}, bot=AsyncMock(), job_queue=NS(),
                           bot_data={})
    monkeypatch.setattr(api, "UserRepository", lambda _s: NS(find_by_telegram_id=lambda _a: NS(
        id=7, is_active=True, telegram_user_id=ACTOR, user_type=UserType.TRADER)))
    monkeypatch.setattr(api, "session_scope", lambda: nullcontext(object()))
    return app, user_data, preview


@pytest.mark.asyncio
async def test_web_confirm_failure_keeps_latest_values_on_reopen(web, monkeypatch):
    app, user_data, preview = web
    handed = AsyncMock(side_effect=RuntimeError("down"))
    monkeypatch.setattr(tsh, "run_historical_handoff", handed)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as cx:
        r = await cx.put("/api/webapp/preview-values", json={
            "initData": signature(), "draft": preview["pid"], "confirm": True,
            "fields": {"market": "Futures"}})
        assert r.status_code == 502 and "المسودة باقية" in r.json()["detail"]
        assert user_data[tsh.PREVIEW_KEY]["market"] == "Futures"  # latest corrected value kept
        assert not tsh.preview_edit_in_progress(preview["pid"])  # claim released
        reopened = await cx.post("/api/webapp/preview-values", json={
            "initData": signature(), "draft": preview["pid"]})
        assert reopened.status_code == 200 and reopened.json()["market"] == "Futures"


@pytest.mark.asyncio
async def test_web_double_confirm_delivers_once(web, monkeypatch):
    app, user_data, preview = web
    handed = AsyncMock(return_value={"accepted": True, "replies": 1})
    monkeypatch.setattr(tsh, "run_historical_handoff", handed)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as cx:
        body = {"initData": signature(), "draft": preview["pid"], "confirm": True,
                "fields": {"market": "Futures"}}
        first = await cx.put("/api/webapp/preview-values", json=body)
        second = await cx.put("/api/webapp/preview-values", json=body)
    assert first.status_code == 200 and second.status_code in (404, 409)
    handed.assert_awaited_once()
    assert handed.await_args.kwargs["context"].job_queue is not None  # scheduler provided
    assert tsh.PREVIEW_KEY not in user_data


# --- blocker 7: market field not clipped at 420px (static contract; no browser here) ---
def test_market_field_full_width_css():
    static = Path(tsh.__file__).resolve().parents[1] / "api" / "static"
    html = (static / "preview_values.html").read_text()
    css = (static / "preview-values.css").read_text()
    assert 'class="field-wide">السوق Market<select id="market">' in html
    assert ".field-wide{grid-column:1/-1" in css
