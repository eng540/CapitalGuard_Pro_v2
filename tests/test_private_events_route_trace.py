"""Synthetic private command routing and delivery evidence, with no real Telegram calls."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import Bot, Update
from telegram.ext import CommandHandler

from capitalguard.interfaces.telegram import commands, handler_flow as flow


def _update(text="/events SYNTHETIC_REF", *, chat_type="private", entity=True):
    return Update.de_json({
        "update_id": 123211,
        "message": {"message_id": 321987, "date": 2000000000, "text": text,
                    "entities": ([{"type": "bot_command", "offset": 0, "length": 7}] if entity else []),
                    "chat": {"id": 543912, "type": chat_type}},
    }, Bot("123:synthetic"))


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("private_events_route")]


@pytest.mark.parametrize("options", [dict(chat_type="group"), dict(text="/export SYNTHETIC_REF"), dict(entity=False)])
def test_no_log_for_groups_other_commands_or_untyped_text(options, caplog):
    with caplog.at_level("INFO"), flow.track_private_events_dispatch(_update(**options)):
        flow.set_events_route_stage(flow.EventsRouteStage.DISPATCHED)
    assert not _lines(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize("path,expected", [
    ("not_dispatched", "not_dispatched"),
    ("dispatched", "dispatched"),
    ("authorized", "authorized_handler_entered"),
    ("accepted", "result_accepted_by_telegram"),
    ("reply_error", "reply_failed"),
    ("fallback", "result_reply_failed_fallback_accepted"),
    ("status", "status_accepted_by_telegram"),
])
async def test_logs_exactly_one_fixed_status_and_never_payload(path, expected, caplog, monkeypatch):
    async def body(*args):
        if path == "dispatched":
            return
        flow.set_events_route_stage(flow.EventsRouteStage.AUTHORIZED_HANDLER_ENTERED)
        if path == "authorized":
            return
        rejected = path in {"reply_error", "fallback"}
        message = NS(reply_html=AsyncMock(side_effect=RuntimeError("SENSITIVE_PROVIDER_ERROR") if rejected else None))
        if rejected:
            with pytest.raises(RuntimeError):
                await commands._events_reply(message, "SYNTHETIC_RESULT", result=True)
            if path == "fallback":
                await commands._events_reply(NS(reply_html=AsyncMock()), "SYNTHETIC_STATUS")
        else:
            await commands._events_reply(message, "SYNTHETIC_RESULT", result=path != "status")

    monkeypatch.setattr(commands, "events_cmd", body)
    app = NS(add_handler=lambda handler: handlers.append(handler))
    handlers = []
    commands.register_commands(app)
    callback = next(h.callback for h in handlers if isinstance(h, CommandHandler) and h.commands == {"events"})
    with caplog.at_level("INFO"), flow.track_private_events_dispatch(_update()):
        if path != "not_dispatched":
            await callback(NS(), NS())
    assert _lines(caplog) == [f"private_events_route stage={expected}"]
    assert flow._events_stage.get() is None



@pytest.mark.asyncio
async def test_real_webhook_checks_auth_first_and_traces_only_once(caplog, monkeypatch):
    from fastapi import HTTPException
    from capitalguard.interfaces.api import main

    update = _update()
    monkeypatch.setattr(main.settings, "TELEGRAM_WEBHOOK_SECRET", "synthetic-test-secret")
    monkeypatch.setattr(main, "_SEEN_UPDATES", main.OrderedDict())

    async def dispatched(received):
        assert received.message.message_id == update.message.message_id
        with_reply = NS(reply_html=AsyncMock())
        await commands._events_reply(with_reply, "SYNTHETIC_REPLY", result=True)

    process = AsyncMock(side_effect=dispatched)
    req = NS(json=AsyncMock(return_value=update.to_dict()),
             app=NS(state=NS(ptb_app=NS(bot=update.get_bot(), process_update=process))))
    with caplog.at_level("INFO"):
        with pytest.raises(HTTPException) as error:
            await main.telegram_webhook(req, "bad-token")
        assert error.value.status_code == 403
        req.json.assert_not_awaited()
        process.assert_not_awaited()
        assert not _lines(caplog)
        assert await main.telegram_webhook(req, "synthetic-test-secret") == {"status": "ok"}
        assert await main.telegram_webhook(req, "synthetic-test-secret") == {"status": "ok"}
    assert process.await_count == 1
    assert _lines(caplog) == ["private_events_route stage=result_accepted_by_telegram"]
    assert all(term not in caplog.text for term in ("321987", "543912", "123211", "SYNTHETIC_REF", "SYNTHETIC_REPLY"))



def test_marker_is_visible_under_default_uvicorn_startup_without_root_or_transport_info():
    import os
    from pathlib import Path
    import subprocess
    import sys

    # A fresh interpreter avoids pytest's logging handlers or set_level overrides.
    # Config uses the same defaults as the deployed supervisor's uvicorn CLI.
    script = """
