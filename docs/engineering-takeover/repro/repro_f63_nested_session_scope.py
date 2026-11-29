# LOCAL: SQLite file DB, no network. Shows that session_scope() nested in the same asyncio task
# reuses the same scoped Session and its exit commits + removes (closes) the OUTER session.
import os, asyncio, tempfile
d=tempfile.mkdtemp(); db=f"sqlite:///{d}/t.db"
os.environ["DATABASE_URL"]="postgresql+psycopg://u:p@127.0.0.1:1/x"  # never connected; import-time engine only
os.environ.setdefault("TELEGRAM_BOT_TOKEN","x")
from sqlalchemy import text, create_engine
import capitalguard.application.services  # resolves import cycle
from capitalguard.infrastructure.db import uow
# uow engine adds postgres keepalive args; rebuild on sqlite for the demo, same scoping logic
from sqlalchemy.orm import sessionmaker, scoped_session
uow.engine=create_engine(db)
uow._session_factory=sessionmaker(bind=uow.engine, expire_on_commit=False)
uow.SessionScoped=scoped_session(uow._session_factory, scopefunc=uow._session_scope_key)
with uow.engine.begin() as c: c.execute(text("create table t(x int)"))
other=create_engine(db)
async def handler():
    outer=uow.SessionScoped()                    # what uow_transaction does
    outer.execute(text("insert into t values (1)"))   # uncommitted work of the handler
    with uow.session_scope() as inner:           # any service that opens its own scope
        same = inner is outer
    with other.connect() as c:
        seen=c.execute(text("select count(*) from t")).scalar()
    print("inner is outer:", same)
    print("handler's uncommitted insert visible to another connection after inner scope exit:", seen==1)
    print("scoped registry has session after exit:", uow.SessionScoped.registry.has())
    # handler now fails -> it expects rollback of its work
    outer.rollback()
    with other.connect() as c:
        print("rows after handler rollback:", c.execute(text("select count(*) from t")).scalar())
asyncio.run(handler())
