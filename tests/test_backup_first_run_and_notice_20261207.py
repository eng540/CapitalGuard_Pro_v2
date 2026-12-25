"""F-73: the first scheduled backup is not 12 h after every restart, and an undelivered or failed backup tells the admin."""
import asyncio

import pytest

from capitalguard.infrastructure.db import backup_service as bs


@pytest.fixture
def rec(monkeypatch):
    calls = {"notice": [], "sleep": []}

    async def fake_notify(token, admin_id, text):
        calls["notice"].append(text)

    monkeypatch.setattr(bs, "_notify_admin", fake_notify)
    return calls


def _patch(monkeypatch, *, create=None, send="SENT"):
    async def fake_create():
        if create:
            raise create
        return "/tmp/x.sql"

    async def fake_send(**kw):
        return send

    monkeypatch.setattr(bs.BackupService, "create_backup", staticmethod(fake_create))
    monkeypatch.setattr(bs.BackupService, "send_backup_to_telegram", staticmethod(fake_send))


def test_delivered_backup_sends_no_notice(monkeypatch, rec):
    _patch(monkeypatch)
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert rec["notice"] == []


def test_created_but_not_sent_notifies_admin(monkeypatch, rec):
    _patch(monkeypatch, send="NOT_SENT")
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert len(rec["notice"]) == 1 and "لم تُرسل" in rec["notice"][0]


def test_failed_backup_notifies_admin_and_does_not_raise(monkeypatch, rec):
    _patch(monkeypatch, create=bs.BackupError("pg_dump failed", 1))
    asyncio.run(bs.run_backup_cycle("t", "1"))
    assert len(rec["notice"]) == 1 and "فشلت" in rec["notice"][0]


def test_restarts_do_not_rearm_the_first_delay(monkeypatch, tmp_path):
    from sqlalchemy import create_engine, insert
    from sqlalchemy.orm import sessionmaker
    from capitalguard.infrastructure.db.models import base
    from capitalguard.infrastructure.db.models.backup_schedule import BackupSchedule

    db = create_engine(f"sqlite:///{tmp_path / 'schedule.db'}")
    BackupSchedule.__table__.create(db)
    with db.begin() as conn:
        conn.execute(insert(BackupSchedule).values(id=1, due_epoch=0))
    monkeypatch.setattr(base, "SessionLocal", sessionmaker(db))
    start = 1700000000
    due = start + 30 * 60
    assert bs._next_backup(start) == (due, None, None)
    assert bs._next_backup(start + 123) == (due, None, None)
    lease_until, token, _ = bs._next_backup(due)
    assert token and lease_until == due + 30 * 60
    assert bs._next_backup(due) == (lease_until, None, None)
    assert bs._next_backup(due + 133) == (lease_until, None, None)
    delivered = due + 135
    assert bs._finish_backup(token, delivered, None) == delivered + 12 * 3600
    assert bs._next_backup(delivered + 1) == (delivered + 12 * 3600, None, None)


@pytest.mark.parametrize("fail_second", [False, True])
def test_multipart_backup_manifest_proves_exact_reassembly(tmp_path, monkeypatch, fail_second):
    import hashlib
    archive = tmp_path / "backup_pg_test.sql.gz"
    data = b"0123456789abcdefghijk"
    archive.write_bytes(data)
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    sent = []

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aclose(self): await self.__aexit__()
        async def post(self, url, *, data, files):
            from types import SimpleNamespace
            assert data["chat_id"] == "1"
            name, payload, _ = files["document"]
            sent.append((name, payload))
            return SimpleNamespace(status_code=503 if fail_second and len(sent) == 2 else 200,
                                   json=lambda: {"ok": True, "result": {"message_id": len(sent)}})

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    ok = asyncio.run(bs.BackupService.send_backup_to_telegram(str(archive), "test", "1"))
    assert ok == ("PARTIAL" if fail_second else "SENT")
    if fail_second:
        assert len(sent) == 2 and all(".complete" not in name for name, _ in sent)
    else:
        assert len(sent) == 4
        assert b"".join(blob for _, blob in sent[:3]) == data
        assert all(len(blob) <= 8 for _, blob in sent[:3])
        assert sent[-1][0].endswith(".complete.txt")
        # G: digest preserved inside the manifest attachment (owner-retrievable
        # verification evidence), not on the conversation caption face.
        assert hashlib.sha256(data).hexdigest().encode() in sent[-1][1]
        assert 'بيان اكتمال'.encode() in sent[-1][1]


