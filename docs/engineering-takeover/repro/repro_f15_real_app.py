# F-15 strengthened: the REAL FastAPI app object (all middleware, no startup events), a synthetic SQLite DB, a stub price service.
# Shows that an unauthenticated GET returns recommendation data for sequential integer ids. Synthetic data only, no network.
import os, sys, tempfile
sys.path.insert(0, 'src')
db = os.path.join(tempfile.mkdtemp(), 'f15.db')
os.environ.update(DATABASE_URL=f"sqlite:///{db}", TELEGRAM_BOT_TOKEN="123:fake", ENV="test", API_KEY="k")
from decimal import Decimal as D
from types import SimpleNamespace
from fastapi.testclient import TestClient
import capitalguard.interfaces.api.main as main
from capitalguard.infrastructure.db.models.base import Base
from contextlib import nullcontext
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from capitalguard.interfaces.api.routers import webapp as webapp_mod
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)  # repo uow engine cannot connect to SQLite (keepalives args)
_S = sessionmaker(bind=engine, expire_on_commit=False)(); session_scope = lambda: nullcontext(_S)
webapp_mod.session_scope = session_scope
from capitalguard.infrastructure.db.models import User, Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository
Base.metadata.create_all(engine)
with session_scope() as s:
    u = User(telegram_user_id=1001, first_name="Victim"); s.add(u); s.flush()
    r = Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                       targets=[{"price": "120", "close_percent": 100.0}]); s.add(r); s.commit(); rid = r.id
class P:
    async def get_cached_price(self, *a, **k): return 105.0
main.app.state.services = {"lifecycle_service": SimpleNamespace(repo=RecommendationRepository()), "price_service": P()}
c = TestClient(main.app)   # no `with`: startup handlers are not run
resp = c.get(f"/api/webapp/signal/{rid}")
print("status", resp.status_code, "| no credential sent")
body = resp.json(); print(sorted(body.keys())[:12])
assert resp.status_code == 200 and body.get("ok") is not False, body
assert any(k in str(body) for k in ("100", "90", "120")), body
print("RESULT: F-15 reproduced on the real app object (synthetic row)")
