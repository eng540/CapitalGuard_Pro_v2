# Disposable local PostgreSQL 16 (pgserver, unix socket under /tmp, no network, no credentials). Runs alembic upgrade head + repo verify scripts. Synthetic; no production.
import pgserver, tempfile, subprocess, os, sys
d=tempfile.mkdtemp(prefix='pgdisp_',dir='/tmp')
s=pgserver.get_server(d, cleanup_mode='delete')
uri=s.get_uri().replace('postgresql://','postgresql+psycopg://')
env=dict(os.environ, DATABASE_URL=uri, API_KEY='test_api_key', TELEGRAM_BOT_TOKEN='123:fake_token', ENV='test', PYTHONPATH='src:.')
print('contrib pg_trgm available:', 'pg_trgm' in s.psql("select name from pg_available_extensions where name='pg_trgm';"))
for cmd in (sys.argv[1:] or [['alembic','upgrade','head']]):
    pass
steps=[['alembic','upgrade','head'],['python','scripts/verify_fresh_postgres_migration.py']]
for c in steps:
    c[0]=os.path.join(os.path.dirname(sys.executable),c[0])
    r=subprocess.run(c,env=env,capture_output=True,text=True)
    print('$',' '.join(c[1:]),'-> rc',r.returncode); print((r.stdout+r.stderr)[-1800:])
    if r.returncode: break
