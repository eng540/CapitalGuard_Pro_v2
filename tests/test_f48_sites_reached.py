"""F-48 per-site reached tests: hostile values arrive at each changed card through the real handlers."""
import inspect
import logging
import types

import pytest

from capitalguard.interfaces.telegram import forward_parsing_handler as fph
from capitalguard.interfaces.telegram.forward_parsing_handler import CallbackBuilder, CallbackNamespace, CallbackAction

HOSTILE = "<b>x</b>&<i>y"
ESC_B = "&lt;b&gt;x&lt;/b&gt;&amp;&lt;i&gt;y"


def _unwrap(fn):
    return inspect.unwrap(fn)


class _Capture:
    def __init__(self, monkeypatch):
        self.sent = []
        outer = self

        async def fake_edit(bot, chat_id, mid, text=None, reply_markup=None, parse_mode="HTML", **k):
            outer.sent.append({"text": text, "parse_mode": parse_mode})
            return True

        monkeypatch.setattr(fph, "smart_safe_edit", fake_edit)


def _query(data):
    async def answer(*a, **k):
        return None

    return types.SimpleNamespace(data=data, answer=answer,
                                 message=types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=5),
                                 from_user=types.SimpleNamespace(id=1))


def _ctx(extra=None):
    d = {
        fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTC", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [{"price": 2, "close_percent": 100}]},
        fph.ORIGINAL_PARSED_DATA_KEY: {"asset": "BTC", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [{"price": 2, "close_percent": 100}]},
        fph.ORIGINAL_MESSAGE_ID_KEY: 5,
        fph.FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": "c"}, "original_published_at": None},
    }
    d.update(extra or {})
    return types.SimpleNamespace(user_data=d, bot=types.SimpleNamespace(username="b"))


async def _review(monkeypatch, data, trade_service, ctx=None):
    cap = _Capture(monkeypatch)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: trade_service)

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(fph, "_record_correction_local", noop, raising=False)
    upd = types.SimpleNamespace(callback_query=_query(data), effective_user=types.SimpleNamespace(id=1))
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    await _unwrap(fph.review_callback_handler)(upd, ctx or _ctx(), None, user)
    return cap.sent


@pytest.mark.asyncio
async def test_edit_field_default_prompt_escapes_forged_field(monkeypatch):
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.EDIT_FIELD, HOSTILE)
    sent = await _review(monkeypatch, data, object())
    t = sent[-1]["text"]
    assert "<i>" not in t.lower() and "<b>x</b>" not in t.lower() and "&amp;" in t.lower()
    assert "Send the new value for" in t


@pytest.mark.asyncio
async def test_save_validation_error_card_is_escaped(monkeypatch):
    def bad(**k):
        raise ValueError(HOSTILE)

    ts = types.SimpleNamespace(_validate_recommendation_data=bad)
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CONFIRM)
    sent = await _review(monkeypatch, data, ts)
    t = sent[-1]["text"]
    assert t.startswith("❌ <b>Error saving trade:</b> ") and ESC_B in t and "<i>" not in t and "**" not in t


@pytest.mark.asyncio
async def test_save_result_error_card_is_escaped(monkeypatch):
    async def create(**k):
        return {"success": False, "error": HOSTILE}

    ts = types.SimpleNamespace(_validate_recommendation_data=lambda **k: None, create_trade_from_forwarding_async=create)
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CONFIRM)
    sent = await _review(monkeypatch, data, ts)
    t = sent[-1]["text"]
    assert ESC_B in t and "<i>" not in t and t.startswith("❌ <b>Error saving trade:</b> ")


@pytest.mark.asyncio
async def test_saved_success_message_escapes_asset(monkeypatch):
    async def create(**k):
        return {"success": True, "trade_id": 7, "asset": HOSTILE}

    ts = types.SimpleNamespace(_validate_recommendation_data=lambda **k: None, create_trade_from_forwarding_async=create)
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CONFIRM)
    sent = await _review(monkeypatch, data, ts)
    t = sent[0]["text"]
    assert t.startswith("✅ <b>Trade #7</b> for <b>") and ESC_B in t and "<i>" not in t and "**" not in t


class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


def _fake_httpx(payload):
    class C:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp(payload)

    return C


class _Repo:
    stored = []

    def __init__(self, s):
        pass

    def add_attempt(self, **k):
        return types.SimpleNamespace(id=9)

    def update_attempt(self, **k):
        _Repo.stored.append(k)


@pytest.mark.asyncio
async def test_text_analysis_failed_card_never_carries_provider_error(monkeypatch, caplog):
    cap = _Capture(monkeypatch)
    _Repo.stored = []
    monkeypatch.setattr(fph, "AI_SERVICE_URL", "http://x")
    monkeypatch.setattr(fph.httpx, "AsyncClient", _fake_httpx({"status": "error", "error": "SECRET-<b>prov</b>"}))
    monkeypatch.setattr(fph, "ParsingRepository", _Repo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)
    sent_msgs = []

    async def reply_text(t, **k):
        sent_msgs.append(t)
        return types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=5)

    class DB:
        def commit(self):
            pass

    msg = types.SimpleNamespace(text="forwarded text long enough", reply_text=reply_text,
                                forward_origin=types.SimpleNamespace(date="2026-01-01", chat=types.SimpleNamespace(id=1, title=HOSTILE)))
    ctx = types.SimpleNamespace(user_data={}, bot=types.SimpleNamespace(username="b"))
    with caplog.at_level(logging.DEBUG):
        await _unwrap(fph.forwarded_message_handler)(types.SimpleNamespace(message=msg), ctx, DB(), types.SimpleNamespace(id=1, telegram_user_id=1))
    t = cap.sent[-1]["text"]
    assert t.startswith("❌ <b>Analysis Failed:</b> <code>Analysis failed: the service reported an error.</code>")
    assert "SECRET" not in t and "SECRET" not in caplog.text
    assert all("SECRET" not in str(k) for k in _Repo.stored) and _Repo.stored[-1]["result_data"] == {"error": "Analysis failed: the service reported an error."}
