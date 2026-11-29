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


def _mk_app(monkeypatch, direct_behavior="reject", errors=None):
    CALLS.clear()

    async def link_entry(update, context):
        CALLS.append("link_entry")
        return link.AWAITING_CHANNEL_FORWARD

    async def link_forward(update, context, **k):
        CALLS.append("link_forward")
        if direct_behavior == "link_raise" and not CALLS.count("link_forward") > 1:
            raise RuntimeError("boom in link handler")
        return ConversationHandler.END

    async def direct(update, context, **k):
        CALLS.append("direct_historical")
        if direct_behavior == "raise":
            raise RuntimeError("boom in direct handler")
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
    if errors is not None:
        async def on_error(update, context):
            errors.append(type(context.error).__name__)
        app.add_error_handler(on_error)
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


def test_error_in_the_consumer_reaches_the_error_handler_exactly_once_and_never_the_legacy_card(monkeypatch):
    errors = []
    app = _mk_app(monkeypatch, "raise", errors)
    asyncio.run(_run(app, _update(app, "TEST ONLY: verification message. Not a signal.")))
    assert CALLS == ["direct_historical"], CALLS
    assert errors == ["RuntimeError"], errors


def test_error_in_the_link_handler_keeps_the_linking_state_and_blocks_the_legacy_card(monkeypatch):
    errors = []
    app = _mk_app(monkeypatch, "link_raise", errors)
    asyncio.run(_run(app, _update(app, "/link_channel", forwarded=False, update_id=1),
                     _update(app, "first channel post long enough text", update_id=2),
                     _update(app, "retry channel post long enough text", update_id=3)))
    # the failed attempt does not end the conversation: the retry reaches the link handler again, never legacy/historical
    assert CALLS == ["link_entry", "link_forward", "link_forward"], CALLS
    assert errors == ["RuntimeError"], errors


def test_cancellation_is_not_swallowed(monkeypatch):
    CALLS.clear()

    async def cancelled(update, context, **k):
        CALLS.append("direct_historical")
        raise asyncio.CancelledError()

    monkeypatch.setattr(hist, "direct_historical_forward_handler", cancelled)
    app2 = Application.builder().token("123456:TEST-TOKEN-NOT-REAL").build()
    app2.bot._bot_user = User(id=1, first_name="bot", is_bot=True, username="cg_test_bot")
    app2._initialized = True
    hist.register_historical_forwarding_handlers(app2)
    fwd.register_forward_parsing_handlers(app2)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_run(app2, _update(app2, "TEST ONLY: verification message. Not a signal.")))
    assert CALLS == ["direct_historical"], CALLS


def test_inactive_user_return_is_consumed_and_gets_the_access_denied_reply_once(monkeypatch):
    """The real @require_active_user returns None for an inactive user; that must still consume the forward."""
    from types import SimpleNamespace
    from telegram import Message
    from capitalguard.interfaces.telegram import auth

    CALLS.clear()
    replies = []

    async def reply_html(self, text, **k):
        replies.append(text)

    monkeypatch.setattr(Message, "reply_html", reply_html)
    monkeypatch.setattr(auth, "get_db_user", lambda update, context, session: SimpleNamespace(is_active=False))

    @auth.require_active_user
    async def inner(update, context, db_session, db_user, **k):
        CALLS.append("direct_historical")

    async def with_session(update, context):  # stands in for @uow_transaction's session injection only
        return await inner(update, context, db_session=object())

    async def legacy(update, context, **k):
        CALLS.append("LEGACY_TEXT_AI_CARD")
        return ConversationHandler.END

    monkeypatch.setattr(fwd, "forwarded_message_handler", legacy)
    monkeypatch.setattr(hist, "direct_historical_forward_handler", with_session)
    app = Application.builder().token("123456:TEST-TOKEN-NOT-REAL").build()
    app.bot._bot_user = User(id=1, first_name="bot", is_bot=True, username="cg_test_bot")
    app._initialized = True
    hist.register_historical_forwarding_handlers(app)
    fwd.register_forward_parsing_handlers(app)
    asyncio.run(_run(app, _update(app, "TEST ONLY: verification message. Not a signal.")))
    assert CALLS == [], CALLS
    assert len(replies) == 1 and "Access Denied" in replies[0], replies
