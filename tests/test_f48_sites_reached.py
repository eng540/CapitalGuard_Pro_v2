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
async def test_save_validation_error_card_does_not_echo_hostile_text(monkeypatch):
    def bad(**k):
        raise ValueError(HOSTILE)

    ts = types.SimpleNamespace(_validate_recommendation_data=bad)
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CONFIRM)
    sent = await _review(monkeypatch, data, ts)
    t = sent[-1]["text"]
    assert t.startswith("❌ <b>Error saving trade:</b> ") and fph._GENERIC_FORWARD_ERROR in t
    assert ESC_B not in t and "<i>" not in t and "**" not in t  # hostile validator text is no longer echoed at all


@pytest.mark.asyncio
async def test_save_validation_error_known_static_text_still_shown(monkeypatch):
    def bad(**k):
        raise ValueError("LONG SL must be < Entry.")

    ts = types.SimpleNamespace(_validate_recommendation_data=bad)
    data = CallbackBuilder.create(CallbackNamespace.FORWARD_PARSE, CallbackAction.CONFIRM)
    sent = await _review(monkeypatch, data, ts)
    assert "ضع وقف LONG تحت سعر الدخول." in sent[-1]["text"]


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


# ---- image path, correction handler, initial review cards ----
def _photo_msg(replies, title="c"):
    async def reply_text(t, **k):
        replies.append(t)
        return types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=5)

    return types.SimpleNamespace(
        photo=[types.SimpleNamespace(file_id="F")], reply_text=reply_text,
        forward_origin=types.SimpleNamespace(date="2026-01-01", chat=types.SimpleNamespace(id=1, title=title)))


class _DB:
    def commit(self):
        pass


def _img_service(result):
    async def parse(uid, fid):
        return result

    return types.SimpleNamespace(parse_image_from_file_id=parse)


@pytest.mark.asyncio
async def test_image_failed_card_never_carries_provider_error(monkeypatch, caplog):
    cap = _Capture(monkeypatch)
    _Repo.stored = []
    monkeypatch.setattr(fph, "ParsingRepository", _Repo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: _img_service({"status": "error", "error": "SECRET-<b>prov</b>"}))
    msg = _photo_msg([])
    ctx = types.SimpleNamespace(user_data={}, bot=types.SimpleNamespace(username="b"))
    with caplog.at_level(logging.DEBUG):
        await _unwrap(fph.forwarded_photo_handler)(types.SimpleNamespace(message=msg), ctx, _DB(), types.SimpleNamespace(id=1, telegram_user_id=1))
    t = cap.sent[-1]["text"]
    static = "Image analysis failed: the service reported an error."
    assert t.startswith("❌ <b>Image Analysis Failed:</b> <code>" + static + "</code>")
    assert "SECRET" not in t and "SECRET" not in caplog.text
    assert _Repo.stored[-1]["result_data"] == {"error": static}


@pytest.mark.asyncio
async def test_image_success_card_escapes_hostile_channel_title(monkeypatch):
    cap = _Capture(monkeypatch)
    monkeypatch.setattr(fph, "ParsingRepository", _Repo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)
    ok = {"status": "success", "data": {"asset": "BTC", "side": "LONG", "entry": "1", "stop_loss": "0.5",
                                         "targets": [{"price": "2", "close_percent": 100}]}}
    ts = types.SimpleNamespace(_validate_recommendation_data=lambda **k: None)
    monkeypatch.setattr(fph, "get_service", lambda c, name, *a, **k: _img_service(ok) if name == "image_parsing_service" else ts)
    ctx = types.SimpleNamespace(user_data={}, bot=types.SimpleNamespace(username="b"))
    await _unwrap(fph.forwarded_photo_handler)(types.SimpleNamespace(message=_photo_msg([], HOSTILE)), ctx, _DB(), types.SimpleNamespace(id=1, telegram_user_id=1))
    t = cap.sent[-1]["text"]
    assert "Review Parsed Image Data" in t and ESC_B in t and "<i>" not in t