def test_notice_failure_never_raises(monkeypatch):
    class Boom:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): raise bs.httpx.ConnectError("x")
        async def __aexit__(self, *a): return False

    monkeypatch.setattr(bs.httpx, "AsyncClient", Boom)
    asyncio.run(bs._notify_admin("t", "1", "x"))


def test_cycle_lines_use_the_railway_visible_logger(monkeypatch, caplog):
    """The delivery-observability fix: cycle lines must land on uvicorn.error.capitalguard.backup."""
    import logging

    async def fake_create():
        return "/tmp/x.sql"

    async def fake_send(**kw):
        return "SENT"

    monkeypatch.setattr(bs.BackupService, "create_backup", staticmethod(fake_create))
    monkeypatch.setattr(bs.BackupService, "send_backup_to_telegram", staticmethod(fake_send))
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.backup"):
        asyncio.run(bs.run_backup_cycle("t", "1"))
    assert any("Starting scheduled backup" in r.getMessage() for r in caplog.records)


def test_sent_line_uses_the_visible_logger(monkeypatch, caplog, tmp_path):
    import logging
    from types import SimpleNamespace

    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"\x1f\x8b" + b"0" * 100)

    class Resp:
        status_code = 200
        def json(self): return {"ok": True, "result": {"message_id": 902}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aclose(self):
            await self.__aexit__()

        async def post(self, url, data=None, files=None, content=None):
            return Resp()

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda timeout=0: Client())
    async def fake_read(path):
        return b"0" * 100

    monkeypatch.setattr(bs, "_read_file_bytes", fake_read)
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.backup"):
        sent = asyncio.run(bs.BackupService.send_backup_to_telegram(
            backup_path=str(f), token="t", admin_id="7788990011", caption="c"))
    assert sent == "SENT"
    sent_lines = [r.getMessage() for r in caplog.records if "Backup sent" in r.getMessage()]
    assert len(sent_lines) == 1
    # The visible line carries no admin-identifying field; the delivery destination is unchanged.
    assert "7788990011" not in sent_lines[0] and "chat_id" not in sent_lines[0]


# --- v6: delivery-state honesty (close error / ambiguous transport) ----

def _delivery_client(monkeypatch, *, fail_on=None, exc=None, close_exc=None):
    """Fake httpx client: post #fail_on raises exc; aclose raises close_exc."""
    from types import SimpleNamespace
    calls = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            if close_exc is not None:
                raise close_exc
            return False

        async def aclose(self):
            await self.__aexit__()

        async def post(self, url, *, data, files):
            calls.append(files["document"][0])
            if fail_on is not None and len(calls) == fail_on:
                raise exc
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"ok": True, "result": {"message_id": len(calls)}})

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    return calls


