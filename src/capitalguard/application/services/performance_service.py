import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, Optional
from sqlalchemy.orm import Session
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
from capitalguard.domain.result_contract import aggregation_contract
log = logging.getLogger(__name__)
class PerformanceService:
    def __init__(self, repo_class: type[PerformanceRepository]): self.repo_class = repo_class
    def get_trader_performance_report(self, session: Session, user_id: int, watched_channel_id: Optional[int] = None) -> Dict[str, Any]:
        repo = self.repo_class(session); summary = repo.get_activated_portfolio_summary(user_id, watched_channel_id=watched_channel_id)
        if summary.get("error"):
            log.error(f"Failed to get performance report for user {user_id}: {summary.get('error')}"); return {"error": "Failed to calculate performance data."}
        total_trades = summary.get("total_trades", 0); winning_trades = summary.get("winning_trades", 0)
        # PR A: real counted outcomes from the repository; breakeven is its own outcome, never folded into the losses.
        losing_trades = int(summary.get("losing_trades") or 0); breakeven_trades = int(summary.get("breakeven_trades") or 0)
        aggregate_score = summary.get("aggregate_score", Decimal("0")); total_profit = summary.get("total_profit", Decimal("0")); total_loss = summary.get("total_loss", Decimal("0"))
        win_rate = (Decimal(winning_trades) / Decimal(total_trades) * 100) if total_trades > 0 else Decimal("0")
        profit_factor = Decimal("0")
        if total_profit > 0: profit_factor = Decimal("inf") if total_loss == 0 else total_profit / abs(total_loss)
        avg_trade_return = (aggregate_score / Decimal(total_trades)) if total_trades > 0 else Decimal("0")
        return {
            "total_trades": total_trades,
            "winning_trades": winning_trades,
            "losing_trades": losing_trades,
            "breakeven_trades": breakeven_trades,
            "unavailable_trades": int(summary.get("unavailable_trades") or 0),
            "result_contract": aggregation_contract(
                scope="PERSONAL_CLOSED_ACTIVATED_BY_CHANNEL" if watched_channel_id is not None else "PERSONAL_CLOSED_ACTIVATED",
                total=total_trades, winning=winning_trades,
                losing=losing_trades, breakeven=breakeven_trades, aggregate=aggregate_score,
                weighted=summary.get("weighted_trades"), legacy=summary.get("legacy_trades"),
                incomplete=summary.get("incomplete_trades"),
                unavailable={"NO_RESULT": int(summary.get("unavailable_trades") or 0)}),
            "basis_groups": [
                {"basis": basis, "count": int(summary.get(count) or 0),
                 "sum": f"{value.quantize(Decimal('0.01'), ROUND_HALF_UP)}%" if (value := summary.get(amount)) is not None else None}
                for basis, count, amount in (("WEIGHTED_EXITS", "weighted_trades", "weighted_sum"),
                                             ("LEGACY_LAST_EXIT", "legacy_trades", "legacy_sum"),
                                             ("EXITS_INCOMPLETE", "incomplete_trades", "incomplete_sum"))
                if summary.get(count)
            ],
            "closed_window": {
                "first": summary.get("first_closed_at").isoformat() if summary.get("first_closed_at") else None,
                "last": summary.get("last_closed_at").isoformat() if summary.get("last_closed_at") else None,
                "dated": int(summary.get("dated_trades") or 0),
            },
            "aggregate_score": f"{aggregate_score.quantize(Decimal('0.01'), ROUND_HALF_UP)}%",
            "win_rate_pct": f"{win_rate.quantize(Decimal('0.01'), ROUND_HALF_UP)}%",
            "profit_factor": f"{profit_factor.quantize(Decimal('0.01'), ROUND_HALF_UP)}" if profit_factor != Decimal("inf") else "Infinite",
            "avg_trade_return_pct": f"{avg_trade_return.quantize(Decimal('0.01'), ROUND_HALF_UP)}%",
            "weighted_trades": int(summary.get("weighted_trades") or 0),
            "legacy_trades": int(summary.get("legacy_trades") or 0),
            "incomplete_trades": int(summary.get("incomplete_trades") or 0),
            "data_source": "Activated Trade Price-Return Aggregate; not portfolio/capital return",
        }
    def get_trader_funnel_metrics(self, session: Session, user_id: int) -> Dict[str, Any]:
        metrics = self.repo_class(session).get_trader_funnel_metrics(user_id)
        if metrics.get("error"): return {"error": "Failed to calculate funnel metrics."}
        total = metrics["total_logged"]; activated = metrics["activated"]; closed = metrics["closed_activated"]
        return {**metrics, "watchlist_to_activated_rate_pct": round((activated / total) * 100, 2) if total else 0.0, "activated_to_closed_rate_pct": round((closed / activated) * 100, 2) if activated else 0.0, "data_source": "UserTrade lifecycle; performance uses additive aggregate score, not portfolio return"}
