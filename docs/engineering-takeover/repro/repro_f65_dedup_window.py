# LOCAL pure function: fixed-bucket window edge. No DB.
from datetime import datetime, timezone, timedelta
import capitalguard.application.services  # import-cycle safe
from capitalguard.application.services.dedup_service import DedupLedgerService
s=DedupLedgerService(300)
a=datetime(2026,11,29,12,4,59,tzinfo=timezone.utc); b=a+timedelta(seconds=2)
print("2 s apart, same bucket?", s.window_start(a)==s.window_start(b), s.window_start(a), s.window_start(b))
c=a-timedelta(seconds=250)
print("250 s apart, same bucket?", s.window_start(a)==s.window_start(c))
