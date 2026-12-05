from decimal import Decimal as D
from types import SimpleNamespace as NS
from capitalguard.application.services.position_returns import close_fields

def test_tp1_20pct_then_stop_is_weighted_not_last_exit():
    ev = [NS(event_type="TP1_HIT", event_timestamp=None, id=1,
             event_data={"price": "0.137", "lifecycle_close_percent": "20"})]
    f = close_fields(D("0.128"), "LONG", ev, D("0.1245"), D("80"), D("-2.73"))
    assert abs(D(str(f["pnl_percentage"])) - D("-0.78")) < D("0.01"), f
