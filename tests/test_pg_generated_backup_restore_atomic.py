"""The real restore service, using only self-generated data on a disposable PG cluster."""
import gzip
import os
from pathlib import Path
import re
import subprocess
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from capitalguard.infrastructure.db import backup_service as backup


@pytest.fixture
def databases(monkeypatch, tmp_path):
    configured = os.environ.get('CG_TEST_PG_URL')
    cluster_id = os.environ.get('CG_TEST_PG_CLUSTER_ID')
    if not configured or not cluster_id:
        pytest.skip('Requires an explicitly identified disposable local PostgreSQL cluster')
    url = make_url(configured)
    assert url.get_backend_name() == 'postgresql' and url.host == '127.0.0.1' and not url.query
    assert url.database.startswith('cg_test')
    root = os.environ.get('CG_TEST_BACKUP_CLIENT_ROOT')
    if root:
        monkeypatch.setattr(backup, '_BACKUP_CLIENT_ROOT', Path(root))
    major = int(os.environ.get('CG_BACKUP_EXPECT_CLIENT_MAJOR', '0'))
    assert major in (15, 16, 17, 18), 'pin the expected supported PostgreSQL server major'
    for expected in (15, 16, 17, 18):
        for name in ('pg_dump', 'psql'):
            binary = backup._backup_client(expected, name)
            version = subprocess.check_output([binary, '--version'], text=True).strip()
            print(version)
            assert f'(PostgreSQL) {expected}.' in version
    admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
    name = uuid4().hex[:12]
    source, restore = f'cg_test_generated_{name}', f'cg_test_restore_{name}'
    created = []
    try:
        with admin.connect() as connection:
            assert str(connection.scalar(text('SELECT system_identifier FROM pg_control_system()'))) == cluster_id
            if major:
                version_num = int(connection.scalar(text('SHOW server_version_num')))
                assert version_num // 10000 == major
                print(f'PostgreSQL server version_num={version_num}')
            for database in (source, restore):
                connection.exec_driver_sql(f'CREATE DATABASE {database}')
                created.append(database)
        monkeypatch.setattr(backup, 'BACKUP_DIR', tmp_path / 'synthetic-dumps')
        yield url.set(database=source), url.set(database=restore), major
    finally:
        try:
            if created:
                with admin.connect() as connection:
                    for database in reversed(created):
                        connection.exec_driver_sql(f'DROP DATABASE {database} WITH (FORCE)')
        finally:
            admin.dispose()


@pytest.mark.asyncio
async def test_generated_clean_dump_restores_and_sql_error_rolls_back(databases, monkeypatch, tmp_path):
    source, target, major = databases
    src, dst = create_engine(source), create_engine(target)
    row = 'synthetic backup row'
    prior = 'synthetic pre-restore row'
    try:
        with src.begin() as connection:
            connection.exec_driver_sql('CREATE TABLE proof (id integer PRIMARY KEY, label text NOT NULL)')
            connection.execute(text('INSERT INTO proof VALUES (1, :label)'), {'label': row})
        with dst.begin() as connection:
            connection.exec_driver_sql('CREATE TABLE proof (id integer PRIMARY KEY, label text NOT NULL)')
            connection.execute(text('INSERT INTO proof VALUES (9, :label)'), {'label': prior})

        monkeypatch.setattr(backup.settings, 'DATABASE_URL', source.render_as_string(hide_password=False))
        clean = Path(await backup.BackupService.create_backup())
        assert backup.is_pg_dump(str(clean)) and clean.stat().st_size > 0
        assert backup._generated_dump_major(str(clean)) == major
        # F-84: the delivered backup may be the gzip container of the same plain dump;
        # derived fixtures are built from the plain bytes either way.
        clean_plain = gzip.open(clean, 'rb').read() if str(clean).endswith('.gz') else clean.read_bytes()
        invalid = tmp_path / 'generated-with-synthetic-error.sql'
        invalid.write_bytes(clean_plain + b'\nSELECT missing_synthetic_column FROM public.proof;\n')
        monkeypatch.setattr(backup.settings, 'DATABASE_URL', target.render_as_string(hide_password=False))

        with pytest.raises(backup.BackupError, match='^psql restore failed$') as error:
            await backup.BackupService.restore_backup(str(invalid))
        assert error.value.returncode == 3 and not isinstance(error.value, backup.RestoreOutcomeUnknown)
        assert 'missing_synthetic_column' not in str(error.value)
        with dst.connect() as connection:
            assert connection.execute(text('SELECT id, label FROM proof')).all() == [(9, prior)]

        # The known target mismatch refuses before invoking a write client.
        incompatible = tmp_path / 'generated-with-alternate-header.sql'
        other_major = 18 if major == 15 else 15
        incompatible.write_bytes(re.sub(rb'(-- Dumped (?:from database|by pg_dump) version )\d+\.\d+',
                                      lambda m: m[1] + f'{other_major}.0'.encode(), clean_plain, count=2))
        with pytest.raises(backup.BackupError, match='does not match target PostgreSQL version'):
            await backup.BackupService.restore_backup(str(incompatible))
        # A moving endpoint between the read and restore must still fail on the
        # same session before any dump statement. The test overrides ONLY the preflight.
        with monkeypatch.context() as route_change:
            route_change.setattr(backup, '_backup_server_major', AsyncMock(return_value=other_major))
            with pytest.raises(backup.BackupError, match='^psql restore failed$') as mismatch:
                await backup.BackupService.restore_backup(str(incompatible))
        assert mismatch.value.returncode == 3
        with dst.connect() as connection:
            assert connection.execute(text('SELECT id, label FROM proof')).all() == [(9, prior)]

        if major == 15:
            # Exercise the actual legacy format, not a rewritten dump: 18 can
            # dump 15, but that output must not be accepted by the strict reader.
            old_mixed = tmp_path / 'legacy-generated-by-18.sql'
            with backup._libpq_env(source.set(drivername='postgresql').render_as_string(hide_password=False)) as env:
                subprocess.run([backup._backup_client(18, 'pg_dump'), '-w', '--clean', '--if-exists',
                                '--no-owner', '--no-privileges', '-f', str(old_mixed)], env=env, check=True)
            with pytest.raises(backup.BackupError, match='client and source versions are incompatible'):
                await backup.BackupService.restore_backup(str(old_mixed))
            with dst.connect() as connection:
                assert connection.execute(text('SELECT id, label FROM proof')).all() == [(9, prior)]

        await backup.BackupService.restore_backup(str(clean))
        with dst.connect() as connection:
            assert connection.execute(text('SELECT id, label FROM proof')).all() == [(1, row)]
    finally:
        src.dispose()
        dst.dispose()
