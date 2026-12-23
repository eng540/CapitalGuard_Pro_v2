"""A private forward must have exactly ONE outcome through the real Application (group 0 and group 1).

PTB runs one handler per group; group 1 still runs after a group-0 handler unless ApplicationHandlerStop is raised.
These tests drive Application.process_update with real Update objects and the real registration order.
"""
import asyncio
from types import SimpleNamespace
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



def test_legacy_forward_registration_keeps_saved_template_and_explains_expired_buttons():
    from telegram.ext import CallbackQueryHandler
    from unittest.mock import AsyncMock
    app = Application.builder().token("123456:TEST-TOKEN-NOT-REAL").build()
    fwd.register_forward_parsing_handlers(app)
    expired, saved = app.handlers[1]
    assert all(isinstance(h, CallbackQueryHandler) for h in (expired, saved))
    assert expired.pattern.match('fwd_parse:1') and not expired.pattern.match('save_template:1')
    assert saved.callback is fwd.save_template_confirm_handler and saved.pattern.match('save_template:1')
    query = SimpleNamespace(answer=AsyncMock())
    asyncio.run(expired.callback(SimpleNamespace(callback_query=query), None))
    query.answer.assert_awaited_once()
    assert query.answer.await_args.kwargs == {'show_alert': True}


@pytest.mark.parametrize('raises', [False, True])
def test_active_staging_retains_state_and_consumes_forward_even_on_error(monkeypatch, raises):
    from telegram.ext import MessageHandler, filters
    errors = []

    async def start(update, context):
        # Stage 3 one-entry contract: only an explicitly declared staging
        # session captures forwards; the real start command declares it via
        # _declare_staging_session, so the fixture must do the same.
        hist._declare_staging_session(context, 4242)
        return hist.STAGING

    async def staged(update, context):
        CALLS.append('batch_stage')
        if raises:
            raise RuntimeError('fixture')
        return hist.STAGING

    async def downstream(update, context):
        CALLS.append('unexpected_downstream')

    monkeypatch.setattr(hist, 'historical_forward_start_cmd', start)
    monkeypatch.setattr(hist, 'historical_forward_message_handler', staged)
    app = _mk_app(monkeypatch, errors=errors)
    app.add_handler(MessageHandler(filters.FORWARDED, downstream), group=2)
    asyncio.run(_run(app, _update(app, '/historical_forward_start', forwarded=False, update_id=1),
                     _update(app, 'private test forward', update_id=2),
                     _update(app, photo=True, update_id=3)))
    assert CALLS == ['batch_stage', 'batch_stage']
    assert errors == (['RuntimeError', 'RuntimeError'] if raises else [])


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


# ---- real application error handler (interfaces/api/main.py) -------------------------------------------------

import logging

SECRET = "123456:SECRET-TOKEN-SHOULD-NEVER-APPEAR"
DBURL = "postgresql://user:SECRETPASS@db.internal/prod"


class _Boom(Exception):
    pass


def _real_error_handler():
    from capitalguard.interfaces.api import main as api_main
    return api_main.error_handler


def _ctx(error):
    return SimpleNamespace(error=error, application=None)


def _upd(replies, fail=False):
    async def reply_text(text, **k):
        if fail:
            raise ConnectionError(f"send failed {SECRET}")
        replies.append(text)
    return SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text))



def _chained():
    try:
        try:
            raise ConnectionError(f"https://api.telegram.org/bot{SECRET}/getFile {DBURL}")
        except ConnectionError as inner:
            raise _Boom(f"wrapped {SECRET}") from inner
    except _Boom as e:
        return e


def test_real_error_handler_logs_type_only_and_replies_once_with_the_safe_text(caplog):
    replies = []
    with caplog.at_level(logging.DEBUG):
        asyncio.run(_real_error_handler()(_upd(replies), _ctx(_chained())))
    text = caplog.text
    assert SECRET not in text and "SECRETPASS" not in text and "api.telegram.org" not in text
    assert all(r.exc_info is None for r in caplog.records)
    assert "error_type=_Boom" in text
    from capitalguard.interfaces.telegram.handler_flow import SAFE_FAILURE_TEXT
    assert replies == [SAFE_FAILURE_TEXT]
    assert SECRET not in replies[0]


def test_real_error_handler_does_not_raise_or_recurse_when_the_notice_fails(caplog):
    with caplog.at_level(logging.DEBUG):
        asyncio.run(_real_error_handler()(_upd([], fail=True), _ctx(_chained())))
    assert SECRET not in caplog.text and all(r.exc_info is None for r in caplog.records)
    assert "Failure notice not sent: error_type=ConnectionError" in caplog.text


