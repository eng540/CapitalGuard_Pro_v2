# F-31: partial_close_async with price 0 and negative percent; fake repo/session (no DB), no network.
import asyncio, sys, os
from decimal import Decimal as D
from types import SimpleNamespace
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.domain.entities import RecommendationStatus as RS
try: from capitalguard.infrastructure.db.models import RecommendationStatusEnum as RS
except Exception: pass
class Repo:
    def __init__(s, r): s.r=r
    def get_for_update(s, db, i): return s.r
    def _to_entity(s, r): return r
class Sess:
    def __init__(s): s.added=[]
    def add(s,o): s.added.append(o)
    def commit(s): pass
    def refresh(s,o): pass
    def flush(s): pass
async def run(pct, price):
    rec = SimpleNamespace(id=1, public_ref="REC-1", status=RS.ACTIVE, analyst_id=1, open_size_percent=D("100"), entry=D("100"), side="LONG")
    svc = LifecycleService(Repo(rec), SimpleNamespace())
    async def noop(*a, **k): return None
    svc._sync_tracked_trades_from_recommendation = noop
    svc.notify_reply = noop
    async def cd(*a, **k): return None
    svc._commit_and_dispatch = cd
    s = Sess()
    await svc.partial_close_async(1, None, D(pct), D(price), s)
    ev = s.added[0].event_data
    print(f"pct={pct} price={price} -> open_size_after={rec.open_size_percent} event={ev['lifecycle_close_percent']} observed_return_pct={ev['observed_return_pct']}")
asyncio.run(run("50","0"))
asyncio.run(run("-20","110"))
