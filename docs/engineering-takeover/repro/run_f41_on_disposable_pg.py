# F-41 / F-16 runner. Starts a disposable local PostgreSQL (pgserver, unix socket, no network, synthetic rows),
# creates the tables with metadata.create_all, then runs repro_f41_outbox_pg.py against it and asserts the two claims.
# Needs Python 3.11+, requirements.txt and pgserver. Run from the repo root:
#   python docs/engineering-takeover/repro/run_f41_on_disposable_pg.py
# pgserver builds have no pg_trgm (see F-06). That does not matter here: alembic is not used.
import os, subprocess, sys, tempfile
import pgserver

d = tempfile.mkdtemp(prefix="pgd_", dir="/tmp")
server = pgserver.get_server(d, cleanup_mode="delete")
uri = server.get_uri().replace("postgresql://", "postgresql+psycopg://")
env = dict(os.environ, DATABASE_URL=uri, TELEGRAM_BOT_TOKEN="123:fake", ENV="test", API_KEY="k", PYTHONPATH="src")
setup = (
    "import sys,os; sys.path.insert(0,'src');"
    "from capitalguard.infrastructure.db.models.base import Base;"
    "import capitalguard.infrastructure.db.models;"
    "from sqlalchemy import create_engine;"
    "Base.metadata.create_all(create_engine(os.environ['DATABASE_URL']))"
)
c = subprocess.run([sys.executable, "-c", setup], env=env, capture_output=True, text=True)
assert c.returncode == 0, c.stderr[-800:]
r = subprocess.run([sys.executable, "docs/engineering-takeover/repro/repro_f41_outbox_pg.py"],
                   env=env, capture_output=True, text=True, timeout=80)
out = r.stdout
print(out)
assert r.returncode == 0, (r.stderr or "")[-800:]
assert "notifier sends: 2" in out, "F-41 not reproduced (expected 2 sends from 2 concurrent workers)"
assert "stuck row status afterwards: PROCESSING" in out, "F-16 not reproduced (expected the PROCESSING row to stay stuck)"
print("RESULT: F-41 and F-16 reproduced on a disposable PostgreSQL")