@pytest.mark.asyncio
async def test_text_success_card_escapes_hostile_channel_title(monkeypatch):
    cap = _Capture(monkeypatch)
    monkeypatch.setattr(fph, "AI_SERVICE_URL", "http://x")
    ok = {"status": "success", "data": {"asset": "BTC", "side": "LONG", "entry": "1", "stop_loss": "0.5",
                                         "targets": [{"price": "2", "close_percent": 100}]}}
    monkeypatch.setattr(fph.httpx, "AsyncClient", _fake_httpx(ok))
    monkeypatch.setattr(fph, "ParsingRepository", _Repo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: types.SimpleNamespace(_validate_recommendation_data=lambda **k: None))
    replies = []

    async def reply_text(t, **k):
        replies.append(t)
        return types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=5)

    msg = types.SimpleNamespace(text="forwarded text long enough", reply_text=reply_text,
                                forward_origin=types.SimpleNamespace(date="2026-01-01", chat=types.SimpleNamespace(id=1, title=HOSTILE)))
    ctx = types.SimpleNamespace(user_data={}, bot=types.SimpleNamespace(username="b"))
    await _unwrap(fph.forwarded_message_handler)(types.SimpleNamespace(message=msg), ctx, _DB(), types.SimpleNamespace(id=1, telegram_user_id=1))
    t = cap.sent[-1]["text"]
    assert ESC_B in t and "<i>" not in t


async def _correct(monkeypatch, field, text, patch_parse=None):
    cap = _Capture(monkeypatch)
    if patch_parse:
        monkeypatch.setattr(fph, "parse_number", patch_parse)

    async def delete():
        return None

    msg = types.SimpleNamespace(text=text, delete=delete)
    upd = types.SimpleNamespace(message=msg, effective_user=types.SimpleNamespace(id=1), effective_chat=types.SimpleNamespace(id=1))
    ctx = _ctx({fph.EDITING_FIELD_KEY: field})
    await _unwrap(fph.correction_value_handler)(upd, ctx, None, types.SimpleNamespace(id=1, telegram_user_id=1))
    return cap.sent


@pytest.mark.asyncio
async def test_correction_invalid_input_card_does_not_echo_hostile_validator_text(monkeypatch):
    def boom(tok):
        raise ValueError(HOSTILE)

    sent = await _correct(monkeypatch, "entry", "1", patch_parse=boom)
    t = sent[-1]["text"]
    assert t.startswith("⚠️ <b>Invalid Input:</b> ") and fph._GENERIC_FORWARD_ERROR in t
    assert ESC_B not in t and "<i>" not in t and "**" not in t  # hostile validator text is no longer echoed at all


@pytest.mark.asyncio
async def test_correction_invalid_input_real_path_is_static_and_does_not_echo(monkeypatch):
    sent = await _correct(monkeypatch, "entry", "<b>SECRET</b>&")
    t = sent[-1]["text"]
    assert "أدخل سعراً رقمياً أكبر من صفر." in t and "SECRET" not in t


@pytest.mark.asyncio
async def test_value_updated_card_escapes_hostile_channel_title(monkeypatch):
    cap = _Capture(monkeypatch)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: object())

    async def delete():
        return None

    upd = types.SimpleNamespace(message=types.SimpleNamespace(text="LONG", delete=delete),
                                effective_user=types.SimpleNamespace(id=1), effective_chat=types.SimpleNamespace(id=1))
    ctx = _ctx({fph.EDITING_FIELD_KEY: "side"})
    ctx.user_data[fph.FORWARD_AUDIT_DATA_KEY] = {"channel_info": {"title": HOSTILE}}
    await _unwrap(fph.correction_value_handler)(upd, ctx, None, types.SimpleNamespace(id=1, telegram_user_id=1))
    t = cap.sent[-1]["text"]
    assert t.startswith("✅ Value updated.") and ESC_B in t and "<i>" not in t


