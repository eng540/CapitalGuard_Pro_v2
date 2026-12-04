"""Pure result views (no DB, no network). Audit 2026-12-04, P1-3 and P1-4.

P1-4: each number carries its basis label and its assumptions; nothing is mixed.
P1-3: the source's declared result and the simulation stay separate; the comparison lists differences only and
never forces one onto the other and never states a cause as fact."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Optional

from capitalguard.application.services.position_returns import price_return_pct, position_result, _d


def margin_view(entry: Any, side: str, exits, leverage: Any, fee_pct_per_side: Any = None, funding_pct: Any = None) -> dict:
    """Separate labelled fields. Fees and funding are applied only when the caller supplies them, and the assumption is echoed.
    fee_pct_per_side: fee as % of notional, charged on entry and on each exit share. funding_pct: total % of notional."""
    res = position_result(entry, side, exits, leverage)
    lev = _d(leverage)
    out = {"basis": res["basis"], "leverage": lev, "price_return_pct": res.get("weighted_price_return_pct"),
           "margin_return_pct_before_costs": res.get("weighted_margin_return_pct"),
           "costs_applied": False, "assumptions": ["price return is unleveraged, volume-weighted by recorded exits"]}
    if res.get("weighted_price_return_pct") is None:
        return out
    fee, fund = _d(fee_pct_per_side), _d(funding_pct)
    if fee is None and fund is None:
        out["assumptions"].append("fees and funding not supplied: margin return is before costs")
        return out
    closed = res.get("closed_pct") or Decimal(0)
    cost_notional = (fee or Decimal(0)) * (Decimal(1) + closed / Decimal(100)) + (fund or Decimal(0))
    out["costs_pct_of_notional"] = cost_notional
    out["price_return_pct_after_costs"] = res["weighted_price_return_pct"] - cost_notional
    if lev and lev > 0:
        out["margin_return_pct_after_costs"] = out["price_return_pct_after_costs"] * lev
    out["costs_applied"] = True
    out["assumptions"].append(f"fee {fee if fee is not None else 0}% of notional per side (entry + each exit share), funding {fund if fund is not None else 0}% total, both supplied by the caller")
    return out


def compare_source_vs_simulation(source: Optional[dict], simulation: Optional[dict], tolerance_pct: Any = "0.1") -> dict:
    """source: {"exit_price","return_pct","closed_by": "MANUAL"|"AUTO"|None}; simulation: same keys. Missing side = not compared.
    Returns both sides unchanged plus the differences found. No cause is asserted."""
    tol = _d(tolerance_pct) or Decimal("0.1")
    if not source or not simulation:
        return {"status": "ONE_SIDE_ONLY", "source": source, "simulation": simulation, "differences": []}
    diffs = []
    s_r, m_r = _d(source.get("return_pct")), _d(simulation.get("return_pct"))
    if s_r is not None and m_r is not None and abs(s_r - m_r) > tol:
        diffs.append({"field": "return_pct", "source": s_r, "simulation": m_r, "delta": m_r - s_r})
    s_p, m_p = _d(source.get("exit_price")), _d(simulation.get("exit_price"))
    if s_p is not None and m_p is not None and s_p != m_p:
        diffs.append({"field": "exit_price", "source": s_p, "simulation": m_p, "delta": m_p - s_p})
    sc, mc = source.get("closed_by"), simulation.get("closed_by")
    if sc and mc and sc != mc:
        diffs.append({"field": "closed_by", "source": sc, "simulation": mc})
    return {"status": "DIFFERENT" if diffs else "MATCH_WITHIN_TOLERANCE", "source": source, "simulation": simulation,
            "differences": diffs, "note": "differences are listed, not explained; the source value is never copied into the simulation or the reverse"}
