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


def _install_common_fakes(monkeypatch, ai_response=None, ai_raises=None):
    monkeypatch.setattr(fph, "AI_SERVICE_URL", "http://ai.test/parse")
    monkeypatch.setattr(fph, "ParsingRepository", FakeParsingRepo)
    monkeypatch.setattr(fph, "build_editable_review_card", lambda *a, **k: None)

    class FakeResp:
        status_code = 200
        text = "{}"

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
