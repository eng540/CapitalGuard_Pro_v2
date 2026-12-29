"""An explicitly requested backup that is undelivered or fails tells the admin; nothing schedules backups."""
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
    assert any("Starting explicitly requested backup" in r.getMessage() for r in caplog.records)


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
