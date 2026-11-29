"""alembic/env.py must pass DATABASE_URL to alembic without ini '%' interpolation corrupting it.

Read-only against the disposable cg_test* PG (runs `alembic current`); no schema changes.
"""
import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from tests.test_pg_migrations_roundtrip import URL, _is_local, _parse

ROOT = Path(__file__).resolve().parents[1]
DBNAME, _HOST = _parse(URL)
pytestmark = pytest.mark.skipif(
    not (URL.startswith("postgresql") and DBNAME.startswith("cg_test") and _is_local(_HOST)),
    reason="set CG_TEST_PG_URL to a local cg_test* PostgreSQL database",
)


def _cfg():
    c = Config(str(ROOT / "alembic.ini"))
    c.set_main_option("script_location", str(ROOT / "alembic"))
    return c


def _run(monkeypatch, url_obj):
    # render_as_string percent-encodes (e.g. '/' -> %2F, '@' in password -> %40): exactly the shape that broke ini interpolation
    monkeypatch.setenv("DATABASE_URL", url_obj.render_as_string(hide_password=False))
    command.current(_cfg())  # connects through env.py's online path; raises on a bad/garbled URL


def test_env_accepts_percent_encoded_password(monkeypatch):
    # trust-auth disposable cluster ignores the password; the point is that '%' survives env.py -> engine
    u = make_url(URL.replace("psycopg2", "psycopg")).set(password="p%40ss%25w0rd")
    _run(monkeypatch, u)


def test_env_accepts_percent_encoded_socket_path(monkeypatch):
    u = make_url(URL.replace("psycopg2", "psycopg"))
    host = u.host or u.query.get("host")
    if not str(host).startswith("/"):
        pytest.skip("TCP URL; socket path covered by the socket run")
    assert "%2F" in u.render_as_string(hide_password=False)
    _run(monkeypatch, u)


def test_env_plain_url_without_percent_unchanged(monkeypatch):
    s = URL.replace("psycopg2", "psycopg")
    assert "%" not in s
    monkeypatch.setenv("DATABASE_URL", s)
    command.current(_cfg())
