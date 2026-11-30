"""A stop edit that COMMITTED but whose channel card update failed must say so, honestly, with fixed text only."""
import logging
import types
from decimal import Decimal

import pytest

from capitalguard.application.services.lifecycle_service import CARD_UPDATE_FAILED_KEY
from capitalguard.interfaces.telegram import management_handlers as mh
from capitalguard.interfaces.telegram.management_handlers import TypedCallback
from tests.test_management_error_surfaces import _ctx
from tests.test_stop_index_hardening import _setup, _stop, SECRET, caplog  # noqa: F401

D = Decimal


async def _bad(*a, **k):
    raise OSError("telegram down " + SECRET)


async def _text_edit(life, db_session, monkeypatch, rec_id, text="1667"):
    replies = []

    async def reply_text(t, **k):
        replies.append(t)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: life)
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text=text, reply_text=reply_text))
    ctx = _ctx({"action": mh.ManagementAction.EDIT_SL.value, "rec_id": rec_id, "chat_id": 1, "message_id": 1, "ts": __import__("time").time()})
    user = types.SimpleNamespace(id=1, telegram_user_id=7703)
    await mh.PortfolioController.handle_text_input(upd, ctx, db_session, user)
    return replies


@pytest.mark.asyncio
async def test_manual_sl_committed_card_failed_reply_is_saved_with_warning_and_no_secret(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    monkeypatch.setattr(life, "notify_card_update", _bad)
    replies = await _text_edit(life, db_session, monkeypatch, rec.id)
    assert replies == ["✅ Saved. ⚠️ The channel card could not be updated."]
    assert D(str(rec.stop_loss)) == D("1667") and _stop(svc) == D("1667")
    assert CARD_UPDATE_FAILED_KEY not in db_session.info  # consumed once
    assert all(SECRET not in r for r in replies) and SECRET not in caplog.text and "telegram down" not in caplog.text
    assert "Stop edit COMMITTED; channel card update failed (OSError)" in caplog.text


@pytest.mark.asyncio
async def test_manual_sl_committed_card_ok_reply_stays_plain_done(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    replies = await _text_edit(life, db_session, monkeypatch, rec.id)
    assert replies == ["✅ Done"]


@pytest.mark.asyncio
async def test_manual_sl_commit_failure_still_reports_an_error_not_saved(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    real_commit = db_session.commit
    monkeypatch.setattr(db_session, "commit", lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    replies = await _text_edit(life, db_session, monkeypatch, rec.id)
    monkeypatch.setattr(db_session, "commit", real_commit)
    assert replies == ["❌ Unexpected error. Please try again."]
    assert _stop(svc) == D("1650")  # nothing patched for an uncommitted edit


@pytest.mark.asyncio
async def test_stale_flag_from_an_earlier_call_does_not_mislead_a_successful_edit(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    db_session.info[CARD_UPDATE_FAILED_KEY] = True
    replies = await _text_edit(life, db_session, monkeypatch, rec.id)
    assert replies == ["✅ Done"]


@pytest.mark.asyncio
async def test_breakeven_committed_card_failed_alert_says_saved_with_warning(db_session, monkeypatch, caplog):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    monkeypatch.setattr(life, "notify_card_update", _bad)
    answers = []

    async def answer(text=None, **k):
        answers.append(text)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: life)

    async def _noshow(*a, **k):
        return None
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(_noshow))
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse(f"mgmt:{mh.ManagementAction.MOVE_TO_BE.value}:{rec.id}")
    user = types.SimpleNamespace(id=1, telegram_user_id=7703)
    await mh.PortfolioController.handle_immediate_action(upd, _ctx(sent=answers), db_session, user, cb)
    assert answers[-1] == "🛡️ SL at Breakeven (saved). ⚠️ The channel card could not be updated."
    assert D(str(rec.stop_loss)) == D("1668.834") and _stop(svc) == D("1668.834")
    assert all(SECRET not in str(a) for a in answers) and SECRET not in caplog.text


@pytest.mark.asyncio
async def test_breakeven_card_ok_alert_unchanged(db_session, monkeypatch):
    _, rec, svc, life, closer = await _setup(db_session, monkeypatch)
    answers = []

    async def answer(text=None, **k):
        answers.append(text)
    monkeypatch.setattr(mh, "get_service", lambda ctx, name, cls: life)

    async def _noshow(*a, **k):
        return None
    monkeypatch.setattr(mh.PortfolioController, "show_position", staticmethod(_noshow))
    upd = types.SimpleNamespace(callback_query=types.SimpleNamespace(answer=answer, message=types.SimpleNamespace(chat_id=1, message_id=1)))
    cb = TypedCallback.parse(f"mgmt:{mh.ManagementAction.MOVE_TO_BE.value}:{rec.id}")
    await mh.PortfolioController.handle_immediate_action(upd, _ctx(sent=answers), db_session, types.SimpleNamespace(id=1, telegram_user_id=7703), cb)
    assert answers[-1] == "🛡️ SL at Breakeven"