def test_real_error_handler_without_a_reply_target_only_logs(caplog):
    with caplog.at_level(logging.DEBUG):
        asyncio.run(_real_error_handler()(SimpleNamespace(effective_message=None), _ctx(_chained())))
    assert "error_type=_Boom" in caplog.text


def test_real_error_handler_skips_the_reply_when_the_uow_already_notified():
    from capitalguard.interfaces.telegram.handler_flow import mark_user_notified
    replies, e = [], _chained()
    mark_user_notified(e)
    asyncio.run(_real_error_handler()(_upd(replies), _ctx(e)))
    assert replies == []


def test_uow_rollback_log_is_type_only_and_marks_the_exception_notified(monkeypatch, caplog):
    from capitalguard.infrastructure.db import uow

    class Sess:
        def commit(self): pass
        def rollback(self): pass
    monkeypatch.setattr(uow, "SessionScoped", type("S", (), {"__new__": lambda cls: Sess(), "remove": staticmethod(lambda: None)}))
    monkeypatch.setattr(uow, "UserRepository", lambda s: SimpleNamespace(find_by_telegram_id=lambda i: None))
    replies = []

    async def reply_text(text, **k):
        replies.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=SimpleNamespace(reply_text=reply_text))

    @uow.uow_transaction
    async def failing(update, context, db_session, db_user):
        raise _Boom(f"x {SECRET} {DBURL}")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(_Boom) as ei:
            asyncio.run(failing(update, SimpleNamespace()))
    assert SECRET not in caplog.text and "SECRETPASS" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert getattr(ei.value, "cg_user_notified", False) is True
    assert len(replies) == 1


def test_uow_notify_failure_is_logged_type_only(monkeypatch, caplog):
    from capitalguard.infrastructure.db import uow

    class Sess:
        def commit(self): pass
        def rollback(self): pass
    monkeypatch.setattr(uow, "SessionScoped", type("S", (), {"__new__": lambda cls: Sess(), "remove": staticmethod(lambda: None)}))
    monkeypatch.setattr(uow, "UserRepository", lambda s: SimpleNamespace(find_by_telegram_id=lambda i: None))

    async def reply_text(text, **k):
        raise ConnectionError(f"send failed {SECRET}")

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=SimpleNamespace(reply_text=reply_text))

    @uow.uow_transaction
    async def failing(update, context, db_session, db_user):
        raise _Boom("x")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(_Boom) as ei:
            asyncio.run(failing(update, SimpleNamespace()))
    assert SECRET not in caplog.text
    assert "Failed to notify user of handler error: error_type=ConnectionError" in caplog.text
    assert not getattr(ei.value, "cg_user_notified", False)


def test_consumer_failure_through_the_real_error_handler_gives_one_reply_and_never_the_legacy_card(monkeypatch, caplog):
    replies = []
    app = _mk_app(monkeypatch, "raise")
    app.add_error_handler(_real_error_handler())
    upd = _update(app, "TEST ONLY: verification message. Not a signal.")
    from telegram import Message

    async def reply_text(self, text, **k):
        replies.append(text)

    monkeypatch.setattr(Message, "reply_text", reply_text)
    with caplog.at_level(logging.DEBUG):
        asyncio.run(_run(app, upd))
    from capitalguard.interfaces.telegram.handler_flow import SAFE_FAILURE_TEXT
    assert CALLS == ["direct_historical"], CALLS
    assert replies == [SAFE_FAILURE_TEXT], replies
    assert all(r.exc_info is None for r in caplog.records)


# ---- UoW: session_scope, user fetch, notice text, cancellation ------------------------------------------------

def _fake_uow(monkeypatch, uow, repo=None, events=None):
    events = events if events is not None else []

    class Sess:
        def commit(self): events.append("commit")
        def rollback(self): events.append("rollback")

    monkeypatch.setattr(uow, "SessionScoped", type("S", (), {"__new__": lambda cls: Sess(), "remove": staticmethod(lambda: events.append("remove"))}))
    monkeypatch.setattr(uow, "UserRepository", repo or (lambda s: SimpleNamespace(find_by_telegram_id=lambda i: None)))
    return events


def test_session_scope_failure_logs_type_only_rolls_back_and_closes(monkeypatch, caplog):
    from capitalguard.infrastructure.db import uow
    events = _fake_uow(monkeypatch, uow)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(_Boom):
            with uow.session_scope():
                raise _Boom(f"{DBURL} {SECRET}")
    assert events == ["rollback", "remove"], events
    assert SECRET not in caplog.text and "SECRETPASS" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert "error_type=_Boom" in caplog.text


