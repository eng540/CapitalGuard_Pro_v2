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

def test_shares_over_100_refused():
    for bad, status in (((D("50"), D("50")), "CONFLICTING"),  # each share >100%
                        ((D("0.6"), D("0.6")), "OVER_100")):  # sum 120%
        out = _run(bad)
        assert out["pnl_pct"] in (None, "None") and out.get("pnl_note") == "SHARES_INVALID"
        assert out["shares_axis"]["status"] == status


def test_shares_under_100_declared_remainder_runs_the_path():
    # Stage-1 contract (2026-12-22): stated shares under 100% are a declared
    # remainder, never normalized and never refused: TP1 closes its stated
    # 30%, the stop closes the remaining 70% (unhit stated 30% + declared
    # 40% remainder), and the remainder is named on the axis.
    out = _run((D("0.3"), D("0.3")))
    assert out["shares_axis"]["status"] == "PARTIAL_DECLARED"
    assert out["shares_axis"]["unallocated_pct"] == "40"
    assert abs(D(out["pnl_pct"]) - D("0.20")) < D("0.01")
