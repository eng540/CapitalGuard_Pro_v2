"""creation_service.background_publish_and_index: a failing analyst notification (L467) is swallowed
with a type-only log; the shadow flag commit and the rest of the flow are unaffected.
Calls the real coroutine with fakes for the repo, session and notifier."""
import asyncio
import contextlib
import logging
from types import SimpleNamespace as NS

import pytest

from capitalguard.application.services import creation_service as cs

SECRET = "s3cr3t-notify-detail-DO-NOT-LEAK-77c1"


class _Session:
    def __init__(self):
        self.executed, self.commits = [], 0

    def execute(self, stmt, params=None):
        self.executed.append(params)

    def commit(self):
        self.commits += 1


def _service(notify):
    svc = object.__new__(cs.CreationService)
    rec = NS(status=NS(value="ACTIVE"), asset="BTCUSDT")
    svc.repo = NS(get=lambda s, i: rec, _to_entity=lambda o: NS())
    svc.alert_service = None
    svc._notify_user_trade_update = notify
    return svc


def _run(monkeypatch, notify):
    session = _Session()
    monkeypatch.setattr(cs, "session_scope", lambda: contextlib.nullcontext(session))
    calls = []
    monkeypatch.setattr(cs, "_log_swallowed", lambda lg, site, exc, **k: calls.append((site, type(exc).__name__, k.get("level"))))
    asyncio.run(_service(notify).background_publish_and_index(7, 3))
    return session, calls


def test_notify_failure_is_swallowed_type_only_and_commit_kept(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def boom(user_id, text):
        raise RuntimeError(SECRET)

    session, calls = _run(monkeypatch, boom)
    assert session.commits == 1 and session.executed == [{"val": False, "rid": 7}]
    assert calls == [("creation_service:467", "RuntimeError", logging.WARNING)]
    assert SECRET not in caplog.text


def test_notify_success_does_not_swallow(monkeypatch):
    sent = []

    async def ok(user_id, text):
        sent.append((user_id, "ACTIVE" in text))

    session, calls = _run(monkeypatch, ok)
    assert sent == [(3, True)] and calls == [] and session.commits == 1


def test_cancellation_during_notify_is_not_swallowed(monkeypatch):
    """The swallow is `except Exception`: a CancelledError (BaseException) must propagate."""
    async def cancelled(user_id, text):
        raise asyncio.CancelledError()

    session = _Session()
    monkeypatch.setattr(cs, "session_scope", lambda: contextlib.nullcontext(session))
    calls = []
    monkeypatch.setattr(cs, "_log_swallowed", lambda *a, **k: calls.append(1))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_service(cancelled).background_publish_and_index(7, 3))
    assert calls == [] and session.commits == 1
