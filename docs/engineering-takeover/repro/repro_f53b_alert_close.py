# Synthetic: real AlertService._find_user_id_for_rec with a recommendation and a user_trade that share the same integer id,
# and the "first CloseAction only" selection pattern from _symbol_worker (copied logic, labelled).
from capitalguard.application.services.alert_service import AlertService
a = AlertService.__new__(AlertService)
trigs = [
  {"id": 5, "item_type": "user_trade", "user_id": "TRADER-TG-111"},
  {"id": 5, "item_type": "recommendation", "user_id": "ANALYST-TG-222"},
]
print("user_id used to close REC 5:", a._find_user_id_for_rec(5, trigs), "(rec owner is ANALYST-TG-222)")
