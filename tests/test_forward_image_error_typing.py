"""Forward/image parsing error typing: user-facing strings, stored
result_data, and logs must carry no exception text and no tracebacks.

Covers smart_safe_edit (parse-entities retry and generic retry-exhaustion)
and forwarded_message_handler failure paths (invalid AI data and unexpected
error), plus the image handler's error-string construction via the module.
"""
import logging
import types

from datetime import datetime, timezone

import pytest
from telegram.error import BadRequest

from capitalguard.interfaces.telegram import forward_parsing_handler as fph

SECRET = "s3cr3t-parse-detail-DO-NOT-LEAK-5f4e3d"


class FakeBot:
    def __init__(self, failures=()):
        self.calls = []
        self.failures = list(failures)

    async def edit_message_text(self, **kw):
        self.calls.append(kw)
        if self.failures:
            raise self.failures.pop(0)
        return True


def _assert_logs_clean(caplog):
    for rec in caplog.records:
        assert SECRET not in rec.getMessage()
        assert rec.exc_info is None, "traceback must not be attached"


@pytest.mark.asyncio
async def test_smart_safe_edit_parse_retry_is_typed(caplog):
    bot = FakeBot(failures=[BadRequest(f"can't parse entities: {SECRET}")])
    with caplog.at_level(logging.DEBUG):
        ok = await fph.smart_safe_edit(bot, 1, 2, text="<b>hi</b>", parse_mode="HTML")
    assert ok is True
    assert len(bot.calls) == 2
    assert bot.calls[1]["parse_mode"] is None, "clean retry must drop parse_mode"
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_smart_safe_edit_unexpected_failure_is_typed(caplog, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(fph.asyncio, "sleep", no_sleep)
    bot = FakeBot(failures=[RuntimeError(SECRET), RuntimeError(SECRET), RuntimeError(SECRET)])
    with caplog.at_level(logging.DEBUG):
        ok = await fph.smart_safe_edit(bot, 1, 2, text="x", parse_mode="HTML")
    assert ok is False
    assert len(bot.calls) == 3, "bounded retry semantics unchanged"
    _assert_logs_clean(caplog)


def _make_update_and_context(bot):
    chat = types.SimpleNamespace(id=10)
    origin = types.SimpleNamespace(
        date=datetime.now(timezone.utc),
        chat=types.SimpleNamespace(id=99, title="Chan"),
    )
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)
        return types.SimpleNamespace(message_id=len(replies), chat=chat)

    message = types.SimpleNamespace(
        text="BUY BTCUSDT entry 50000 stop 49000 targets 52000",
        forward_origin=origin,
        reply_text=reply_text,
    )
    update = types.SimpleNamespace(message=message)
    context = types.SimpleNamespace(user_data={}, bot=bot)
    return update, context, replies


class FakeParsingRepo:
    attempts = None

    def __init__(self, session):
        pass

    def add_attempt(self, **kw):
        return types.SimpleNamespace(id=7)

    def update_attempt(self, **kw):
        FakeParsingRepo.attempts = kw


def _install_common_fakes(monkeypatch, ai_response=None, ai_raises=None, ai_status=200, ai_text="{}"):
    monkeypatch.setattr(fph, "AI_SERVICE_URL", "http://ai.test/parse")
    monkeypatch.setattr(fph, "ParsingRepository", FakeParsingRepo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)

    class FakeResp:
        status_code = ai_status
        text = ai_text

        def json(self):
            return ai_response

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            if ai_raises is not None:
                raise ai_raises
            return FakeResp()

    monkeypatch.setattr(fph.httpx, "AsyncClient", lambda *a, **k: FakeClient())


@pytest.mark.asyncio
async def test_forward_invalid_ai_data_is_static_everywhere(monkeypatch, caplog):
    bot = FakeBot()
    update, context, _ = _make_update_and_context(bot)
    _install_common_fakes(
        monkeypatch,
        ai_response={"status": "success", "parser_path_used": "ai", "latency_ms": 1,
                     "data": {"asset": "BTCUSDT", "side": "LONG", "entry": "x",
                              "stop_loss": "y", "targets": []}},
    )

    def boom(_v):
        raise ValueError(f"bad number {SECRET}")

    monkeypatch.setattr(fph, "parse_number", boom)
    handler = fph.forwarded_message_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        res = await handler(update, context, db_session=types.SimpleNamespace(commit=lambda: None),
                            db_user=types.SimpleNamespace(id=1))
    stored = FakeParsingRepo.attempts["result_data"]["error"]
    assert stored == "Analysis failed: the service returned unusable data."
    assert SECRET not in stored
    edited = " ".join(str(c.get("text")) for c in bot.calls)
    assert SECRET not in edited
    _assert_logs_clean(caplog)
    assert res is not None


