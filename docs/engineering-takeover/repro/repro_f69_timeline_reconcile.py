"""F-69 repro (local, pure): reconcile_timeline mixes aware datetimes with naive datetime.max; tolerance 0 falls back to 0.15."""
from datetime import datetime, timezone
import capitalguard.application.services  # import-cycle guard
from capitalguard.application.services.historical_outcome_reconciliation_service import (
    HistoricalOutcomeReconciliationService as S, TimelineEventInput as E)
s = S()
ev = [E("ACTIVATED", datetime(2026,1,1,tzinfo=timezone.utc), 1), E("TP1", None, 2), E("SL", datetime(2026,1,2,tzinfo=timezone.utc), 3)]
try:
    print("timeline:", s.reconcile_timeline(ev))
except Exception as e:
    print("timeline raised:", type(e).__name__, e)
r = s.check_reported_outcome(side="LONG", entry="100", exit_price="100.10", reported_pnl_pct="0", tolerance_pct="0")
print("tolerance=0, diff 0.10 ->", r.status, "(strict zero tolerance would be MISMATCH)")
r = s.check_reported_outcome(side="LONG", entry="100", exit_price="102", reported_pnl_pct="20")
print("10x leverage reported 20% vs 2% move ->", r.status)
