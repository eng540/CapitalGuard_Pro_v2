import logging
import types

import pytest

from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback

SECRET = "SECRET-dsn-postgres://u:p@h/db"


class _Sub(ValueError):
    pass


def _ctx(state=None, sent=None):
    """sent: optional list that collects the text of outcome messages the handler sends as normal bot messages
    (the handler no longer relies on a second callback answer for the outcome)."""
    async def send_message(chat_id=None, text=None, **k):
        if sent is not None:
            sent.append(text)
    return types.SimpleNamespace(user_data={"last_input_state": {**state, "ts": __import__("time").time()}} if state else {}, bot=types.SimpleNamespace(username="bot", send_message=send_message))


def _lifecycle(exc):
    async def boom(*a, **k):
        raise exc

    return types.SimpleNamespace(update_sl_for_user_async=boom, repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(exc)))


async def _text_input(monkeypatch, exc, caplog):
    replies = []

    async def reply_text(t, **k):
        replies.append(t)

    lc = _lifecycle(exc)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc)
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text="95", reply_text=reply_text))
    ctx = _ctx({"action": mh.ManagementAction.EDIT_SL.value, "rec_id": 1, "chat_id": 1, "message_id": 1})
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        # D: input stages an old->new confirmation; the lifecycle error
        # surfaces only when the user confirms.
        await mh.PortfolioController.handle_text_input(upd, ctx, None, user)
        assert replies and "تأكيد تعديل" in replies[0]
        replies.clear()
        async def _answer(*a, **k): pass
        async def _edit(t, **k): replies.append(t)
        confirm = types.SimpleNamespace(callback_query=types.SimpleNamespace(
            answer=_answer, edit_message_text=_edit, message=types.SimpleNamespace(chat_id=1, message_id=1)))
        await mh.PortfolioController.handle_edit_confirm(
            confirm, ctx, None, user, TypedCallback.parse(f"mgmt:confirm_edit:1:{ctx.user_data['last_input_state']['edit_token']}"))
    return replies


@pytest.mark.asyncio
async def test_text_input_unexpected_error_is_generic_and_logs_type_only(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, RuntimeError(SECRET), caplog)
    assert replies == ["❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."]
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_text_input_validation_value_error_still_shown(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, ValueError("LONG SL must be < Entry."), caplog)
    assert replies == ["❌ وقف LONG يجب أن يكون تحت سعر الدخول. لم يتغيّر شيء."]


@pytest.mark.asyncio
async def test_text_input_plain_value_error_with_secret_is_generic(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, ValueError(SECRET), caplog)
    assert replies == ["❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."] and SECRET not in caplog.text


@pytest.mark.parametrize("exc,expected", [
    (ValueError("Trade #12 not found"), "❌ العنصر غير موجود أو لم يعد متاحاً لحسابك."),
    (ValueError("Cannot close. Status is CLOSED"), "❌ لا يمكن الإغلاق الآن؛ الحالة: توصية مغلقة."),
    (ValueError("Invalid SL: " + SECRET), "❌ وقف الخسارة غير صالح؛ لم يتغيّر شيء."),
    (ValueError("Invalid Targets: " + SECRET), "❌ الأهداف غير صالحة؛ لم يتغيّر شيء."),
    (ValueError("Cannot move to BE: " + SECRET), "❌ تعذّر نقل الوقف إلى التعادل؛ لم يتغيّر شيء."),
    (ValueError("Trade #12 not found " + SECRET), "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."),
    (ValueError("Cannot close. Status is " + SECRET), "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."),
    (ValueError("Access Denied"), "❌ هذا الإجراء لصاحب التوصية وحده؛ لم يتغيّر شيء. لم يتغيّر شيء."),
])
def test_user_error_text_allowlist(exc, expected):
    out = mh._user_error_text(exc)
    assert out == expected and SECRET not in out


@pytest.mark.asyncio
async def test_text_input_value_error_subclass_is_not_shown(monkeypatch, caplog):
    replies = await _text_input(monkeypatch, _Sub(SECRET), caplog)
    assert replies == ["❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."] and SECRET not in caplog.text


@pytest.mark.asyncio
async def test_immediate_action_unexpected_error_alert_is_generic(monkeypatch, caplog):
    answers = []

    async def answer(text=None, **k):
        answers.append(text)

    lc = types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET))))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc if name == "lifecycle_service" else object())
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse(f"mgmt:{mh.ManagementAction.MOVE_TO_BE.value}:1")
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_immediate_action(upd, _ctx(sent=answers), None, user, cb)
    assert answers[-1] == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."
    assert all(SECRET not in str(a) for a in answers) and SECRET not in caplog.text


@pytest.mark.asyncio
async def test_safe_edit_message_failure_logs_type_only(caplog):
    class Bot:
        async def edit_message_text(self, **k):
            raise RuntimeError(SECRET)

    with caplog.at_level(logging.DEBUG):
        ok = await mh.safe_edit_message(Bot(), 1, 2, "x")
    assert ok is False and SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_partial_close_fixed_error_alert_is_generic(monkeypatch, caplog):
    answers = []

    async def answer(text=None, **k):
        answers.append(text)

    lc = types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET))))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc if name == "lifecycle_service" else object())
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse("mgmt:partial:1:50")
    user = types.SimpleNamespace(id=1, telegram_user_id=1)
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_partial_close_fixed(upd, _ctx(sent=answers), None, user, cb)
    assert answers[-1] == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."
    assert all(SECRET not in str(a) for a in answers) and SECRET not in caplog.text


