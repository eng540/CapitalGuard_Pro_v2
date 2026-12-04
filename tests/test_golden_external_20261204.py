"""Arithmetic golden cases from an external reviewer (untrusted). Touch timing is THEIR data; we check only
that measure() turns the stated touches + shares into the same weighted result."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
import pytest
from capitalguard.application.services.replay_measurement import Levels, measure

T0 = datetime(2025, 12, 1, tzinfo=timezone.utc)

def _ev(*items):
    out = [{"type": "ACTIVATED", "timestamp": T0, "price": None}]
    for i, (t, p) in enumerate(items, 1):
        out.append({"type": t, "timestamp": T0 + timedelta(hours=i), "price": D(p)})
    return out

CASES = [
    # name, side, entry, stop, targets, shares, touches, expected pnl, expected R
    ("MITO", "LONG", "0.0789", "0.0699", ("0.08", "0.085", "0.095", "0.12"), ("0.2", "0.1", "0.5", "0.2"), [("TP1", "0.08"), ("SL", "0.0699")], "-8.85", "-0.78"),
    ("2Z", "LONG", "0.128", "0.1245", ("0.137",), ("1",), [("SL", "0.1245")], "-2.73", "-1.00"),
    ("LSK", "LONG", "0.21", "0.195", ("0.22", "0.24", "0.25", "0.26", "0.283"), ("0.2",) * 5, [("TP1", "0.22"), ("SL", "0.195")], "-4.76", "-0.67"),
    ("BTC90000", "SHORT", "90000", "93000", ("89800", "88000", "87000", "77000"), ("0.2", "0.1", "0.2", "0.5"), [("TP1", "89800"), ("SL", "93000")], "-2.62", "-0.79"),
    ("BTC90500", "SHORT", "90500", "95000", ("89800", "88000", "87000", "77000"), ("0.2", "0.1", "0.2", "0.5"), [("TP1", "89800"), ("TP2", "88000"), ("TP3", "87000"), ("SL", "95000")], "-1.28", "-0.26"),
]

@pytest.mark.parametrize("name,side,entry,stop,tps,shares,touches,pnl,r", CASES)
def test_golden(name, side, entry, stop, tps, shares, touches, pnl, r):
    lv = Levels(side, D(entry), D(stop), tuple(D(t) for t in tps), tuple(D(s) for s in shares))
    out = measure(lv, _ev(*touches))
    assert abs(D(out["pnl_pct"]) - D(pnl)) < D("0.011"), (name, out["pnl_pct"])
    assert abs(D(out["r_multiple"]) - D(r)) < D("0.011"), (name, out["r_multiple"])