def test_client_close_error_after_single_file_success_stays_sent(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _delivery_client(monkeypatch, close_exc=OSError("close failed"))
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "SENT"


def test_client_close_error_after_parts_and_manifest_stays_sent(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"0123456789abcdefghijk")
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    calls = _delivery_client(monkeypatch, close_exc=OSError("close failed"))
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "SENT"
    assert calls[-1].endswith(".complete.txt") and len(calls) == 4


@pytest.mark.parametrize("exc", [
    bs.httpx.ReadTimeout("slow"), bs.httpx.WriteTimeout("slow"),
    bs.httpx.ReadError("dropped"), OSError("dropped"),
])
def test_ambiguous_transport_before_first_receipt_is_uncertain(tmp_path, monkeypatch, exc):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _delivery_client(monkeypatch, fail_on=1, exc=exc)
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "UNCERTAIN"


@pytest.mark.parametrize("exc", [
    bs.httpx.ConnectError("refused"), bs.httpx.ConnectTimeout("no route"),
    bs.httpx.PoolTimeout("no connection"),
])
def test_pre_send_transport_failure_stays_not_sent(tmp_path, monkeypatch, exc):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _delivery_client(monkeypatch, fail_on=1, exc=exc)
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "NOT_SENT"


def test_ambiguous_transport_after_confirmed_part_is_partial_uncertain(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"0123456789abcdefghijk")
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    _delivery_client(monkeypatch, fail_on=2, exc=bs.httpx.ReadTimeout("slow"))
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "PARTIAL_UNCERTAIN"


def test_uncertain_cycle_notice_never_denies_delivery(monkeypatch, rec):
    _patch(monkeypatch, send="UNCERTAIN")
    outcome = asyncio.run(bs.run_backup_cycle("t", "1"))
    assert outcome == "DELIVERY_UNCERTAIN"
    assert len(rec["notice"]) == 1
    assert "تعذّر تأكد وصولها" in rec["notice"][0]
    assert "تحقق مما وصلك قبل إعادة الإرسال" in rec["notice"][0]
    assert "لم تُرسل" not in rec["notice"][0]


# --- v7: HTTP 200 without a confirmable receipt is uncertain, not refused ----

def _receipt_client(monkeypatch, responses):
    """Fake httpx client answering post #n with responses[n-1].

    Each entry is (status_code, payload): payload is the parsed JSON, or an
    exception instance json() raises (unreadable body)."""
    from types import SimpleNamespace
    calls = []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aclose(self):
            await self.__aexit__()

        async def post(self, url, *, data, files):
            calls.append(files["document"][0])
            status, payload = responses[len(calls) - 1]

            def _json(payload=payload):
                if isinstance(payload, BaseException):
                    raise payload
                return payload

            return SimpleNamespace(status_code=status, json=_json)

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    return calls


def _ok(message_id=1):
    return (200, {"ok": True, "result": {"message_id": message_id}})


def test_200_unreadable_json_single_file_is_uncertain(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _receipt_client(monkeypatch, [(200, ValueError("not json"))])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "UNCERTAIN"


@pytest.mark.parametrize("payload", [
    {"ok": True, "result": {}},
    {"ok": True},
    {"ok": True, "result": {"message_id": 0}},
    {"result": {"message_id": 5}},
])
def test_200_without_confirmed_receipt_is_uncertain(tmp_path, monkeypatch, payload):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _receipt_client(monkeypatch, [(200, payload)])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "UNCERTAIN"


@pytest.mark.parametrize("response", [
    (403, {"ok": False, "description": "Forbidden"}),
    (200, {"ok": False, "description": "Bad Request"}),
])
def test_explicit_refusal_stays_not_sent(tmp_path, monkeypatch, response):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    _receipt_client(monkeypatch, [response])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "NOT_SENT"


def test_200_unreadable_manifest_after_confirmed_parts_is_partial_uncertain(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"0123456789abcdefghijk")
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    calls = _receipt_client(monkeypatch, [_ok(1), _ok(2), _ok(3), (200, ValueError("not json"))])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "PARTIAL_UNCERTAIN"
    assert calls[-1].endswith(".complete.txt") and len(calls) == 4


def test_200_unreadable_part_after_confirmed_part_is_partial_uncertain(tmp_path, monkeypatch):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"0123456789abcdefghijk")
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    calls = _receipt_client(monkeypatch, [_ok(1), (200, ValueError("not json"))])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "PARTIAL_UNCERTAIN"
    assert len(calls) == 2 and all(".complete" not in name for name in calls)


@pytest.mark.parametrize("response", [
    (403, {"ok": False, "description": "Forbidden"}),
    (200, {"ok": False, "description": "Bad Request"}),
])
def test_explicit_refusal_after_confirmed_parts_stays_partial(tmp_path, monkeypatch, response):
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"0123456789abcdefghijk")
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    _receipt_client(monkeypatch, [_ok(1), _ok(2), _ok(3), response])
    sent = asyncio.run(bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "PARTIAL"


def test_200_unreadable_json_cycle_notice_never_denies_delivery(tmp_path, monkeypatch, rec):
    # End to end: real send path, 200 with an unreadable receipt.
    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)

    async def fake_create():
        return str(f)

    monkeypatch.setattr(bs.BackupService, "create_backup", staticmethod(fake_create))
    _receipt_client(monkeypatch, [(200, ValueError("not json"))])
    outcome = asyncio.run(bs.run_backup_cycle("t", "1"))
    assert outcome == "DELIVERY_UNCERTAIN"
    assert len(rec["notice"]) == 1
    assert "تعذّر تأكد وصولها" in rec["notice"][0]
    assert "تحقق مما وصلك قبل إعادة الإرسال" in rec["notice"][0]
    assert "لم تُرسل" not in rec["notice"][0]


