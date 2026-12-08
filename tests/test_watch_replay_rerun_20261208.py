"""Item 2 (owed): a WATCH row whose replay stopped PARTIAL could not be re-run. /watch_replay <id> (admin only) re-runs ONE item through
the existing replay path, behind the same flag. Nothing new is written by the command itself."""
import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.trade_service import TradeService


def _svc(result=None):
    svc = TradeService.__new__(TradeService)
    svc.lifecycle_service = MagicMock()
    svc.lifecycle_service.replay_watch_item_async = AsyncMock(return_value=result or {"status": "MARKED"})
    return svc


def test_refuses_while_the_replay_flag_is_off(monkeypatch):
    monkeypatch.delenv("WATCH_REPLAY_ENABLED", raising=False)
    svc = _svc()
    r = asyncio.run(svc.rerun_watch_replay_async(7))
    assert r == {"status": "SKIPPED", "code": "REPLAY_DISABLED"}
    svc.lifecycle_service.replay_watch_item_async.assert_not_called()


def test_runs_the_existing_replay_for_exactly_that_item_when_enabled(monkeypatch):
    monkeypatch.setenv("WATCH_REPLAY_ENABLED", "1")
    svc = _svc({"status": "ENDED", "reason": "STOP_TOUCHED"})
    r = asyncio.run(svc.rerun_watch_replay_async("7"))
    assert r["status"] == "ENDED"
    svc.lifecycle_service.replay_watch_item_async.assert_called_once_with(7)


def test_command_is_registered_admin_only_validates_the_id_and_writes_nothing_itself():
    from capitalguard.interfaces.telegram import admin_commands as a
    assert 'CommandHandler("watch_replay", watch_replay_cmd, filters=admin_filter)' in inspect.getsource(a)
    body = inspect.getsource(a.watch_replay_cmd)
    assert "_is_admin(update.effective_chat.id)" in body and "isdigit()" in body and "len(args) != 1" in body
    assert ".add(" not in body and ".commit(" not in body and "session_scope" not in body
    assert "rerun_watch_replay_async" in body


def test_command_answers_usage_for_a_missing_or_non_numeric_id(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands as a
    monkeypatch.setattr(a, "_is_admin", lambda _c: True)
    for args in ([], ["x"], ["1", "2"]):
        upd = MagicMock(); upd.message.reply_text = AsyncMock()
        ctx = MagicMock(); ctx.args = args
        asyncio.run(a.watch_replay_cmd(upd, ctx))
        assert "الاستخدام" in upd.message.reply_text.await_args.args[0]


def test_non_admin_gets_no_answer_and_no_replay(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands as a
    monkeypatch.setattr(a, "_is_admin", lambda _c: False)
    upd = MagicMock(); upd.message.reply_text = AsyncMock()
    ctx = MagicMock(); ctx.args = ["5"]
    asyncio.run(a.watch_replay_cmd(upd, ctx))
    upd.message.reply_text.assert_not_called()


# DB-level: a PARTIAL row re-run with complete data finishes through the same path (no new fixtures, reuses the executor ones).
from tests.test_watch_replay_executor_20261208 import Prov, _full, _run, _state, _watch, life  # noqa: E402,F401
from capitalguard.infrastructure.db.models import UserTradeStatus  # noqa: E402


def test_a_partial_row_rerun_with_complete_data_gets_its_marker_and_keeps_one_partial_event(db_session, life):
    t = _watch(db_session, 94101)
    assert _run(life, t, Prov(boom=True))["status"] == "PARTIAL"
    row, evs = _state(db_session, t)
    assert row.replay_marker_at is None and evs == ["WATCH_REPLAY_PARTIAL"]
    assert _run(life, t, Prov(_full()))["status"] == "MARKED"
    row, evs = _state(db_session, t)
    assert row.replay_marker_at is not None and row.status == UserTradeStatus.WATCHLIST and evs == ["WATCH_REPLAY_PARTIAL"]


def test_a_partial_row_rerun_that_finds_the_stop_ends_it_by_replay(db_session, life):
    t = _watch(db_session, 94102)
    assert _run(life, t, Prov(boom=True))["status"] == "PARTIAL"
    assert _run(life, t, Prov(_full(3)))["reason"] == "STOP_TOUCHED"
    row, evs = _state(db_session, t)
    assert row.status == UserTradeStatus.CANCELLED and sorted(evs) == ["WATCH_REPLAY_PARTIAL", "WATCH_STOP_TOUCHED"]


def test_a_partial_row_rerun_with_data_still_incomplete_adds_no_second_event(db_session, life):
    t = _watch(db_session, 94103)
    for _ in range(3):
        assert _run(life, t, Prov(boom=True))["status"] == "PARTIAL"
    _row, evs = _state(db_session, t)
    assert evs == ["WATCH_REPLAY_PARTIAL"]