def test_value_error_subclass_never_shown_even_with_allowlisted_text():
    assert mh._user_error_text(_Sub("Access Denied")) == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."


from capitalguard.domain.protection_policy import ProtectionPolicy, ProtectionPolicyError


@pytest.mark.parametrize("kwargs,shown", [
    (dict(mode="FIXED", side="LONG", entry=0, stop_loss=100, profit_stop_price=110), "entry must be positive for active protection"),
    (dict(mode="FIXED", side="LONG", entry=100, stop_loss=90, profit_stop_price=None), "FIXED requires a positive profit stop price"),
])
def test_real_policy_validation_messages_stay_visible(kwargs, shown):
    from decimal import Decimal
    kw = {k: (Decimal(str(v)) if isinstance(v, (int, float)) else v) for k, v in kwargs.items()}
    try:
        ProtectionPolicy(active=True, **kw).validate()
    except ProtectionPolicyError as exc:
        assert mh._user_error_text(exc) == "❌ القيمة غير صالحة لهذا الحقل؛ راجع القيمة الحالية والمثال ثم أعد المحاولة. لم يتغيّر شيء."
    else:
        pytest.fail("policy did not raise")


def test_policy_error_with_echoed_or_unknown_text_is_generic():
    assert mh._user_error_text(ProtectionPolicyError("Unsupported protection mode: " + SECRET)) == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."
    assert mh._user_error_text(ProtectionPolicyError(SECRET + " must be numeric")) == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."
    class _PSub(ProtectionPolicyError):
        pass
    assert mh._user_error_text(_PSub("LONG stop_loss must be below entry")) == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."


@pytest.mark.asyncio
async def test_hub_failure_logs_type_only_and_replies_generic(monkeypatch, caplog):
    replies = []

    async def reply_text(t, **k):
        replies.append(t)

    # No 30s hub cache (abolished 2026-12-29: a cached hub beside fresh
    # lists was itself a /open counter conflict); the hub always reads
    # fresh, so a performance-service failure surfaces immediately.
    assert not hasattr(mh, "core_cache")
    perf = types.SimpleNamespace(get_trader_performance_report=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET)))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: perf if name == "performance_service" else object())
    upd = types.SimpleNamespace(effective_chat=types.SimpleNamespace(type="private"),
                                effective_message=types.SimpleNamespace(reply_text=reply_text))
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.show_hub(upd, _ctx(), None, types.SimpleNamespace(id=1, telegram_user_id=1))
    assert replies == ["⚠️ تعذّر تحميل المحفظة."] and SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_public_refresh_failure_logs_type_only(monkeypatch, caplog):
    answers = []

    async def answer(text=None, **k):
        answers.append(text)

    lc = types.SimpleNamespace(repo=types.SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET))))
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: lc if name == "lifecycle_service" else object())
    upd = types.SimpleNamespace(effective_chat=types.SimpleNamespace(type="channel"),
                                callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse("mgmt:refresh:1")
    with caplog.at_level(logging.DEBUG):
        await mh.PortfolioController.handle_refresh(upd, _ctx(), None, None, cb)
    assert answers[-1] == "⚠️ تعذّر تحديث البطاقة" and SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.asyncio
async def test_guest_redirect_failure_logs_type_only(monkeypatch, caplog):
    async def answer(*a, **k):
        raise RuntimeError(SECRET)

    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, data="x"))
    with caplog.at_level(logging.DEBUG):
        await __import__("inspect").unwrap(mh.on_public_refresh_callback)(upd, _ctx(), None, db_user=types.SimpleNamespace(is_active=False))
    assert SECRET not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.parametrize("msg", [
    "Trade #" + SECRET + " not found",
    "Trade #12a not found",
    "Trade #" + "9" * 19 + " not found",
    "LONG breakeven SL cannot be more than " + SECRET + "% above entry.",
    "SHORT breakeven SL cannot be more than 1.5%x below entry.",
    "LONG breakeven SL cannot be more than 0.5% above entry.\n" + SECRET,
    "Target 1x price invalid.",
    "Cannot close. Status is " + SECRET,
    "note: Invalid SL: " + SECRET,
    "x Invalid Targets: " + SECRET,
    "\nCannot move to BE: " + SECRET,
])
def test_pattern_slots_and_wrapped_prefix_reject_smuggled_text(msg):
    assert mh._user_error_text(ValueError(msg)) == "❌ حدث خطأ غير متوقع؛ لم يُجزم بتطبيق التغيير. راجع القيمة الحالية قبل التكرار."


@pytest.mark.parametrize("msg", [
    "LONG breakeven SL cannot be more than 0.5% above entry.",
    "SHORT breakeven SL cannot be more than 1.5% below entry.",
    "Target 2 price invalid.",
])
def test_pattern_shapes_still_shown(msg):
    assert mh._user_error_text(ValueError(msg)) == "❌ القيمة غير صالحة لهذا الحقل؛ راجع القيمة الحالية والمثال ثم أعد المحاولة. لم يتغيّر شيء."
