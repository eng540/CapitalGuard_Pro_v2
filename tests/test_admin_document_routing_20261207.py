"""An admin's non-.sql document must reach the historical forward handler; the .sql restore path is unchanged.

PTB runs only the first matching handler per group. admin_commands registers before the historical forward handler
in group 0, so a broad Document filter used to swallow every admin document (forwarded ones too) in silence.
"""
import pytest
from telegram import Update
from telegram.ext import ApplicationBuilder

import capitalguard.interfaces.telegram.admin_commands as ac
import capitalguard.interfaces.telegram.historical_forwarding_handler as hfh
from capitalguard.config import settings

ADMIN_ID = 555000


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(ADMIN_ID), raising=False)
    application = ApplicationBuilder().token("1:test").build()
    ac.register_admin_commands(application)
    hfh.register_historical_forwarding_handlers(application)
    return application


def _update(app, *, file_name, user_id=ADMIN_ID, forwarded=True):
    message = {
        "message_id": 10,
        "date": 1780000000,
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": user_id, "is_bot": False, "first_name": "t"},
        "document": {"file_id": "f", "file_unique_id": "u"},
    }
    if file_name is not None:
        message["document"]["file_name"] = file_name
    if forwarded:
        message["forward_origin"] = {
            "type": "channel",
            "date": 1780000000,
            "chat": {"id": -100123, "type": "channel", "title": "c"},
            "message_id": 7,
        }
    return Update.de_json({"update_id": 1, "message": message}, app.bot)


def _first_group0_match(app, update):
    for handler in app.handlers[0]:
        if handler.check_update(update):
            return handler
    return None


def _is_restore(handler):
    return getattr(handler, "callback", None) is ac.handle_restore_document


def test_admin_forwarded_txt_document_reaches_the_historical_forward_handler(app):
    handler = _first_group0_match(app, _update(app, file_name="probe.txt"))
    assert handler is not None
    assert not _is_restore(handler)
    # One historical entry handler routes by declared-session state
    # (staging vs Direct); no second handler competes for the update.
    assert getattr(handler.callback, "__wrapped__", None) is hfh.historical_forward_entry_handler


def test_admin_document_without_a_name_does_not_go_to_restore(app):
    handler = _first_group0_match(app, _update(app, file_name=None))
    assert handler is None or not _is_restore(handler)


def test_admin_sql_document_still_goes_to_restore(app):
    handler = _first_group0_match(app, _update(app, file_name="backup.sql", forwarded=False))
    assert handler is not None and _is_restore(handler)


def test_admin_forwarded_sql_document_still_goes_to_restore(app):
    handler = _first_group0_match(app, _update(app, file_name="backup.sql"))
    assert handler is not None and _is_restore(handler)


def test_uppercase_sql_is_not_a_restore_file_exactly_as_the_handler_decides(app):
    handler = _first_group0_match(app, _update(app, file_name="BACKUP.SQL", forwarded=False))
    assert handler is None or not _is_restore(handler)


def test_non_admin_sql_document_never_goes_to_restore(app):
    handler = _first_group0_match(app, _update(app, file_name="backup.sql", user_id=999, forwarded=False))
    assert handler is None or not _is_restore(handler)
