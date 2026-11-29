# F-32: service-level ownership check, fake repo (no DB/network). Record owned by analyst_id=1; caller is user 999.
import asyncio, sys, os
from decimal import Decimal as D
from types import SimpleNamespace
sys.path.insert(0,'src')
os.environ.setdefault("DATABASE_URL","sqlite://"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","123:fake"); os.environ.setdefault("ENV","test")
from capitalguard.infrastructure.db.models.base import Base
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import RecommendationStatusEnum as RS
class Repo:
    def __init__(s,r): s.r=r
    def get_for_update(s,db,i): return s.r
    def _to_entity(s,r): return r
class Sess:
    def add(s,o): pass
    def commit(s): pass
def mk(): return SimpleNamespace(id=1, status=RS.ACTIVE, analyst_id=1, side="LONG", entry=D("100"), stop_loss=D("95"), targets=[{"price":"110","close_percent":100.0}], open_size_percent=D("100"), notes=None)
async def noop(*a,**k): return None
def svc(rec):
    s=LifecycleService(Repo(rec), SimpleNamespace()); s._sync_tracked_trades_from_recommendation=noop; s.notify_reply=noop; s._commit_and_dispatch=noop; return s
async def main():
    rec=mk(); await svc(rec).update_sl_for_user_async(1,"999",D("97"),Sess()); print("update_sl by non-owner ->", "ACCEPTED, stop_loss now", rec.stop_loss)
    rec=mk(); await svc(rec).move_sl_to_breakeven_async(1,Sess()); print("move_sl_to_breakeven (no user arg) -> stop_loss now", rec.stop_loss)
    rec=mk()
    try:
        await svc(rec).close_recommendation_async(1,"999",D("105"),Sess())
    except Exception as e: print("close_recommendation by non-owner ->", type(e).__name__, e)
asyncio.run(main())
