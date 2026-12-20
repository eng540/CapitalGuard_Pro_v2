"""Web edit page beside bot buttons for a correction draft: identity, isolation, confirm-to-simulation."""
import hashlib, hmac, json, time
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from urllib.parse import urlencode
import httpx, pytest
from fastapi import FastAPI
from capitalguard.infrastructure.db.models import UserType
from capitalguard.interfaces.api.routers import preview_values as api
from capitalguard.interfaces.telegram import text_signal_handler as tsh

TOKEN = "synthetic-token"; PID = "abcd1234ff22"; ACTOR = 213

def signature(user=ACTOR):
    args = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user})}
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    args["hash"] = hmac.new(key, "\n".join(f"{k}={v}" for k, v in sorted(args.items())).encode(), hashlib.sha256).hexdigest()
    return urlencode(args)

def draft(**kw):
    p = tsh.forward_preview_from_reading("BTCUSDT بيع العقود الآجلة", {
        "asset": "BTCUSDT", "side": "SHORT", "entry": "46568", "stop_loss": "46789.4835",
        "targets": [{"price": "46464.7842", "close_percent": 30}, {"price": "46418.2263", "close_percent": 50},
                    {"price": "46371.6684", "close_percent": 20}]},
        451, datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc),
        {"id": -1009999999999, "title": "Synthetic Test Channel"})
    p.update(pid=PID, review_only=True, review_actor=ACTOR, review_chat=ACTOR,
             card_message_id=901, form_actor=ACTOR, market=None,
             review_conflicts=["market"])
    p.update(kw); return p

@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(api.settings, "TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setattr(api.settings, "TELEGRAM_WEB_APP_URL", "https://synthetic.example")
    # This fixture reuses a synthetic PID. Keep its retired claim inside the
    # test so subsequent suites use the original process registry unchanged.
    monkeypatch.setattr(tsh, "_HANDOFF_CLAIMS", set())
    preview = draft(); user_data = {tsh.PREVIEW_KEY: preview}
    app = FastAPI(); app.include_router(api.router); app.state.ready = True
    app.state.ptb_app = NS(user_data={ACTOR: user_data}, bot=AsyncMock())
    # Trader (not analyst) may correct own draft: open-to-all, identity still bound.
    monkeypatch.setattr(api, "UserRepository", lambda _s: NS(find_by_telegram_id=lambda _a: NS(
        id=7, is_active=True, user_type=UserType.TRADER)))
    monkeypatch.setattr(api, "session_scope", lambda: nullcontext(object()))
    return app, user_data, preview

def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

def test_web_button_beside_bot_buttons(monkeypatch):
    monkeypatch.setattr(tsh, "_preview_form_url", lambda p: "https://synthetic.example/preview/values?draft=" + p["pid"])
    rows = tsh.preview_keyboard(draft()).inline_keyboard
    labels = [b.text for row in rows for b in row]
    assert "🌐 تعديل عبر صفحة Web" in labels
    assert "✅ تأكيد القيم ومتابعة المحاكاة" in labels and "❌ إلغاء" in labels
    assert any("شرط الوقف" in x for x in labels) and any("Futures" in x for x in labels)
    web_btn = [b for row in rows for b in row if "Web" in b.text][0]
    assert web_btn.web_app.url.endswith(PID)

@pytest.mark.asyncio
async def test_owner_loads_correction_prefill_other_actor_denied(web):
    app, _, _ = web
    async with client(app) as cx:
        ok = await cx.post("/api/webapp/preview-values", json={"initData": signature(), "draft": PID})
        assert ok.status_code == 200 and ok.json()["mode"] == "correction"
        assert ok.json()["targets"][0] == {"price": "46464.7842", "share": "30"}
        assert not {"actor", "chatId", "raw_text", "channel_info"} & set(ok.json())
        denied = await cx.post("/api/webapp/preview-values", json={"initData": signature(ACTOR + 1), "draft": PID})
        assert denied.status_code in (403, 404)

@pytest.mark.asyncio
async def test_web_confirm_market_then_simulation_handoff(web, monkeypatch):
    app, user_data, preview = web
    handed = AsyncMock(); monkeypatch.setattr(tsh, "run_historical_handoff", handed)
    async with client(app) as cx:
        r = await cx.put("/api/webapp/preview-values", json={
            "initData": signature(), "draft": PID, "confirm": True, "fields": {"market": "Futures"}})
    assert r.status_code == 200 and r.json() == {"ok": True, "simulation": True}
    handed.assert_awaited_once()
    candidate = handed.await_args.args[5]
    assert candidate["market"] == "Futures" and candidate["review_conflicts"] == []
    assert [t["close_percent"] for t in candidate["targets"]] == [30, 50, 20]
    assert tsh.PREVIEW_KEY not in user_data

@pytest.mark.asyncio
async def test_web_confirm_blocker_one_reason_draft_kept(web, monkeypatch):
    app, user_data, preview = web
    handed = AsyncMock(); monkeypatch.setattr(tsh, "run_historical_handoff", handed)
    async with client(app) as cx:
        r = await cx.put("/api/webapp/preview-values", json={
            "initData": signature(), "draft": PID, "confirm": True, "fields": {}})
    assert r.status_code == 422 and "السوق غير محدد" in r.json()["detail"]
    handed.assert_not_awaited()
    assert user_data[tsh.PREVIEW_KEY] is preview
