"""CG-A08: single-file backup delivery declares bytes + SHA-256, like the split manifest."""
import asyncio
import hashlib
import logging
from types import SimpleNamespace

from capitalguard.infrastructure.db import backup_service as bs


def test_single_file_backup_caption_carries_fingerprint(tmp_path, monkeypatch, caplog):
    archive = tmp_path / "backup_pg_test.sql.gz"
    data = b"synthetic-dump-bytes" * 64
    archive.write_bytes(data)
    sent = []

    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def aclose(self): await self.__aexit__()
        async def post(self, url, *, data, files):
            name, payload, _ = files["document"]
            sent.append((name, payload, data["caption"]))
            return SimpleNamespace(status_code=200,
                                   json=lambda: {"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(bs.httpx, "AsyncClient", lambda **_: Client())
    with caplog.at_level(logging.INFO, logger="uvicorn.error.capitalguard.backup"):
        ok = asyncio.run(bs.BackupService.send_backup_to_telegram(str(archive), "test", "1"))
    assert ok == "SENT" and len(sent) == 1
    name, payload, caption = sent[0]
    digest = hashlib.sha256(data).hexdigest()
    assert payload == data
    assert f"FILE {name}" in caption
    assert f"BYTES {len(data)}" in caption
    assert f"SHA256 {digest}" in caption
    assert any(digest in r.getMessage() for r in caplog.records)
