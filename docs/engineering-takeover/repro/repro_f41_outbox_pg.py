# F-41 / F-16 on REAL PostgreSQL 16.4 (disposable local instance, loopback only, synthetic rows, fake notifier; no Telegram, no production).
# Part A: two concurrent _deliver_one() on the same PENDING delivery (as with two worker replicas) -> count notifier sends.
# Part B: a row left in PROCESSING (crash after claim) -> is it ever selected again by process_due_once()?
import asyncio, os, sys, time
sys.path.insert(0,'src')
from decimal import Decimal as D
from types import SimpleNamespace
import capitalguard.application.services.publication_outbox_service
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.models import User, Recommendation, PublicationDelivery
from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
from capitalguard.infrastructure.db.repository import RecommendationRepository
sends=[]
class FakeNotifier:
    bot_username="fake_bot"
    async def post_to_channel(self, ch, rec, kb):
        sends.append(ch); await asyncio.sleep(0.5); return (ch, 1000+len(sends))
def seed(tag):
    with session_scope() as s:
        u=User(telegram_user_id=int(time.time()*1000)%10**9+hash(tag)%1000, first_name="F41"); s.add(u); s.flush()
        r=Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"120","close_percent":100.0}]); s.add(r); s.flush()
        d=PublicationDelivery(recommendation_id=r.id, telegram_channel_id=-100123, operation="CREATE", status="PENDING", idempotency_key=f"f41-{tag}-{time.time()}"); s.add(d); s.flush()
        s.commit(); return r.id, d.id
async def main():
    import capitalguard.application.services.publication_outbox_service as m
    import capitalguard.interfaces.telegram.keyboards as kb
    kb.public_channel_keyboard=lambda *a,**k: None
    svc=PublicationOutboxService(repo=RecommendationRepository(), notifier=FakeNotifier())
    rid,did=seed("A")
    ent=SimpleNamespace(id=rid)
    r=await asyncio.gather(svc._deliver_one(did,ent), svc._deliver_one(did,ent))
    print("A: concurrent _deliver_one results:", [x['bucket'] for x in r], "| notifier sends:", len(sends))
    rid2,did2=seed("B")
    with session_scope() as s:
        d=s.get(PublicationDelivery,did2); d.status="PROCESSING"; d.attempts=1; s.commit()
    n=await svc.process_due_once()
    with session_scope() as s: st=s.get(PublicationDelivery,did2).status
    print("B: process_due_once processed", n, "rows; stuck row status afterwards:", st)
asyncio.run(main())