@pytest.mark.asyncio
async def test_forward_unexpected_error_is_static_everywhere(monkeypatch, caplog):
    bot = FakeBot()
    update, context, _ = _make_update_and_context(bot)
    _install_common_fakes(monkeypatch, ai_raises=RuntimeError(SECRET))
    handler = fph.forwarded_message_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        await handler(update, context, db_session=types.SimpleNamespace(commit=lambda: None),
                      db_user=types.SimpleNamespace(id=1))
    stored = FakeParsingRepo.attempts["result_data"]["error"]
    assert stored == "An unexpected error occurred. Please try again."
    assert SECRET not in stored
    edited = " ".join(str(c.get("text")) for c in bot.calls)
    assert SECRET not in edited
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_forward_ai_http_error_drops_response_body(monkeypatch, caplog):
    """The status>=400 log must carry the status only; a mutation restoring
    response.text must fail this test via the SECRET assertions."""
    bot = FakeBot()
    update, context, _ = _make_update_and_context(bot)
    _install_common_fakes(monkeypatch, ai_response={}, ai_status=500, ai_text=SECRET)
    handler = fph.forwarded_message_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        await handler(update, context, db_session=types.SimpleNamespace(commit=lambda: None),
                      db_user=types.SimpleNamespace(id=1))
    assert any("HTTP 500" in rec.getMessage() for rec in caplog.records)
    stored = FakeParsingRepo.attempts["result_data"]["error"]
    assert stored == "Error 500: Analysis service failed."
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [
    (503, "The analysis service is busy right now. Please try again in a few minutes."),
    (429, "The analysis service is busy right now. Please try again in a few minutes."),
    (504, "The analysis service is busy right now. Please try again in a few minutes."),
    (400, "Error 400: Analysis service failed."),
    (422, "Error 422: Analysis service failed."),
    (500, "Error 500: Analysis service failed."),
])
async def test_forward_ai_busy_statuses_get_an_honest_busy_text(monkeypatch, caplog, status, expected):
    """Only busy statuses (429/502/503/504) read as busy; 4xx and 500 keep the plain error; the body never leaks."""
    bot = FakeBot()
    update, context, _ = _make_update_and_context(bot)
    _install_common_fakes(monkeypatch, ai_response={}, ai_status=status, ai_text=SECRET)
    handler = fph.forwarded_message_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        await handler(update, context, db_session=types.SimpleNamespace(commit=lambda: None),
                      db_user=types.SimpleNamespace(id=1))
    stored = FakeParsingRepo.attempts["result_data"]["error"]
    assert stored == expected
    assert SECRET not in stored
    # Still a recorded failure (never a verdict, never an empty result), and the user is shown that same text.
    assert FakeParsingRepo.attempts["was_successful"] is False
    assert FakeParsingRepo.attempts["result_data"] == {"error": expected}
    edited = " ".join(str(c.get("text")) for c in bot.calls)
    assert expected in edited
    assert SECRET not in edited
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_smart_safe_edit_telegram_error_exhaustion_typed(caplog, monkeypatch):
    from telegram.error import TelegramError

    async def no_sleep(_):
        return None

    monkeypatch.setattr(fph.asyncio, "sleep", no_sleep)
    bot = FakeBot(failures=[TelegramError(SECRET)] * 3)
    with caplog.at_level(logging.DEBUG):
        ok = await fph.smart_safe_edit(bot, 1, 2, text="x", parse_mode="HTML")
    assert ok is False and len(bot.calls) == 3
    err_records = [r for r in caplog.records if r.name == "capitalguard.errors"]
    assert err_records, "loge receiver must record the exhaustion"
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_template_suggestion_failure_static_reply(monkeypatch, caplog):
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)

    query = types.SimpleNamespace(
        answer=_async_noop,
        data="cb",
        message=types.SimpleNamespace(chat=types.SimpleNamespace(id=1), message_id=2,
                                      text_html="t", reply_text=reply_text),
    )
    update = types.SimpleNamespace(callback_query=query)
    context = types.SimpleNamespace(user_data={}, bot=FakeBot())
    monkeypatch.setattr(fph.CallbackBuilder, "parse",
                        staticmethod(lambda _d: {"action": fph.CallbackAction.CONFIRM.value, "params": ["7"]}))

    def boom_repo(session):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(fph, "ParsingRepository", boom_repo)
    rolled = {"n": 0}

    def rollback():
        rolled["n"] += 1

    handler = fph.save_template_confirm_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        await handler(update, context, db_session=types.SimpleNamespace(rollback=rollback),
                      db_user=types.SimpleNamespace(id=1))
    assert replies == ["❌ Error submitting template suggestion. Please try again."]
    assert rolled["n"] == 1
    _assert_logs_clean(caplog)


