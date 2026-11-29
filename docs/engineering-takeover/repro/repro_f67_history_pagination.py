# LOCAL: in-memory fake backend only (no Telegram, no session). Two possible backend semantics, since the repo defines none.
from datetime import datetime, timezone
import capitalguard.application.services  # import-cycle safe
from capitalguard.application.services.authorized_history_connector import (
    AuthorizedHistoryConnector, ReaderAccountPolicy, ConnectorMessage)
CH=-1001
ALL=[ConnectorMessage(CH,i,datetime(2026,1,1,tzinfo=timezone.utc),f"m{i}") for i in range(1,501)]  # ids 1..500
class OlderThan:   # offset_id style: returns messages with id < from_message_id (0 = newest)
    def get_history(self,*,channel_id,from_message_id,limit):
        pool=[m for m in ALL if from_message_id==0 or m.message_id<from_message_id]
        return sorted(pool,key=lambda m:-m.message_id)[:limit]
class NewerThan:   # id > from_message_id, ascending crawl
    def get_history(self,*,channel_id,from_message_id,limit):
        return sorted([m for m in ALL if m.message_id>from_message_id],key=lambda m:m.message_id)[:limit]
pol=ReaderAccountPolicy("a","ref",frozenset({CH}))
for name,b in (("older-than(offset_id)",OlderThan()),("newer-than(ascending)",NewerThan())):
    c=AuthorizedHistoryConnector(policy=pol,backend=b,page_size=100)
    payload,cp=c.fetch_manifest_page(channel_id=CH,max_pages=10)
    ids=[r["telegram_message_id"] for r in payload["records"]]
    print(f"{name}: pages={cp.pages_fetched} records={len(ids)} unique={len(set(ids))} (500 messages exist, max_pages=10)")
# resume from the returned checkpoint (older-than semantics, the repo's own Telethon backend and test fake use max_id/older-than)
c=AuthorizedHistoryConnector(policy=pol,backend=OlderThan(),page_size=100)
p1,cp1=c.fetch_manifest_page(channel_id=CH,max_pages=10)
p2,cp2=c.fetch_manifest_page(channel_id=CH,from_message_id=cp1.last_message_id,max_pages=10)
print("run1 checkpoint last_message_id:",cp1.last_message_id,"min id fetched:",min(r["telegram_message_id"] for r in p1["records"]))
print("run2 from checkpoint: records",len(p2["records"]),"ids",min(r["telegram_message_id"] for r in p2["records"]),"-",max(r["telegram_message_id"] for r in p2["records"]),"checkpoint",cp2.last_message_id)