import logging
from uvicorn import Config
from telegram import Update
from capitalguard.interfaces.telegram import handler_flow as flow
Config("capitalguard.interfaces.api.main:app")
assert not logging.getLogger("capitalguard.interfaces.telegram.handler_flow").isEnabledFor(logging.INFO)
assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
assert not logging.getLogger().isEnabledFor(logging.INFO)
logging.getLogger("capitalguard.interfaces.telegram.handler_flow").info("unrelated-not-emitted")
update = Update.de_json({"update_id": 123, "message": {"message_id": 123, "date": 2000000000,
    "chat": {"type": "private", "id": 345}, "text": "/events SYNTHETIC_REF",
    "entities": [{"type": "bot_command", "offset": 0, "length": 7}]}}, None)
with flow.track_private_events_dispatch(update):
    flow.set_events_route_stage(flow.EventsRouteStage.DISPATCHED)
"""
    # pytest amends sys.path only in its own process; the container exports PYTHONPATH=/app/src.
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    r = subprocess.run([sys.executable, "-c", script], env=env, text=True, capture_output=True, timeout=15)
    assert r.returncode == 0, r.stderr
    assert r.stderr.count("private_events_route stage=dispatched") == 1
    assert "unrelated-not-emitted" not in r.stderr + r.stdout
    assert "SYNTHETIC_REF" not in r.stderr + r.stdout


def test_sink_failure_preserves_original_exception_and_outer_context(monkeypatch):
    sink_error = RuntimeError("synthetic-sink-failure")
    original_error = ValueError("synthetic-handler-failure")

    def fail(*_):
        raise sink_error

    monkeypatch.setattr(flow._events_route_log, "info", fail)
    outer = flow._events_stage.set(flow.EventsRouteStage.DISPATCHED)
    try:
        with pytest.raises(ValueError) as error:
            with flow.track_private_events_dispatch(_update()):
                raise original_error
        assert error.value is original_error
        assert flow._events_stage.get() is flow.EventsRouteStage.DISPATCHED
    finally:
        flow._events_stage.reset(outer)
    assert flow._events_stage.get() is None


@pytest.mark.asyncio
async def test_sink_failure_does_not_change_webhook_or_reply(monkeypatch, caplog):
    from capitalguard.interfaces.api import main

    update = _update()
    monkeypatch.setattr(main.settings, "TELEGRAM_WEBHOOK_SECRET", "synthetic-test-secret")
    monkeypatch.setattr(main, "_SEEN_UPDATES", main.OrderedDict())
    send_reply = AsyncMock()
    async def reply(_):
        await commands._events_reply(NS(reply_html=send_reply), "SYNTHETIC_REPLY", result=True)

    process = AsyncMock(side_effect=reply)

    def fail(*_):
        raise RuntimeError("synthetic-sink-failure")

    monkeypatch.setattr(flow._events_route_log, "info", fail)
    req = NS(json=AsyncMock(return_value=update.to_dict()),
             app=NS(state=NS(ptb_app=NS(bot=update.get_bot(), process_update=process))))
    assert await main.telegram_webhook(req, "synthetic-test-secret") == {"status": "ok"}
    send_reply.assert_awaited_once_with("SYNTHETIC_REPLY")
    process.assert_awaited_once()
    assert flow._events_stage.get() is None
    assert "Error processing Telegram update" not in caplog.text
    assert "private_events_route:emit: RuntimeError" in caplog.text
    assert "synthetic-sink-failure" not in caplog.text