# --- v8: proven delivery survives a hanging client close -----------------
# The scheduled cycle deadline must not reclassify a confirmed delivery as
# CYCLE_TIMEOUT ("before a confirmed copy arrived; will retry") merely
# because HTTP client teardown hangs past the deadline. A hang before any
# receipt keeps the honest timeout classification.

def _patch_loop_once(monkeypatch, tmp_path, *, handler, client_cls=None,
                     cycle_timeout=0.5, artifact_bytes=b"x" * 100):
    """Stub only schedule/notice/create around the real auto_backup_loop
    + real sender over a local HTTP substitute (httpx MockTransport).
    Returns (finished, notices)."""
    artifact = tmp_path / "backup_pg_x.sql.gz"
    artifact.write_bytes(artifact_bytes)
    notices = []
    finished = {}

    async def fake_notify(token, admin_id, text):
        notices.append(text)

    async def fake_create():
        return str(artifact)

    def fake_next(now):
        if finished:
            return (now + 3600, None, None)
        return (now, "claim-token", None)

    def fake_finish(token, now, outcome):
        finished["outcome"] = outcome
        return now + (bs.BACKUP_INTERVAL_SECONDS if outcome is None
                      else bs.BACKUP_RETRY_SECONDS)

    monkeypatch.setattr(bs, "_notify_admin", fake_notify)
    monkeypatch.setattr(bs.BackupService, "create_backup",
                        staticmethod(fake_create))
    monkeypatch.setattr(bs, "_next_backup", fake_next)
    monkeypatch.setattr(bs, "_finish_backup", fake_finish)
    monkeypatch.setattr(bs, "BACKUP_ATTEMPT_TIMEOUT_SECONDS", cycle_timeout)
    monkeypatch.setattr(bs.settings, "TELEGRAM_BOT_TOKEN", "test-token",
                        raising=False)
    monkeypatch.setattr(bs.settings, "TELEGRAM_ADMIN_CHAT_ID", "1",
                        raising=False)
    cls = client_cls or bs.httpx.AsyncClient
    monkeypatch.setattr(
        bs.httpx, "AsyncClient",
        lambda **kw: cls(transport=bs.httpx.MockTransport(handler), **kw))
    return finished, notices


def _run_loop_once(monkeypatch, tmp_path, *, handler, client_cls=None,
                   cycle_timeout=0.5, artifact_bytes=b"x" * 100):
    """Run the loop until the cycle finishes. Returns
    (finished, notices, elapsed)."""
    import contextlib
    import time

    finished, notices = _patch_loop_once(
        monkeypatch, tmp_path, handler=handler, client_cls=client_cls,
        cycle_timeout=cycle_timeout, artifact_bytes=artifact_bytes)

    async def drive():
        task = asyncio.create_task(bs.auto_backup_loop())
        try:
            for _ in range(200):
                if finished:
                    break
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    start = time.monotonic()
    asyncio.run(drive())
    return finished, notices, time.monotonic() - start


def _run_loop_external_cancel_during_close(monkeypatch, tmp_path, *,
                                           handler,
                                           artifact_bytes=b"x" * 100):
    """Proven delivery, then a hanging client close, then ONE external
    cancel (as Core shutdown does) with the cycle deadline far away and
    the close bound at its 10 s default -- only the external cancel can
    end the worker. Asserts the single cancel really ends it.
    Returns (finished, notices)."""
    import contextlib

    close_entered = []

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            close_entered.append(True)
            await asyncio.sleep(30)

    finished, notices = _patch_loop_once(
        monkeypatch, tmp_path, handler=handler,
        client_cls=HangingCloseClient, cycle_timeout=60,
        artifact_bytes=artifact_bytes)

    async def drive():
        task = asyncio.create_task(bs.auto_backup_loop())
        for _ in range(200):
            if close_entered:
                break
            await asyncio.sleep(0.05)
        assert close_entered, "delivery never reached client close"
        task.cancel()  # the single external shutdown cancel
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert task.done() and task.cancelled()

    asyncio.run(drive())
    return finished, notices


