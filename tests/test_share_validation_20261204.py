from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from capitalguard.application.services.replay_measurement import Levels, measure

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)

def _run(pcts):
    lv = Levels("LONG", D("0.128"), D("0.1245"), (D("0.137"), D("0.14")), pcts)
    ev = [{"type": "ACTIVATED", "timestamp": T0, "price": D("0.128")},
          {"type": "TP1", "timestamp": T0 + timedelta(hours=1), "price": D("0.137")},
          {"type": "SL", "timestamp": T0 + timedelta(hours=2), "price": D("0.1245")}]
    return measure(lv, ev)

def test_partial_close_then_stop():
    out = _run((D("0.2"), D("0.8")))
    assert abs(D(out["pnl_pct"]) - D("-0.78")) < D("0.01")

def test_shares_sum_not_one_refused():
    for bad in ((D("0.3"), D("0.3")), (D("50"), D("50")), (D("0.6"), D("0.6"))):
        out = _run(bad)
        assert out["pnl_pct"] in (None, "None") and out.get("pnl_note") == "SHARES_INVALID"
