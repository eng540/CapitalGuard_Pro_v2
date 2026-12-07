"""B1 delta: pg_dump/pg_restore proof and seeded historical_* data across upgrades (real PostgreSQL, disposable local cluster)."""
import os
import shutil
import subprocess
import uuid
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.test_pg_migrations_roundtrip import cfg, pytestmark, URL, DBNAME  # noqa: F401

HIST = "20251212_add_historical_signal_reconstruction"


def _seed_historical(eng):
    with eng.begin() as c:
        c.execute(text("INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 11, 'ANALYST', true), (2, 12, 'TRADER', true)"))
        c.execute(text("INSERT INTO historical_import_batches (id, batch_ref, source_kind, status, manifest_hash, total_records, accepted_records, rejected_records, requested_by_user_id) VALUES (1,'B-1','MANIFEST','DRY_RUN','h1',2,1,1,2)"))
        c.execute(text("INSERT INTO historical_signal_evidence (id, batch_id, message_revision, source_kind, message_timestamp, content_hash, dedup_key, evidence_confidence) VALUES (1,1,0,'MANIFEST','2025-01-01T00:00:00Z','c1','d1',0.8),(2,1,1,'MANIFEST','2025-01-02T00:00:00Z','c2','d2',0.5)"))
        c.execute(text("INSERT INTO historical_signals (id, public_ref, evidence_id, analyst_id, decision_timestamp, status, trust_tier, confidence_score, eligible_for_ranking) VALUES (1,'HS-1',1,1,'2025-01-01T01:00:00Z','IMPORTED','UNVERIFIED',0.8,false),(2,'HS-2',2,1,'2025-01-02T01:00:00Z','IMPORTED','UNVERIFIED',0.5,true)"))


def _hist_snapshot(eng):
    q = {
        "batches": "select id, batch_ref, status, manifest_hash, total_records, accepted_records, rejected_records, requested_by_user_id from historical_import_batches order by id",
        "evidence": "select id, batch_id, message_revision, content_hash, dedup_key, evidence_confidence::text from historical_signal_evidence order by id",
        "signals": "select id, public_ref, evidence_id, analyst_id, status, trust_tier, confidence_score::text, eligible_for_ranking from historical_signals order by id",
    }
    with eng.connect() as c:
        return {k: [tuple(r) for r in c.execute(text(v))] for k, v in q.items()}


def test_historical_rows_survive_all_later_migrations_and_roundtrip(cfg):
    from alembic import command

    c, eng = cfg
    command.upgrade(c, HIST)
    _seed_historical(eng)
    before = _hist_snapshot(eng)
    assert len(before["signals"]) == 2
    command.upgrade(c, "head")
    assert _hist_snapshot(eng) == before
    with eng.connect() as conn:  # RESTRICT FK still protects evidence
        assert conn.execute(text("select count(*) from historical_signals s left join historical_signal_evidence e on e.id=s.evidence_id where e.id is null")).scalar() == 0
    command.downgrade(c, HIST)
    assert _hist_snapshot(eng) == before
    command.upgrade(c, "head")
    assert _hist_snapshot(eng) == before


def _table_digests(eng):
    out = {}
    with eng.connect() as c:
        names = [r[0] for r in c.execute(text("select tablename from pg_tables where schemaname='public' order by 1"))]
        for n in names:
            out[n] = tuple(c.execute(text(f'select count(*), coalesce(md5(string_agg(t::text, \'|\' order by t::text)), \'\') from "{n}" t')).one())
    return out


def _scrub(text_, secret):
    if not secret:
        return text_
    from urllib.parse import quote

    for v in {secret, quote(secret), quote(secret, safe=""), secret.replace("\\", "\\\\").replace(":", "\\:")}:
        text_ = text_.replace(v, "***")
    return text_


def run_libpq(exe, url_obj, database, args, workdir):
    """Run pg_dump/pg_restore against `url_obj` without exposing the password.

    The libpq URI has the password field removed (not masked: '***' would change the credential);
    the password goes through a 0600 PGPASSFILE that is deleted afterwards. Failures raise an
    AssertionError with scrubbed stderr only (no argv/env, so no CalledProcessError repr).
    """
    pw = url_obj.password
    # URL.set(password=None) is a no-op in SQLAlchemy (keeps the password); _replace really removes the field
    uri = url_obj.set(drivername="postgresql", database=database)._replace(password=None).render_as_string(hide_password=False)
    env = {k: v for k, v in os.environ.items() if k not in ("PGPASSWORD", "PGPASSFILE")}
    passfile = None
    if pw:
        esc = lambda x: x.replace("\\", "\\\\").replace(":", "\\:")  # noqa: E731
        passfile = os.path.join(str(workdir), f"pgpass-{uuid.uuid4().hex}")
        fd = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"*:*:*:{esc(url_obj.username or '*')}:{esc(pw)}\n")
        env["PGPASSFILE"] = passfile
    try:
        r = subprocess.run([exe, *args, "-d", uri], capture_output=True, text=True, env=env)
    finally:
        if passfile and os.path.exists(passfile):
            os.unlink(passfile)
    if r.returncode != 0:
        raise AssertionError(f"{os.path.basename(exe)} exited {r.returncode}: {_scrub((r.stderr or '').strip()[-500:], pw)}") from None
    return r


