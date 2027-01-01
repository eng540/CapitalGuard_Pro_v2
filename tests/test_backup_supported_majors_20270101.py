"""Supported backup majors cover the live Supabase server (2027-01-01 defect).

Live /backup failed closed with 'unsupported PostgreSQL backup version'
because Core's clean Supabase database runs a server major outside the
old {15, 18} set. The supported set, the Core image clients, and the
generated-dump header gate must agree on 15/16/17/18, and still fail
closed outside it.
"""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.infrastructure.db import backup_service as bs

ROOT = Path(__file__).resolve().parents[1]


def test_supported_majors_cover_supabase_and_previous_hosts():
    assert bs._SUPPORTED_BACKUP_MAJORS == frozenset({15, 16, 17, 18})


def test_core_image_installs_every_supported_client():
    dockerfile = (ROOT / "Dockerfile").read_text()
    for major in sorted(bs._SUPPORTED_BACKUP_MAJORS):
        assert f"postgresql-client-{major}" in dockerfile


@pytest.mark.parametrize("version_num,major", [(150020, 15), (160004, 16), (170006, 17), (180001, 18)])
@pytest.mark.asyncio
async def test_version_probe_accepts_supported_majors(monkeypatch, version_num, major):
    monkeypatch.setattr(bs, "_backup_client", lambda m, tool: f"client-{m}-{tool}")
    command = AsyncMock(return_value=SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(f"{version_num}\n".encode(), b"")),
    ))
    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", command)
    assert await bs._backup_server_major({"PGDATABASE": "synthetic"}) == major


@pytest.mark.parametrize("version_num", [140012, 190000])
@pytest.mark.asyncio
async def test_version_probe_still_fails_closed_outside_supported(monkeypatch, version_num):
    monkeypatch.setattr(bs, "_backup_client", lambda m, tool: f"client-{m}-{tool}")
    command = AsyncMock(return_value=SimpleNamespace(
        returncode=0,
        communicate=AsyncMock(return_value=(f"{version_num}\n".encode(), b"")),
    ))
    monkeypatch.setattr(bs.asyncio, "create_subprocess_exec", command)
    with pytest.raises(bs.BackupError, match="unsupported PostgreSQL backup version"):
        await bs._backup_server_major({"PGDATABASE": "synthetic"})


@pytest.mark.parametrize("major", [16, 17])
def test_generated_dump_header_accepts_new_majors(tmp_path, major):
    dump = tmp_path / "synthetic.sql"
    dump.write_bytes(
        b"-- PostgreSQL database dump\n"
        + f"-- Dumped from database version {major}.6\n".encode()
        + f"-- Dumped by pg_dump version {major}.6\n".encode()
        + b"\nSET statement_timeout = 0;\n"
    )
    assert bs._generated_dump_major(str(dump)) == major


def test_backup_client_rejects_unsupported_major():
    with pytest.raises(bs.BackupError, match="unsupported PostgreSQL backup version"):
        bs._backup_client(19, "pg_dump")