def test_hanging_close_past_cycle_deadline_keeps_confirmed_delivery(
        tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return bs.httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}})

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            await asyncio.sleep(30)

    finished, notices, elapsed = _run_loop_once(
        monkeypatch, tmp_path, handler=handler,
        client_cls=HangingCloseClient, cycle_timeout=0.5)
    # Confirmed receipt + hanging close past the deadline: success stands,
    # no CYCLE_TIMEOUT, no "before a confirmed copy" notice, no resend.
    assert finished.get("outcome") is None and finished
    assert notices == []
    assert len(calls) == 1
    assert elapsed < 5


def test_hang_before_any_receipt_still_times_out_honestly(
        tmp_path, monkeypatch):
    async def handler(request):
        await asyncio.sleep(30)

    finished, notices, elapsed = _run_loop_once(
        monkeypatch, tmp_path, handler=handler, cycle_timeout=0.5)
    # Nothing was confirmed: the pre-receipt hang is not swallowed.
    assert finished.get("outcome") == "CYCLE_TIMEOUT"
    assert len(notices) == 1
    assert "قبل وصول نسخة مؤكدة" in notices[0]
    assert "ستُعاد المحاولة" in notices[0]
    assert elapsed < 5


def test_hanging_close_is_bounded_without_cycle_deadline(
        tmp_path, monkeypatch):
    # Even with no cycle deadline in play, teardown alone must not hold a
    # proven result hostage: the close bound abandons the hanging close.
    import time

    f = tmp_path / "backup_pg_x.sql.gz"
    f.write_bytes(b"x" * 100)
    monkeypatch.setattr(bs, "BACKUP_CLIENT_CLOSE_TIMEOUT_SECONDS", 0.2)

    def handler(request):
        return bs.httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}})

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            await asyncio.sleep(30)

    monkeypatch.setattr(
        bs.httpx, "AsyncClient",
        lambda **kw: HangingCloseClient(
            transport=bs.httpx.MockTransport(handler), **kw))
    start = time.monotonic()
    sent = asyncio.run(
        bs.BackupService.send_backup_to_telegram(str(f), "test", "1"))
    assert sent == "SENT"
    assert time.monotonic() - start < 5


# --- v9: external shutdown cancel during close is never swallowed -------
# v8's close swallowed ANY CancelledError once a result was proven,
# mistaking a Core shutdown cancel for the cycle deadline: the permanent
# worker stayed alive (cancelling=1) and shutdown's single cancel + gather
# hung. Now cancellation always propagates from teardown; only the
# deadline owner's TimeoutError handler recovers the proven result.

