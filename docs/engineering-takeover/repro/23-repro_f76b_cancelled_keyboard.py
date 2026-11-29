# F-81: keyboards.py handles CANCELLED user trades as unknown. Pure functions, no DB.
import capitalguard.application.services
from types import SimpleNamespace as NS
from capitalguard.interfaces.telegram import keyboards as k
from capitalguard.domain.entities import UserTradeStatus as U
print("statuses:", [s.value for s in U])
item = NS(is_user_trade=True, orm_status_value="CANCELLED", entry=100, stop_loss=90, side="LONG")
print("icon for CANCELLED:", repr(k.StatusDeterminer.determine_icon(item)), "| ERROR icon:", repr(k.StatusIcons.ERROR))
kb = k.build_user_trade_control_keyboard(5, "CANCELLED")
print("buttons for CANCELLED:", [[b.text for b in r] for r in kb.inline_keyboard] if kb else None)