async def _async_noop(*a, **k):
    return None


@pytest.mark.asyncio
async def test_image_handler_critical_error_static_reply(monkeypatch, caplog):
    """The image forward path must reply with static text on a critical parse
    error; a mutation restoring f"{e}" in the log must fail via SECRET checks."""
    bot = FakeBot()
    chat = types.SimpleNamespace(id=10)
    origin = types.SimpleNamespace(
        date=datetime.now(timezone.utc),
        chat=types.SimpleNamespace(id=99, title="Chan"),
    )
    replies = []

    async def reply_text(text, **kw):
        replies.append(text)
        return types.SimpleNamespace(message_id=len(replies), chat=chat)

    message = types.SimpleNamespace(
        photo=[types.SimpleNamespace(file_id="fid")],
        forward_origin=origin,
        reply_text=reply_text,
        reply_html=_async_noop,
    )
    update = types.SimpleNamespace(message=message)
    context = types.SimpleNamespace(user_data={}, bot=bot)
    _install_common_fakes(monkeypatch)

    class BoomImgService:
        async def parse_image_from_file_id(self, user_id, file_id, **kw):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(fph, "get_service", lambda *a, **k: BoomImgService())
    handler = fph.forwarded_photo_handler.__wrapped__.__wrapped__
    with caplog.at_level(logging.DEBUG):
        await handler(update, context, db_session=types.SimpleNamespace(commit=lambda: None),
                      db_user=types.SimpleNamespace(id=1))
    edited = " ".join(str(c.get("text")) for c in bot.calls)
    assert "An unexpected error occurred. Please try again." in edited
    assert SECRET not in edited
    _assert_logs_clean(caplog)


class _BoomServices:
    def get(self, _k):
        raise RuntimeError(SECRET)


def _fake_request():
    return types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(services=_BoomServices()))
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,args", [
    ("get_analyst_channels", ("init", None)),
    ("get_user_portfolio", ("init", None)),
    ("get_user_performance", ("init", None)),
    ("get_user_funnel", ("init", None)),
])
async def test_webapp_endpoints_return_typed_errors(endpoint, args, monkeypatch, caplog):
    from capitalguard.interfaces.api.routers import webapp

    def boom_validate(*a, **k):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(webapp, "validate_telegram_data", boom_validate)
    fn = getattr(webapp, endpoint)
    real_args = tuple(_fake_request() if a is None else a for a in args)
    with caplog.at_level(logging.DEBUG):
        res = await fn(*real_args)
    assert res == {"ok": False, "error": "Unable to load this data now"}  # W3: safe fixed envelope; the exception type stays in the private log only
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_webapp_signal_details_returns_typed_error(caplog):
    from capitalguard.interfaces.api.routers import webapp

    with caplog.at_level(logging.DEBUG):
        res = await webapp.get_signal_details(1, _fake_request())
    assert res == {"ok": False, "error": "Unable to load this data now"}  # W3: safe fixed envelope; the exception type stays in the private log only
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_smart_safe_edit_badrequest_parse_retry_exhaustion_typed(caplog):
    """BadRequest parse-failure path: inline retry fails too -> loge.error typed.
    A mutation restoring raw {e_retry} must fail via the SECRET assertions."""
    from telegram.error import BadRequest

    bot = FakeBot(failures=[BadRequest("can't parse entities"), RuntimeError(SECRET)])
    with caplog.at_level(logging.DEBUG):
        ok = await fph.smart_safe_edit(bot, 1, 2, text="<b>x</b>", parse_mode="HTML")
    assert ok is False and len(bot.calls) == 2
    assert any(r.name == "capitalguard.errors" and "even after retry" in r.getMessage()
               for r in caplog.records)
    _assert_logs_clean(caplog)


@pytest.mark.asyncio
async def test_smart_safe_edit_generic_badrequest_typed(caplog):
    """Generic BadRequest: fail-fast, loge.warning typed. A mutation restoring
    raw {e} must fail via the SECRET assertions."""
    from telegram.error import BadRequest

    bot = FakeBot(failures=[BadRequest(SECRET)])
    with caplog.at_level(logging.DEBUG):
        ok = await fph.smart_safe_edit(bot, 1, 2, text="x", parse_mode="HTML")
    assert ok is False and len(bot.calls) == 1
    assert any(r.name == "capitalguard.errors" and "Handled BadRequest" in r.getMessage()
               for r in caplog.records)
    _assert_logs_clean(caplog)
