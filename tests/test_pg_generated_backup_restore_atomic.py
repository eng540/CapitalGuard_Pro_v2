"""The real restore service, using only self-generated data on a disposable PG cluster."""
import os
from pathlib import Path
import shutil
import subprocess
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
    major = int(os.environ.get('CG_BACKUP_EXPECT_CLIENT_MAJOR', '0'))
    if major:
        for name in ('pg_dump', 'psql'):
            binary = shutil.which(name)
            assert binary
            version = subprocess.check_output([binary, '--version'], text=True).strip()
            print(version)
            assert f'(PostgreSQL) {major}.' in version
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
        yield url.set(database=source), url.set(database=restore)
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
    source, target = databases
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
        invalid = tmp_path / 'generated-with-synthetic-error.sql'
        invalid.write_bytes(clean.read_bytes() + b'\nSELECT missing_synthetic_column FROM public.proof;\n')
        monkeypatch.setattr(backup.settings, 'DATABASE_URL', target.render_as_string(hide_password=False))

        with pytest.raises(backup.BackupError, match='^psql restore failed$') as error:
            await backup.BackupService.restore_backup(str(invalid))
        assert error.value.returncode == 3 and not isinstance(error.value, backup.RestoreOutcomeUnknown)
        assert 'missing_synthetic_column' not in str(error.value)
        with dst.connect() as connection:
            assert connection.execute(text('SELECT id, label FROM proof')).all() == [(9, prior)]

        await backup.BackupService.restore_backup(str(clean))
        with dst.connect() as connection:
            assert connection.execute(text('SELECT id, label FROM proof')).all() == [(1, row)]
    finally:
        src.dispose()
        dst.dispose()