# ---- conversation_handlers (creation wizard) ----
from capitalguard.interfaces.telegram import conversation_handlers as ch


def _wiz_update(text=None, data=None):
    sent = []

    async def reply_html(m, **k):
        sent.append(m)

    async def answer(*a, **k):
        return None

    async def edit(*a, **k):
        return None

    msg = types.SimpleNamespace(text=text, reply_html=reply_html)
    q = types.SimpleNamespace(data=data, answer=answer, edit_message_reply_markup=edit, message=msg) if data else None
    return types.SimpleNamespace(message=None if q else msg, callback_query=q, effective_user=types.SimpleNamespace(id=1)), sent


def _wiz_ctx(valid):
    ms = types.SimpleNamespace(is_valid_symbol=lambda a, m: valid)
    return types.SimpleNamespace(user_data={ch.DRAFT_KEY: {"market": "Futures", "asset": "<b>x</b>&<i>Y"}}, bot=types.SimpleNamespace(username="b"))


async def _no_timeout(*a, **k):
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [False, True])
async def test_wizard_asset_cards_escape_typed_asset(monkeypatch, valid):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(is_valid_symbol=lambda a, m: valid))
    monkeypatch.setattr(ch, "side_market_keyboard", lambda m: None)
    upd, sent = _wiz_update(text="<b>x</b>&<i>y")
    await ch.asset_handler(upd, _wiz_ctx(valid))
    t = sent[-1]
    assert "&lt;i&gt;y" in t.lower() and "<i>" not in t.lower()


@pytest.mark.asyncio
async def test_wizard_type_card_escapes_asset_and_forged_order_type(monkeypatch):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)
    captured = []

    async def fake_edit(query, text=None, **k):
        captured.append(text)

    monkeypatch.setattr(ch, "safe_edit_message", fake_edit)
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(get_cached_price=None))
    upd, _ = _wiz_update(data="type_<i>Z")
    await ch.type_handler(upd, _wiz_ctx(True))
    t = captured[-1]
    assert "&lt;i&gt;y" in t.lower() and "&lt;i&gt;z" in t.lower() and "<i>" not in t.lower()



# ---- management exception echo (conversation_handlers) ----
from decimal import Decimal


class _Bot:
    def __init__(self):
        self.edits = []

    async def edit_message_text(self, **k):
        self.edits.append(k)


def _mgmt_update(text):
    async def delete():
        return None

    return types.SimpleNamespace(message=types.SimpleNamespace(text=text, delete=delete),
                                 effective_user=types.SimpleNamespace(id=1))


def _mgmt_ctx(extra):
    d = {ch.ORIGINAL_MESSAGE_CHAT_ID_KEY: 1, ch.ORIGINAL_MESSAGE_MESSAGE_ID_KEY: 2}
    d.update(extra)
    return types.SimpleNamespace(user_data=d, bot=_Bot())


_U = types.SimpleNamespace(id=1, telegram_user_id=1)
SECRET_EXC = "SECRET-<b>db</b>&"