def test_session_scope_cancellation_is_not_swallowed_and_never_commits(monkeypatch):
    from capitalguard.infrastructure.db import uow
    events = _fake_uow(monkeypatch, uow)
    with pytest.raises(asyncio.CancelledError):
        with uow.session_scope():
            raise asyncio.CancelledError()
    assert "commit" not in events and events[-1] == "remove", events


def test_uow_user_fetch_failure_logs_type_only_and_the_handler_still_runs(monkeypatch, caplog):
    from capitalguard.infrastructure.db import uow

    def broken_repo(session):
        def find(i):
            raise _Boom(f"{DBURL} {SECRET}")
        return SimpleNamespace(find_by_telegram_id=find)

    events = _fake_uow(monkeypatch, uow, repo=broken_repo)
    seen = {}

    @uow.uow_transaction
    async def ok(update, context, db_session, db_user):
        seen["db_user"] = db_user
        return "done"

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=None)
    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(ok(update, SimpleNamespace())) == "done"
    assert seen == {"db_user": None} and events == ["commit", "remove"], (seen, events)
    assert SECRET not in caplog.text and "SECRETPASS" not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)
    assert "error_type=_Boom" in caplog.text and "user_id=9" in caplog.text


def test_uow_notice_is_the_fixed_arabic_text_with_no_admin_claim_exactly_once(monkeypatch):
    from capitalguard.infrastructure.db import uow
    from capitalguard.interfaces.telegram.handler_flow import SAFE_FAILURE_TEXT
    assert uow.SAFE_FAILURE_TEXT == SAFE_FAILURE_TEXT
    _fake_uow(monkeypatch, uow)
    replies = []

    async def reply_text(text, **k):
        replies.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=SimpleNamespace(reply_text=reply_text))

    @uow.uow_transaction
    async def failing(update, context, db_session, db_user):
        raise _Boom(SECRET)

    with pytest.raises(_Boom):
        asyncio.run(failing(update, SimpleNamespace()))
    assert replies == [SAFE_FAILURE_TEXT] and "admin" not in replies[0].lower() and SECRET not in replies[0]


def test_uow_handler_cancellation_no_reply_no_commit_session_closed(monkeypatch):
    from capitalguard.infrastructure.db import uow
    events = _fake_uow(monkeypatch, uow)
    replies = []

    async def reply_text(text, **k):
        replies.append(text)

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=SimpleNamespace(reply_text=reply_text))

    @uow.uow_transaction
    async def cancelled(update, context, db_session, db_user):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled(update, SimpleNamespace()))
    assert replies == [] and "commit" not in events and events[-1] == "remove", (replies, events)


def test_uow_mark_only_after_a_successful_notice(monkeypatch):
    from capitalguard.infrastructure.db import uow
    _fake_uow(monkeypatch, uow)

    async def bad_reply(text, **k):
        raise ConnectionError("x")

    update = SimpleNamespace(effective_user=SimpleNamespace(id=9), effective_message=SimpleNamespace(reply_text=bad_reply))

    @uow.uow_transaction
    async def failing(update, context, db_session, db_user):
        raise _Boom("x")

    with pytest.raises(_Boom) as ei:
        asyncio.run(failing(update, SimpleNamespace()))
    assert not getattr(ei.value, "cg_user_notified", False)


# ---- channel linking and historical command replies carry no exception text ----------------------------------

def test_link_permission_check_unexpected_error_reply_has_no_exception_text():
    from capitalguard.interfaces.telegram import channel_linking_handler as link
    bot = SimpleNamespace()

    async def send_message(**k):
        raise _Boom(f"https://api.telegram.org/bot{SECRET}/sendMessage {DBURL}")
    bot.send_message = send_message
    ok, msg = asyncio.run(link._bot_has_required_rights(SimpleNamespace(bot=bot), -100123))
    assert ok is False and SECRET not in msg and "SECRETPASS" not in msg and "api.telegram.org" not in msg