def test_pg_dump_restore_preserves_schema_data_and_allows_further_migration(cfg, tmp_path):
    from alembic import command

    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    if not (pg_dump and pg_restore):
        pytest.skip("pg_dump/pg_restore not on PATH")
    c, eng = cfg
    command.upgrade(c, HIST)
    _seed_historical(eng)
    command.upgrade(c, "head")
    before = _table_digests(eng)
    assert before["historical_signals"][0] == 2 and before["users"][0] == 2

    u = make_url(URL.replace("psycopg2", "psycopg"))

    dump = tmp_path / "cg.dump"
    run_libpq(pg_dump, u, DBNAME, ["-Fc", "-f", str(dump)], tmp_path)
    target = DBNAME + "_restored"
    admin = create_engine(u.set(database="postgres").render_as_string(hide_password=False), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as a:
            a.execute(text(f'DROP DATABASE IF EXISTS "{target}"'))
            a.execute(text(f'CREATE DATABASE "{target}"'))
        run_libpq(pg_restore, u, target, ["--no-owner", str(dump)], tmp_path)
        reng = create_engine(u.set(database=target).render_as_string(hide_password=False))
        try:
            assert _table_digests(reng) == before  # byte-identical row content per table
            # Close every connection explicitly: a bare `eng.connect().execute(...)` stays idle in transaction until it
            # is garbage collected, and the next test's DROP SCHEMA ... CASCADE then waits on it forever (CI hang).
            with reng.connect() as conn, eng.connect() as src:
                assert conn.execute(text("select count(*) from pg_constraint where contype='f'")).scalar() == \
                    src.execute(text("select count(*) from pg_constraint where contype='f'")).scalar()
                assert conn.execute(text("select version_num from alembic_version")).scalar() == \
                    src.execute(text("select version_num from alembic_version")).scalar()
            # a restored database can be migrated further (downgrade/upgrade the newest revisions)
            os.environ["DATABASE_URL"] = u.set(database=target).render_as_string(hide_password=False).replace("%2F", "/")
            command.downgrade(c, "-2")
            command.upgrade(c, "head")
            assert _table_digests(reng)["historical_signals"] == before["historical_signals"]
        finally:
            reng.dispose()
            os.environ["DATABASE_URL"] = URL.replace("psycopg2", "psycopg")
    finally:
        with admin.connect() as a:
            a.execute(text(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)'))
        admin.dispose()


def test_run_libpq_never_leaks_password_canary(tmp_path, capfd):
    """A fake pg tool that dumps its argv, env and passfile to stderr and fails must not leak the dummy password."""
    canary = "Canary%40pw:zq9"  # dummy, never a real credential
    fake = tmp_path / "fake_pg"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "ARGV: $*" >&2\n'
        f'echo "$*" > {tmp_path}/argv.txt\n'
        'echo "PASSFILE_MODE: $(stat -c %a "$PGPASSFILE")" >&2\n'
        'echo "PASSFILE: $(cat "$PGPASSFILE")" >&2\n'
        'echo "ENVPW: ${PGPASSWORD:-none}" >&2\n'
        "exit 3\n"
    )
    fake.chmod(0o755)
    u = make_url("postgresql+psycopg://cg_test_user@/cg_test_x?host=/tmp/none").set(password=canary)
    with pytest.raises(AssertionError) as ei:
        run_libpq(str(fake), u, "cg_test_x", ["-Fc"], tmp_path)
    captured = capfd.readouterr()
    from urllib.parse import quote

    blob = repr(ei.value) + str(ei.value) + captured.out + captured.err + repr(ei.traceback[-1].statement) + (str(ei.value.__cause__) or "")
    for v in (canary, quote(canary), quote(canary, safe=""), "Canary"):
        assert v not in blob
    assert ei.value.__cause__ is None
    argv = (tmp_path / "argv.txt").read_text()
    assert "Canary" not in argv and "cg_test_user@" in argv and "pgpass" not in argv  # password absent from argv; user present
    assert not list(tmp_path.glob("pgpass-*"))  # passfile removed