@pytest.mark.asyncio
async def test_partial_close_price_exception_card_and_log_are_generic(monkeypatch, caplog):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    async def boom(*a, **k):
        raise RuntimeError(SECRET_EXC)

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(partial_close_async=boom))
    ctx = _mgmt_ctx({ch.PARTIAL_CLOSE_REC_ID_KEY: 5, ch.PARTIAL_CLOSE_PERCENT_KEY: Decimal("10")})
    with caplog.at_level(logging.DEBUG):
        await _unwrap(ch.partial_close_price_received)(_mgmt_update("100"), ctx, None, _U)
    t = ctx.bot.edits[-1]["text"]
    assert "SECRET" not in t and ch._GENERIC_USER_ERROR in t and "SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_user_trade_close_exception_card_and_log_are_generic(monkeypatch, caplog):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    async def boom(*a, **k):
        raise RuntimeError(SECRET_EXC)

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(close_user_trade_async=boom))
    ctx = _mgmt_ctx({ch.USER_TRADE_CLOSE_ID_KEY: 5})
    with caplog.at_level(logging.DEBUG):
        await _unwrap(ch.user_trade_close_price_received)(_mgmt_update("100"), ctx, None, _U)
    t = ctx.bot.edits[-1]["text"]
    assert "SECRET" not in t and ch._GENERIC_USER_ERROR in t and "SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_hostile_valueerror_from_service_is_not_shown(monkeypatch):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    async def boom(*a, **k):
        raise ValueError(SECRET_EXC)

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(close_user_trade_async=boom))
    ctx = _mgmt_ctx({ch.USER_TRADE_CLOSE_ID_KEY: 5})
    await _unwrap(ch.user_trade_close_price_received)(_mgmt_update("100"), ctx, None, _U)
    assert "SECRET" not in ctx.bot.edits[-1]["text"]


@pytest.mark.asyncio
async def test_partial_percent_static_validation_line_still_shown(monkeypatch):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)
    ctx = _mgmt_ctx({ch.PARTIAL_CLOSE_REC_ID_KEY: 5})
    await _unwrap(ch.partial_close_percent_received)(_mgmt_update("500"), ctx, None, _U)
    assert "Percentage must be between 0 and 100." in ctx.bot.edits[-1]["text"]


def test_safe_user_error_allowlist_semantics():
    assert ch._safe_user_error(ValueError("Recommendation not found.")) == "Recommendation not found."
    assert ch._safe_user_error(ValueError("Could not fetch market price for BTCUSDT.")) == "Could not fetch market price for BTCUSDT."
    for bad in (ValueError("Could not fetch market price for <b>x</b>."), ValueError("a", "b"), RuntimeError("Recommendation not found."), KeyError("x")):
        assert ch._safe_user_error(bad) == ch._GENERIC_USER_ERROR


# ---- master_reply_handler management branch ----
from capitalguard.domain.entities import UserType as _UT  # noqa: E402


def _master_ctx():
    st = {"original_message_chat_id": 1, "original_message_message_id": 2, "namespace": ch.CallbackNamespace.RECOMMENDATION.value,
          "action": "edit_sl", "item_id": 5, "item_type": "rec"}
    return types.SimpleNamespace(user_data={ch.AWAITING_INPUT_KEY: st}, bot=_Bot())


async def _master(monkeypatch, ctx, text="x"):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)
    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: object(), _to_entity=lambda x: object())))
    user = types.SimpleNamespace(id=1, telegram_user_id=1, user_type=ch.UserTypeEntity.ANALYST)
    await _unwrap(ch.master_reply_handler)(_mgmt_update(text), ctx, None, user)


@pytest.mark.asyncio
async def test_master_reply_invalid_input_hostile_validator_text_not_shown(monkeypatch, caplog):
    def boom(tok):
        raise ValueError(SECRET_EXC)

    monkeypatch.setattr(ch, "parse_number", boom)
    ctx = _master_ctx()
    with caplog.at_level(logging.DEBUG):
        await _master(monkeypatch, ctx)
    t = ctx.bot.edits[-1]["text"]
    assert t.startswith("⚠️ <b>Invalid Input:</b> ") and "SECRET" not in t and ch._GENERIC_USER_ERROR in t
    assert "SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_master_reply_real_bad_input_shows_static_line_without_echo(monkeypatch):
    ctx = _master_ctx()
    await _master(monkeypatch, ctx, text="<b>SECRET</b>")
    t = ctx.bot.edits[-1]["text"]
    assert "Invalid price format." in t and "SECRET" not in t


@pytest.mark.asyncio
async def test_master_reply_confirm_card_is_static_plus_number(monkeypatch):
    ctx = _master_ctx()
    await _master(monkeypatch, ctx, text="1.5")
    t = ctx.bot.edits[-1]["text"]
    assert "Confirm Action" in t and "Update Stop Loss to 1.5" in t