def test_external_cancel_during_close_after_single_receipt_ends_worker(
        tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return bs.httpx.Response(
            200, json={"ok": True, "result": {"message_id": 1}})

    finished, notices = _run_loop_external_cancel_during_close(
        monkeypatch, tmp_path, handler=handler)
    # One external cancel ended the worker (asserted in the helper): no
    # second cancel, no resend, no notice, and no outcome recorded for a
    # cycle shutdown interrupted (the lease simply expires).
    assert len(calls) == 1
    assert notices == []
    assert finished == {}


def test_external_cancel_during_close_after_parts_and_manifest_ends_worker(
        tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return bs.httpx.Response(
            200, json={"ok": True, "result": {"message_id": len(calls)}})

    finished, notices = _run_loop_external_cancel_during_close(
        monkeypatch, tmp_path, handler=handler,
        artifact_bytes=b"0123456789abcdefghijk")
    # 3 parts + completion manifest all confirmed, then hanging close:
    # the single external cancel still ends the worker, nothing resent.
    assert len(calls) == 4
    assert notices == []
    assert finished == {}


def test_cycle_deadline_during_close_after_uncertain_keeps_uncertain(
        tmp_path, monkeypatch):
    # A proven non-SENT result is recovered by the deadline handler with
    # its own classification too: 200 with an unreadable receipt stays
    # DELIVERY_UNCERTAIN, never CYCLE_TIMEOUT denying possible delivery.
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return bs.httpx.Response(200, content=b"not json")

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            await asyncio.sleep(30)

    finished, notices, elapsed = _run_loop_once(
        monkeypatch, tmp_path, handler=handler,
        client_cls=HangingCloseClient, cycle_timeout=0.5)
    assert finished.get("outcome") == "DELIVERY_UNCERTAIN"
    assert len(notices) == 1
    assert "تعذّر تأكد وصولها" in notices[0]
    assert "قبل وصول نسخة مؤكدة" not in notices[0]
    assert len(calls) == 1
    assert elapsed < 5


# --- v10: transport classification is published before client close -----
# v9 published a result fixed inside the client context before teardown,
# but a transport error (e.g. ReadTimeout: the response was lost, the
# backup may have arrived) was only classified in the handler OUTSIDE the
# context -- after the close wait. A hanging close past the cycle deadline
# therefore reclassified a possibly-delivered backup as CYCLE_TIMEOUT
# ("will retry") with no "check what reached you" warning, unlike the
# corrupt-JSON path, which fixed UNCERTAIN inside the context. The
# classification itself must happen before any close wait, without
# exception.

def test_cycle_deadline_during_close_after_read_timeout_keeps_uncertain(
        tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise bs.httpx.ReadTimeout("response lost", request=request)

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            await asyncio.sleep(30)

    finished, notices, elapsed = _run_loop_once(
        monkeypatch, tmp_path, handler=handler,
        client_cls=HangingCloseClient, cycle_timeout=0.5)
    # Nothing confirmed, response lost, close hung past the deadline:
    # DELIVERY_UNCERTAIN with the check-what-reached-you notice, never
    # CYCLE_TIMEOUT / "will retry" denying possible delivery.
    assert finished.get("outcome") == "DELIVERY_UNCERTAIN"
    assert len(notices) == 1
    assert "تعذّر تأكد وصولها" in notices[0]
    assert "تحقق مما وصلك" in notices[0]
    assert "قبل وصول نسخة مؤكدة" not in notices[0]
    assert "ستُعاد المحاولة" not in notices[0]
    assert len(calls) == 1
    assert elapsed < 5


def test_cycle_deadline_during_close_after_partial_read_timeout_keeps_partial_uncertain(
        tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "MAX_TELEGRAM_SIZE", 8)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 2:
            raise bs.httpx.ReadTimeout("response lost", request=request)
        return bs.httpx.Response(
            200, json={"ok": True, "result": {"message_id": len(calls)}})

    class HangingCloseClient(bs.httpx.AsyncClient):
        async def aclose(self):
            await asyncio.sleep(30)

    finished, notices, elapsed = _run_loop_once(
        monkeypatch, tmp_path, handler=handler,
        client_cls=HangingCloseClient, cycle_timeout=0.5,
        artifact_bytes=b"0123456789abcdefghijk")
    # First part confirmed, second part's response lost, close hung past
    # the deadline: PARTIAL_UNCERTAIN is recovered as DELIVERY_UNCERTAIN
    # with the same honest notice; no manifest was sent.
    assert finished.get("outcome") == "DELIVERY_UNCERTAIN"
    assert len(notices) == 1
    assert "تعذّر تأكد وصولها" in notices[0]
    assert "تحقق مما وصلك" in notices[0]
    assert "قبل وصول نسخة مؤكدة" not in notices[0]
    assert "ستُعاد المحاولة" not in notices[0]
    assert len(calls) == 2
    assert elapsed < 5


def test_external_cancel_during_close_after_read_timeout_ends_worker(
        tmp_path, monkeypatch):
    # Classifying before close must not swallow cancellation: the same
    # ReadTimeout + hanging close, but ONE external shutdown cancel
    # instead of the cycle deadline, still ends the worker (asserted in
    # the helper) with no outcome recorded and no notice.
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise bs.httpx.ReadTimeout("response lost", request=request)

    finished, notices = _run_loop_external_cancel_during_close(
        monkeypatch, tmp_path, handler=handler)
    assert len(calls) == 1
    assert notices == []
    assert finished == {}
