# F-82 (LOW, label semantics): HistoricalForwardingService._lifecycle_status. Pure static method, no DB.
import capitalguard.application.services
from types import SimpleNamespace as NS
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService as S
sig = NS(targets=[1,2,3])
for ev in (["ACTIVATED","TP1","TP2","SL"], ["ACTIVATED","TP1","TP2","TP3"], ["ACTIVATED","SL"], ["ACTIVATED","TP1","AMBIGUOUS"]):
    print(ev, "->", S._lifecycle_status(sig, [NS(event_type=e) for e in ev]))
