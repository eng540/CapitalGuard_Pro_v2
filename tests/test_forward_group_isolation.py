"""A private forward must have exactly ONE outcome through the real Application (group 0 and group 1).

PTB runs one handler per group; group 1 still runs after a group-0 handler unless ApplicationHandlerStop is raised.
These tests drive Application.process_update with real Update objects and the real registration order.
"""
import asyncio
from datetime import datetime, timezone

import pytest
from telegram import Update, User
from telegram.ext import Application, ApplicationHandlerStop, ConversationHandler

from capitalguard.interfaces.telegram import channel_linking_handler as link
from capitalguard.interfaces.telegram import forward_parsing_handler as fwd
from capitalguard.interfaces.telegram import historical_forwarding_handler as hist

CALLS = []


def _mk_app(monkeypatch, direct_behavior="reject"):
    CALLS.clear()

    async def link_entry(update, context):
        CALLS.append("link_entry")
        return link.AWAITING_CHANNEL_FORWARD

    async def link_forward(update, context, **k):
        CALLS.append("link_forward")
        return ConversationHandler.END

    async def direct(update, context, **k):
        CALLS.append("direct_historical")
        if direct_behavior == "reject":
            return None

    async def legacy_text(update, context, **k):
        CALLS.append("LEGACY_TEXT_AI_CARD")
        return ConversationHandler.END

    async def legacy_photo(update, context, **k):
        CALLS.append("LEGACY_PHOTO_AI_CARD")
        return ConversationHandler.END

    monkeypatch.setattr(link, "link_channel_entry", link_entry)
    monkeypatch.setattr(link, "received_channel_forward", link_forward)
    monkeypatch.setattr(hist, "direct_historical_forward_handler", direct)
    monkeypatch.setattr(fwd, "forwarded_message_handler", legacy_text)
    monkeypatch.setattr(fwd, "forwarded_photo_handler", legacy_photo)
    app = Application.builder().token("123456:TEST-TOKEN-NOT-REAL").build()
    app.bot._bot_user = User(id=1, first_name="bot", is_bot=True, username="cg_test_bot")  # what get_me would set
    app._initialized = True  # Application.initialize() calls get_me over the network; process_update only checks the flag
    # The real registration order from register_all_handlers, limited to the handlers that touch forwards.
    link.register_channel_linking_handler(app)
    hist.register_historical_forwarding_handlers(app)
    fwd.register_forward_parsing_handlers(app)
    return app


def _update(app, text=None, photo=False, forwarded=True, update_id=1):
    d = {"update_id": update_id, "message": {
        "message_id": update_id, "date": int(datetime.now(timezone.utc).timestamp()),
        "chat": {"id": 5, "type": "private"}, "from": {"id": 9, "is_bot": False, "first_name": "t"},
    }}
    m = d["message"]
    if forwarded:
        m["forward_origin"] = {"type": "channel", "date": m["date"], "chat": {"id": -1001, "type": "channel", "title": "T"}, "message_id": 3}
    if text:
        m["text"] = text
        if text.startswith("/"):
            m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if photo:
        m["photo"] = [{"file_id": "f", "file_unique_id": "u", "width": 10, "height": 10}]
    return Update.de_json(d, app.bot)


async def _run(app, *updates):
    for u in updates:
        await app.process_update(u)


def test_link_forward_has_only_the_link_outcome(monkeypatch):
    app = _mk_app(monkeypatch)
    asyncio.run(_run(app, _update(app, "/link_channel", forwarded=False, update_id=1),
                     _update(app, "some channel post long enough text", update_id=2)))
    assert CALLS == ["link_entry", "link_forward"], CALLS


def test_rejected_historical_forward_does_not_fall_through_to_the_legacy_ai_card(monkeypatch):
    app = _mk_app(monkeypatch, "reject")
    asyncio.run(_run(app, _update(app, "TEST ONLY: verification message. Not a signal.")))
    assert CALLS == ["direct_historical"], CALLS


def test_rejected_historical_photo_does_not_fall_through_to_the_legacy_ai_card(monkeypatch):
    app = _mk_app(monkeypatch, "reject")
    asyncio.run(_run(app, _update(app, photo=True)))
    assert CALLS == ["direct_historical"], CALLS


def test_link_state_does_not_leak_to_the_next_forward(monkeypatch):
    app = _mk_app(monkeypatch)
    asyncio.run(_run(app, _update(app, "/link_channel", forwarded=False, update_id=1),
                     _update(app, "channel post number one long enough", update_id=2),
                     _update(app, "second forward after link ended ok", update_id=3)))
    assert CALLS == ["link_entry", "link_forward", "direct_historical"], CALLS
