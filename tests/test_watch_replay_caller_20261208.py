"""M4.3c: the single, flag-gated caller of the WATCH replay (WATCH_REPLAY_ENABLED, absent = off)."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.trade_service import TradeService


def _svc(result):
    svc = TradeService.__new__(TradeService)
    svc.creation_service = MagicMock()
    svc.creation_service.create_watch_from_review_async = AsyncMock(return_value=result)
    svc.lifecycle_service = MagicMock()
    svc.lifecycle_service.replay_watch_item_async = AsyncMock(return_value={"status": "MARKED"})
    return svc


def _go(svc, commit=True):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    sess = Session(bind=create_engine("sqlite://"))

    async def run():
        r = await svc.create_watch_from_review_async(user_id="1", db_session=sess)
        await asyncio.sleep(0)
        called_before_commit = svc.lifecycle_service.replay_watch_item_async.called
        if commit:
            sess.commit()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        return r, called_before_commit
    r, early = asyncio.run(run())
    assert early is False                                                            # never inside the creating transaction
    return r


def test_flag_absent_or_off_never_replays(monkeypatch):
    for val in (None, "0", "false", ""):
        monkeypatch.delenv("WATCH_REPLAY_ENABLED", raising=False)
        if val is not None:
            monkeypatch.setenv("WATCH_REPLAY_ENABLED", val)
        svc = _svc({"success": True, "trade_id": 7})
        assert _go(svc)["trade_id"] == 7
        svc.lifecycle_service.replay_watch_item_async.assert_not_called()


def test_flag_on_schedules_one_replay_for_the_new_item(monkeypatch):
    monkeypatch.setenv("WATCH_REPLAY_ENABLED", "1")
    svc = _svc({"success": True, "trade_id": 7})
    _go(svc)
    svc.lifecycle_service.replay_watch_item_async.assert_called_once_with(7)


@pytest.mark.parametrize("result", [{"success": False, "code": "WATCH_DISABLED"}, {"success": True}, {"success": False, "trade_id": 7}])
def test_flag_on_but_nothing_created_never_replays(monkeypatch, result):
    monkeypatch.setenv("WATCH_REPLAY_ENABLED", "1")
    svc = _svc(result)
    _go(svc)
    svc.lifecycle_service.replay_watch_item_async.assert_not_called()


def test_a_failing_replay_never_breaks_the_creation_result(monkeypatch):
    monkeypatch.setenv("WATCH_REPLAY_ENABLED", "1")
    svc = _svc({"success": True, "trade_id": 7})
    svc.lifecycle_service.replay_watch_item_async = AsyncMock(side_effect=RuntimeError("x"))
    assert _go(svc)["success"] is True


def test_only_one_caller_exists_in_the_source():
    import pathlib
    hits = [str(p) for p in pathlib.Path("src").rglob("*.py") if "replay_watch_item_async(" in p.read_text()
            and p.name not in ("lifecycle_service.py",)]
    assert [pathlib.Path(h).name for h in hits] == ["trade_service.py"]


def test_nothing_runs_until_the_creating_transaction_commits(monkeypatch):
    monkeypatch.setenv("WATCH_REPLAY_ENABLED", "1")
    svc = _svc({"success": True, "trade_id": 7})
    _go(svc, commit=False)
    svc.lifecycle_service.replay_watch_item_async.assert_not_called()