def test_link_failure_reply_has_no_exception_text_and_the_log_is_type_only(monkeypatch, caplog):
    from capitalguard.interfaces.telegram import channel_linking_handler as link
    raw = link.received_channel_forward
    while hasattr(raw, "__wrapped__"):
        raw = raw.__wrapped__
    replies = []

    class Msg:
        forward_origin = SimpleNamespace(chat=SimpleNamespace(id=-100777, title="T", username=None))
        async def reply_html(s, text, **k):
            replies.append(text)

    class Repo:
        def __init__(s, session): pass
        def find_by_telegram_id_and_analyst(s, **k):
            return None
        def add(s, **k):
            raise _Boom(f"{DBURL} {SECRET}")

    async def no_timeout(update, context):
        return False

    monkeypatch.setattr(link, "ChannelRepository", Repo)
    monkeypatch.setattr(link, "handle_linking_timeout", no_timeout)
    monkeypatch.setattr(link, "update_linking_activity", lambda c: None)

    async def rights_ok(context, channel_id):
        return True, "ok"

    monkeypatch.setattr(link, "_bot_has_required_rights", rights_ok)
    with caplog.at_level(logging.DEBUG):
        state = asyncio.run(raw(SimpleNamespace(message=Msg()), SimpleNamespace(user_data={}), db_session=object(), db_user=SimpleNamespace(id=1)))
    joined = " ".join(replies)
    assert state == link.AWAITING_CHANNEL_FORWARD and any("فشل ربط القناة" in r for r in replies)
    assert SECRET not in joined and "SECRETPASS" not in joined and "SECRETPASS" not in caplog.text and SECRET not in caplog.text
    assert all(r.exc_info is None for r in caplog.records)


def test_historical_rejection_text_allows_only_controlled_short_messages():
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
    from capitalguard.application.services.historical_owner_review_service import HistoricalOwnerReviewError
    from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionError
    f = hist._safe_rejection_text
    assert f(HistoricalSignalValidationError("Forwarding batch does not exist")) == "Forwarding batch does not exist"
    assert f(HistoricalOwnerReviewError("Owner approval note is required")) == "Owner approval note is required"
    assert f(HistoricalEvidenceIngestionError("Only VALIDATED forwarding batches can ingest evidence")).startswith("Only VALIDATED")
    # a bare ValueError (parse/driver text) and any message with URL/DSN/colon/newline get the fixed fallback
    for bad in (ValueError("invalid literal for int(): 'x'"),
                ValueError(f"{DBURL}"),
                HistoricalSignalValidationError(f"driver said {DBURL}"),
                HistoricalSignalValidationError(f"https://api.telegram.org/bot{SECRET}/x"),
                HistoricalSignalValidationError("line1\nline2"),
                HistoricalSignalValidationError("x" * 101),
                _Boom("Forwarding batch does not exist")):
        out = f(bad)
        assert out == hist._REJECTED_FALLBACK and SECRET not in out and "SECRETPASS" not in out, out
    class Sub(HistoricalSignalValidationError):
        pass
    assert f(Sub("Forwarding batch does not exist")) == hist._REJECTED_FALLBACK  # exact types only


def _ingest_cmd_reply(monkeypatch, error):
    raw = hist.historical_forward_ingest_cmd
    while hasattr(raw, "__wrapped__"):
        raw = raw.__wrapped__
    replies = []

    class Msg:
        async def reply_text(s, t, **k):
            replies.append(t)

    class Svc:
        def ingest_reviewed_batch(s, *a, **k):
            raise error

    monkeypatch.setattr(hist, "_is_admin_private_user", lambda update: True)
    monkeypatch.setattr(hist, "HistoricalEvidenceIngestionService", Svc)
    update = SimpleNamespace(message=Msg(), effective_chat=SimpleNamespace(id=1))
    asyncio.run(raw(update, SimpleNamespace(args=["5"]), db_session=object(), db_user=SimpleNamespace(id=1)))
    return replies


def test_ingest_command_rejection_reply_has_no_driver_text(monkeypatch):
    replies = _ingest_cmd_reply(monkeypatch, ValueError(f"{DBURL} {SECRET}"))
    assert replies == [f"⚠️ رُفض الطلب: {hist._REJECTED_FALLBACK}"], replies
    joined = "\n".join(replies)
    assert SECRET not in joined and "SECRETPASS" not in joined and DBURL not in joined
    assert "Evidence ingestion rejected" not in joined


def test_ingest_command_rejection_keeps_a_controlled_message(monkeypatch):
    # A controlled but non-Arabic domain message is never shown to the user as
    # English: the handler substitutes the fixed Arabic fallback instead.
    from capitalguard.application.services.historical_evidence_ingestion_service import HistoricalEvidenceIngestionError
    replies = _ingest_cmd_reply(monkeypatch, HistoricalEvidenceIngestionError("Only VALIDATED forwarding batches can ingest evidence"))
    assert replies == [f"⚠️ رُفض الطلب: {hist._REJECTED_FALLBACK}"], replies
    joined = "\n".join(replies)
    assert "Only VALIDATED" not in joined and "Evidence ingestion rejected" not in joined
    assert SECRET not in joined and "SECRETPASS" not in joined and DBURL not in joined


def test_database_engine_init_log_has_no_database_url_fragment():
    import ast, pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "src/capitalguard/infrastructure/db/uow.py").read_text(encoding="utf-8")
    assert "DATABASE_URL[-" not in src
