import logging
from typing import List, Dict, Any
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy import select, func, case
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatusEnum
log = logging.getLogger(__name__)
class PerformanceRepository:
    """Repository for activated-trade performance data.

    `aggregate_score` is the additive sum of trade-level unleveraged price-return
    percentages. It is deliberately not a portfolio/capital return.
    """
    def __init__(self, session: Session): self.session = session
    def get_closed_activated_trades_for_user(self, user_id: int) -> List[UserTrade]:
        try:
            stmt = select(UserTrade).where(UserTrade.user_id == user_id, UserTrade.is_personal, UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None))
            return self.session.execute(stmt).scalars().all()
        except Exception as e:
            log.error(f"Error fetching performance data for user {user_id} ({type(e).__name__})"); return []
    def get_trader_funnel_metrics(self, user_id: int) -> Dict[str, int]:
        try:
            def count_where(*conditions) -> int:
                stmt = select(func.count(UserTrade.id)).where(UserTrade.user_id == user_id, UserTrade.is_personal, *conditions)
                return int(self.session.execute(stmt).scalar_one() or 0)
            total_logged = count_where(); direct_logged = count_where(UserTrade.source_type == "DIRECT_INPUT"); activated = count_where(UserTrade.activated_at.isnot(None)); closed_activated = count_where(UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None))
            return {"total_logged": total_logged, "direct_input_logged": direct_logged, "forward_logged": max(total_logged - direct_logged, 0), "activated": activated, "closed_activated": closed_activated}
        except Exception as e:
            log.error(f"Error calculating funnel metrics for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
    def get_activated_portfolio_summary(self, user_id: int) -> Dict[str, Any]:
        try:
            cte = select(UserTrade.pnl_percentage, UserTrade.pnl_basis).where(UserTrade.user_id == user_id, UserTrade.is_personal, UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None)).cte("activated_closed_trades")
            stmt = select(
                func.count(cte.c.pnl_percentage).label("total_trades"),
                func.sum(case((cte.c.pnl_percentage > 0, 1), else_=0)).label("winning_trades"),
                func.sum(cte.c.pnl_percentage).label("aggregate_score"),
                func.sum(case((cte.c.pnl_percentage > 0, cte.c.pnl_percentage), else_=0)).label("total_profit"),
                func.sum(case((cte.c.pnl_percentage < 0, cte.c.pnl_percentage), else_=0)).label("total_loss"),
                # D2 option A: the aggregate mixes bases, so the mix is reported next to it, never hidden.
                func.sum(case((cte.c.pnl_basis == "WEIGHTED_EXITS", 1), else_=0)).label("weighted_trades"),
                func.sum(case((cte.c.pnl_basis.is_(None), 1), else_=0)).label("legacy_trades"),
                func.sum(case((cte.c.pnl_basis == "EXITS_INCOMPLETE", 1), else_=0)).label("incomplete_trades"),
            ).select_from(cte)
            result = self.session.execute(stmt).first()
            if result and result.total_trades > 0: return dict(result._mapping)
            return {"total_trades": 0, "winning_trades": 0, "aggregate_score": Decimal("0"), "total_profit": Decimal("0"), "total_loss": Decimal("0"), "weighted_trades": 0, "legacy_trades": 0, "incomplete_trades": 0}
        except Exception as e:
            log.error(f"Error calculating performance summary for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
    WATCH_EVAL_MIN_SAMPLE = 10
    _WATCH_END_EVENTS = {"WATCH_TARGET_REACHED": "target", "WATCH_STOP_TOUCHED": "stop", "WATCH_EXPIRED": "expired"}
    def get_watched_channel_evaluation(self, user_id: int, watched_channel_id: int) -> Dict[str, Any]:
        """M4.4: one user's own WATCH items from one watched channel, counted by how each ended. A personal read only: it never
        feeds the public reputation and recomputes nothing old. Rates are over the RESOLVED items (target + stop + expired);
        below WATCH_EVAL_MIN_SAMPLE resolved items every rate and average is None (no number from a thin sample). Items with a
        WATCH_REPLAY_PARTIAL event are counted apart and kept out of the rates (their end may not be the first touch).
        'Unfilled' does not apply to a WATCH item (no fill logic), so it has no field."""
        try:
            trades = self.session.execute(select(UserTrade).where(
                UserTrade.user_id == user_id, UserTrade.watched_channel_id == watched_channel_id,
                UserTrade.tracking_kind == "WATCH")).scalars().all()
            ids = [t.id for t in trades]
            events: Dict[int, List[Any]] = {}
            if ids:
                for e in self.session.execute(select(UserTradeEvent).where(UserTradeEvent.user_trade_id.in_(ids))).scalars().all():
                    events.setdefault(e.user_trade_id, []).append(e)
            counts = {"target": 0, "stop": 0, "expired": 0}
            hours: Dict[str, List[float]] = {"target": [], "stop": []}
            open_n = partial = 0
            for t in trades:
                evs = events.get(t.id, [])
                if any(e.event_type == "WATCH_REPLAY_PARTIAL" for e in evs):
                    partial += 1
                    continue
                if t.status == UserTradeStatusEnum.WATCHLIST:
                    open_n += 1
                    continue
                ended = [self._WATCH_END_EVENTS[e.event_type] for e in evs if e.event_type in self._WATCH_END_EVENTS]
                if not ended:
                    continue  # ended by some other route: not a WATCH verdict, counted nowhere
                kind = ended[0]
                counts[kind] += 1
                if kind in hours and t.original_published_at is not None and t.closed_at is not None:
                    hours[kind].append((t.closed_at - t.original_published_at).total_seconds() / 3600.0)
            resolved = sum(counts.values())
            enough = resolved >= self.WATCH_EVAL_MIN_SAMPLE
            def pct(n): return round(100.0 * n / resolved, 1) if enough else None
            def avg(v): return round(sum(v) / len(v), 2) if enough and v else None
            return {"total": len(trades), "resolved": resolved, "target": counts["target"], "stop": counts["stop"],
                    "expired": counts["expired"], "open": open_n, "partial": partial, "sufficient": enough,
                    "min_sample": self.WATCH_EVAL_MIN_SAMPLE, "target_pct": pct(counts["target"]), "stop_pct": pct(counts["stop"]),
                    "expired_pct": pct(counts["expired"]), "avg_hours_to_target": avg(hours["target"]),
                    "avg_hours_to_stop": avg(hours["stop"])}
        except Exception as e:
            log.error(f"Error evaluating watched channel {watched_channel_id} for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
