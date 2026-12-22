import logging
from typing import List, Dict, Any, Optional
from decimal import Decimal
from datetime import timezone
from sqlalchemy.orm import Session
from sqlalchemy import select, func, case, and_, or_
from capitalguard.infrastructure.db.models import Recommendation, UserTrade, UserTradeEvent, UserTradeStatusEnum
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection
log = logging.getLogger(__name__)
def personal_performance_population(user_id: int):
    """Trader population shared by complete ledger rows, funnel and settled performance.

    A linked recommendation supplies only an eligibility exclusion, never the trade's result.
    The source shadow flag and persisted native-paper revision remain authoritative regardless
    of rollout flags or whether the personal copy has its own marker. Ordinary direct and linked rows stay.
    """
    return and_(
        UserTrade.user_id == user_id,
        UserTrade.is_personal,
        scalar_user_trade_projection(),
        ~UserTrade.source_recommendation.has(or_(
            Recommendation.is_shadow.is_(True),
            Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX),
        )),
    )


class PerformanceRepository:
    """Repository for activated-trade performance data.

    `aggregate_score` is the additive sum of trade-level unleveraged price-return
    percentages. It is deliberately not a portfolio/capital return.
    """
    def __init__(self, session: Session): self.session = session
    def get_closed_activated_trades_for_user(self, user_id: int) -> List[UserTrade]:
        try:
            stmt = select(UserTrade).where(personal_performance_population(user_id), UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None))
            return self.session.execute(stmt).scalars().all()
        except Exception as e:
            log.error(f"Error fetching performance data for user {user_id} ({type(e).__name__})"); return []
    def get_trader_funnel_metrics(self, user_id: int) -> Dict[str, int]:
        try:
            def count_where(*conditions) -> int:
                stmt = select(func.count(UserTrade.id)).where(personal_performance_population(user_id), *conditions)
                return int(self.session.execute(stmt).scalar_one() or 0)
            total_logged = count_where(); direct_logged = count_where(UserTrade.source_type == "DIRECT_INPUT"); activated = count_where(UserTrade.activated_at.isnot(None)); closed_activated = count_where(UserTrade.status == UserTradeStatusEnum.CLOSED, UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None))
            return {"total_logged": total_logged, "direct_input_logged": direct_logged, "forward_logged": max(total_logged - direct_logged, 0), "activated": activated, "closed_activated": closed_activated}
        except Exception as e:
            log.error(f"Error calculating funnel metrics for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
    def get_activated_portfolio_summary(self, user_id: int, watched_channel_id: Optional[int] = None, *,
                                        closed_record_ids: Optional[list[int]] = None) -> Dict[str, Any]:
        """The one owner of the closed-activated performance selection (CLOSED, activated, priced, personal) and of
        its cumulative sum and basis split. Shadow and native-paper links are outside this population.
        watched_channel_id scopes the SAME selection to one watched channel
        («محافظ القنوات»). An archive window can narrow it by server-selected IDs; ownership
        and eligibility remain here, including when that window is empty."""
        try:
            channel_conditions = () if watched_channel_id is None else (UserTrade.watched_channel_id == watched_channel_id,)
            window_conditions = () if closed_record_ids is None else (UserTrade.id.in_(closed_record_ids),)
            # F-19: EXITS_INCOMPLETE rows are outside the aggregate and denominator,
            # disclosed separately below with their labeled last-exit sum.
            cte = select(UserTrade.pnl_percentage, UserTrade.pnl_basis, UserTrade.closed_at).where(
                personal_performance_population(user_id), UserTrade.status == UserTradeStatusEnum.CLOSED,
                UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.isnot(None),
                or_(UserTrade.pnl_basis.is_(None), UserTrade.pnl_basis != "EXITS_INCOMPLETE"),
                *channel_conditions, *window_conditions,
            ).cte("activated_closed_trades")
            stmt = select(
                func.count(cte.c.pnl_percentage).label("total_trades"),
                func.sum(case((cte.c.pnl_percentage > 0, 1), else_=0)).label("winning_trades"),
                # PR A: breakeven (a measured 0) is its own outcome, never folded into the losses.
                func.sum(case((cte.c.pnl_percentage < 0, 1), else_=0)).label("losing_trades"),
                func.sum(case((cte.c.pnl_percentage == 0, 1), else_=0)).label("breakeven_trades"),
                func.sum(cte.c.pnl_percentage).label("aggregate_score"),
                func.sum(case((cte.c.pnl_percentage > 0, cte.c.pnl_percentage), else_=0)).label("total_profit"),
                func.sum(case((cte.c.pnl_percentage < 0, cte.c.pnl_percentage), else_=0)).label("total_loss"),
                # D2 option A: the aggregate mixes bases, so the mix is reported next to it, never hidden.
                func.sum(case((cte.c.pnl_basis == "WEIGHTED_EXITS", 1), else_=0)).label("weighted_trades"),
                func.sum(case((cte.c.pnl_basis.is_(None), 1), else_=0)).label("legacy_trades"),
                func.sum(case((cte.c.pnl_basis == "EXITS_INCOMPLETE", 1), else_=0)).label("incomplete_trades"),
                func.sum(case((cte.c.pnl_basis == "WEIGHTED_EXITS", cte.c.pnl_percentage))).label("weighted_sum"),
                func.sum(case((cte.c.pnl_basis.is_(None), cte.c.pnl_percentage))).label("legacy_sum"),
                func.sum(case((cte.c.pnl_basis == "EXITS_INCOMPLETE", cte.c.pnl_percentage))).label("incomplete_sum"),
                func.min(cte.c.closed_at).label("first_closed_at"), func.max(cte.c.closed_at).label("last_closed_at"),
                func.count(cte.c.closed_at).label("dated_trades"),
            ).select_from(cte)
            result = self.session.execute(stmt).first()
            # PR A follow-up: closed-activated rows without a stored result are excluded from every
            # denominator and counted separately, with the same channel scoping as the selection.
            unavailable_query = select(func.count(UserTrade.id)).where(
                personal_performance_population(user_id), UserTrade.status == UserTradeStatusEnum.CLOSED,
                UserTrade.activated_at.isnot(None), UserTrade.pnl_percentage.is_(None), *channel_conditions, *window_conditions,
            )
            unavailable = int(self.session.execute(unavailable_query).scalar_one() or 0)
            incomplete_query = select(func.count(UserTrade.id),
                                      func.sum(UserTrade.last_exit_pnl_percentage)).where(
                personal_performance_population(user_id), UserTrade.status == UserTradeStatusEnum.CLOSED,
                UserTrade.activated_at.isnot(None), UserTrade.pnl_basis == "EXITS_INCOMPLETE",
                *channel_conditions, *window_conditions)
            _inc_count, _inc_last = self.session.execute(incomplete_query).first()
            if result and result.total_trades > 0:
                out = dict(result._mapping); out["unavailable_trades"] = unavailable
                out["incomplete_trades"] = int(_inc_count or 0)
                out["incomplete_sum"] = None  # no weighted sum for incomplete exits
                out["incomplete_last_exit_sum"] = _inc_last
                return out
            return {"total_trades": 0, "winning_trades": 0, "losing_trades": 0, "breakeven_trades": 0, "aggregate_score": Decimal("0"), "total_profit": Decimal("0"), "total_loss": Decimal("0"), "weighted_trades": 0, "legacy_trades": 0, "incomplete_trades": int(_inc_count or 0), "incomplete_last_exit_sum": _inc_last, "unavailable_trades": unavailable}
        except Exception as e:
            log.error(f"Error calculating performance summary for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
    WATCH_EVAL_MIN_SAMPLE = 10
    _WATCH_END_EVENTS = {"WATCH_TARGET_REACHED": "target", "WATCH_STOP_TOUCHED": "stop", "WATCH_EXPIRED": "expired"}
    def get_watched_channel_evaluation(self, user_id: int, watched_channel_id: int) -> Dict[str, Any]:
        """M4.4: one user's own WATCH items from one watched channel, counted by how each ended. A personal read only: it never
        feeds the public reputation and recomputes nothing old. Scope: tracking_kind 'WATCH' rows with this user_id AND this
        watched_channel_id (a row whose watched_channel_id is NULL matches no channel query).
        Each row lands in exactly ONE category, so total == target + stop + expired + open + partial + other:
        a terminal WATCH event decides it (its TYPE, never the CANCELLED status, which does not say why), even if a
        WATCH_REPLAY_PARTIAL event came earlier; else WATCHLIST with a partial event = partial; else WATCHLIST = open;
        anything else (cancelled by another route, no WATCH end event) = other.
        Rates are over the RESOLVED rows (target + stop + expired); below WATCH_EVAL_MIN_SAMPLE resolved rows every rate and
        average is None. Average hours = the terminal event's event_timestamp minus original_published_at (UTC; a naive value is
        UTC), for target and stop only: expired is always about 30 days from the post, so it carries no signal. Rows without a
        post time are counted but not averaged. 'Unfilled' does not apply to a WATCH item (no fill logic): no field."""
        try:
            trades = self.session.execute(select(UserTrade).where(
                UserTrade.user_id == user_id, UserTrade.watched_channel_id == watched_channel_id,
                UserTrade.tracking_kind == "WATCH", scalar_user_trade_projection())).scalars().all()
            ids = [t.id for t in trades]
            events: Dict[int, List[Any]] = {}
            if ids:
                for e in self.session.execute(select(UserTradeEvent).where(UserTradeEvent.user_trade_id.in_(ids))).scalars().all():
                    events.setdefault(e.user_trade_id, []).append(e)
            counts = {"target": 0, "stop": 0, "expired": 0}
            hours: Dict[str, List[float]] = {"target": [], "stop": []}
            open_n = partial = other = 0
            def _utc(d): return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
            for t in trades:
                evs = events.get(t.id, [])
                ends = [e for e in evs if e.event_type in self._WATCH_END_EVENTS]
                if ends:
                    end = ends[0]
                    kind = self._WATCH_END_EVENTS[end.event_type]
                    counts[kind] += 1
                    if kind in hours and t.original_published_at is not None and end.event_timestamp is not None:
                        hours[kind].append((_utc(end.event_timestamp) - _utc(t.original_published_at)).total_seconds() / 3600.0)
                elif t.status == UserTradeStatusEnum.WATCHLIST:
                    if any(e.event_type == "WATCH_REPLAY_PARTIAL" for e in evs):
                        partial += 1
                    else:
                        open_n += 1
                else:
                    other += 1
            resolved = sum(counts.values())
            enough = resolved >= self.WATCH_EVAL_MIN_SAMPLE
            def pct(n): return round(100.0 * n / resolved, 1) if enough else None
            def avg(v): return round(sum(v) / len(v), 2) if enough and v else None
            return {"total": len(trades), "resolved": resolved, "target": counts["target"], "stop": counts["stop"],
                    "expired": counts["expired"], "open": open_n, "partial": partial, "other": other, "sufficient": enough,
                    "min_sample": self.WATCH_EVAL_MIN_SAMPLE, "target_pct": pct(counts["target"]), "stop_pct": pct(counts["stop"]),
                    "expired_pct": pct(counts["expired"]), "avg_hours_to_target": avg(hours["target"]),
                    "avg_hours_to_stop": avg(hours["stop"])}
        except Exception as e:
            log.error(f"Error evaluating watched channel {watched_channel_id} for user {user_id} ({type(e).__name__})"); return {"error": "internal"}