def test_safe_user_error_reuses_lifecycle_static_messages():
    assert ch._safe_user_error(ValueError("Trusted market price is unavailable")) == "Trusted market price is unavailable"
    assert ch._safe_user_error(ValueError("Trade #12 not found")) == "Trade #12 not found"
    assert ch._safe_user_error(ValueError("Only an activated UserTrade can be partially closed at a market price"))
    assert ch._safe_user_error(ValueError("Invalid SL: SECRET-<b>")) == "❌ وقف الخسارة غير صالح؛ لم يتغيّر شيء."
    assert ch._safe_user_error(ValueError("Trade #12 not found; SECRET")) == ch._GENERIC_USER_ERROR
    assert ch._safe_user_error(ValueError("Trade #<b>1</b> not found")) == ch._GENERIC_USER_ERROR


@pytest.mark.asyncio
async def test_partial_close_static_lifecycle_validation_is_preserved(monkeypatch):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    async def boom(*a, **k):
        raise ValueError("Partial close percentage must be positive")

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(partial_close_async=boom))
    ctx = _mgmt_ctx({ch.PARTIAL_CLOSE_REC_ID_KEY: 5, ch.PARTIAL_CLOSE_PERCENT_KEY: Decimal("10")})
    await _unwrap(ch.partial_close_price_received)(_mgmt_update("100"), ctx, None, _U)
    assert "Partial close percentage must be positive" in ctx.bot.edits[-1]["text"]


@pytest.mark.asyncio
async def test_user_trade_close_static_lifecycle_validation_is_preserved(monkeypatch):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    async def boom(*a, **k):
        raise ValueError("Only an activated UserTrade can be closed at a market price")

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(close_user_trade_async=boom))
    ctx = _mgmt_ctx({ch.USER_TRADE_CLOSE_ID_KEY: 5})
    await _unwrap(ch.user_trade_close_price_received)(_mgmt_update("100"), ctx, None, _U)
    assert "Only an activated UserTrade can be closed at a market price" in ctx.bot.edits[-1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("raised,expect_secret", [
    (ValueError("SECRET-<b>x</b>"), False),
    (ValueError("لم يتم تحليل أي أهداف صالحة."), True),
])
async def test_prices_handler_plain_reply_uses_allowlist(monkeypatch, raised, expect_secret):
    monkeypatch.setattr(ch, "handle_timeout", _no_timeout)

    def bad(*a, **k):
        raise raised

    monkeypatch.setattr(ch, "get_service", lambda *a, **k: types.SimpleNamespace(_validate_recommendation_data=bad))
    replies = []

    async def reply_text(t, **k):
        replies.append(t)

    msg = types.SimpleNamespace(text="1 2 3", reply_text=reply_text)
    ctx = types.SimpleNamespace(user_data={ch.DRAFT_KEY: {"order_type": "LIMIT", "side": "LONG", "asset": "A"}})
    await ch.prices_handler(types.SimpleNamespace(message=msg), ctx)
    assert ("أهداف" in replies[-1]) == expect_secret and "SECRET" not in replies[-1]


def test_prices_error_pattern_and_types():
    from capitalguard.application.services.creation_service import RecommendationValidationError as R
    assert ch._safe_prices_error(R("Target 2 price invalid (must be > 0).")) == "أدخل سعراً أكبر من صفر لكل هدف."
    assert ch._safe_prices_error(R("Target <b> price invalid (must be > 0).")) == ch._GENERIC_PRICES_ERROR
    assert ch._safe_prices_error(R("Target 2 price invalid (must be > 0).", "x")) == ch._GENERIC_PRICES_ERROR


def test_prices_error_rejects_unknown_valueerror_subclass():
    class Sub(ValueError):
        pass

    assert ch._safe_prices_error(Sub("LONG SL must be < Entry.")) == ch._GENERIC_PRICES_ERROR
