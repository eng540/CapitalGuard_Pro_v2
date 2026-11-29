# LOCAL pure function; no DB, no network.
import capitalguard.application.services  # import-cycle safe
from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService as F
cases={
 "plain new signal":"LONG BTCUSDT entry 60000 sl 59000 tp 61000",
 "new signal quoting last result":"Previous trade closed +4%. New: LONG BTCUSDT entry 60000 sl 59000 tp 61000",
 "new signal w/ 'update' word":"Free update: SHORT ETHUSDT entry 3000 sl 3100 tp 2900",
 "ar: new signal w/ تعديل":"شراء BTCUSDT دخول 60000 وقف 59000 هدف 61000 (بدون تعديل)",
 "word 'disclosed'":"LONG SOLUSDT entry 150 sl 140 tp 160 (risk disclosed)",
 "real close":"Trade closed at 61000",
}
for k,t in cases.items(): print(f"{k:34s} -> {F._event_relation(t)[0]}")
