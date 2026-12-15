from __future__ import annotations
from dataclasses import dataclass
from datetime import timezone
from typing import List, Tuple, Dict, Any, Union
from decimal import Decimal, InvalidOperation
import logging
from sqlalchemy.orm import Session
from capitalguard.application.services.position_returns import recorded_recommendation_result
from capitalguard.domain.entities import RecommendationStatus
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.db.plan_projection import is_scalar_recommendation_projection
log = logging.getLogger(__name__)
def _to_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
    if isinstance(value, Decimal): return value if value.is_finite() else default
    if value is None: return default
    try:
        d = Decimal(str(value)); return d if d.is_finite() else default
    except (InvalidOperation, TypeError, ValueError): return default
@dataclass
class AnalyticsService:
    repo: RecommendationRepository
    @staticmethod
    def _to_int_user_id(user_id: Union[int, str]) -> int: return int(str(user_id).strip())
    @staticmethod
    def _val(x: Any, attr: str, default: Any = None) -> Any:
        if x is None: return default
        return getattr(x, attr, x)
    @classmethod
    def _closed_result(cls, rec) -> float | None:
        native, stored = recorded_recommendation_result(rec)
        if native:
            return None if stored is None else float(stored)
        if rec.exit_price is None:
            return None
        return float(price_return_pct(_to_decimal(cls._val(effective_entry(rec), 'value', 0)),
                                      _to_decimal(rec.exit_price or 0), cls._val(rec.side, 'value')))

    def _scalar_items(self, session, user_id):
        return [item for item in self.repo.list_all_for_user(session, user_telegram_id=self._to_int_user_id(user_id))
                if is_scalar_recommendation_projection(item)]

    def win_rate_for_user(self, session: Session, user_id: Union[int, str]) -> float:
        items = self._scalar_items(session, user_id)
        results = [pnl for rec in items if rec.status == RecommendationStatus.CLOSED
                   and (pnl := self._closed_result(rec)) is not None]
        return sum(pnl > 0 for pnl in results) * 100.0 / len(results) if results else 0.0

    def pnl_curve_for_user(self, session: Session, user_id: Union[int, str]) -> List[Tuple[str, float]]:
        items = self._scalar_items(session, user_id)
        closed = sorted((rec for rec in items if rec.status == RecommendationStatus.CLOSED and rec.closed_at),
                        key=lambda rec: rec.closed_at if rec.closed_at.utcoffset() is not None
                        else rec.closed_at.replace(tzinfo=timezone.utc))
        curve, cumulative_pnl = [], 0.0
        for rec in closed:
            pnl = self._closed_result(rec)
            if pnl is not None:
                cumulative_pnl += pnl
                curve.append((rec.closed_at.strftime('%Y-%m-%d'), cumulative_pnl))
        return curve

    def performance_summary_for_user(self, session: Session, user_id: Union[int, str]) -> Dict[str, Any]:
        items = self._scalar_items(session, user_id)
        closed = [rec for rec in items if rec.status == RecommendationStatus.CLOSED and rec.exit_price is not None]
        results = [pnl for rec in closed if (pnl := self._closed_result(rec)) is not None]
        open_count = sum(rec.status != RecommendationStatus.CLOSED for rec in items)
        win_rate = sum(pnl > 0 for pnl in results) * 100.0 / len(results) if results else 0.0
        return {'total_recommendations': len(items), 'open_recommendations': open_count,
                'closed_recommendations': len(closed), 'overall_win_rate': f'{win_rate:.2f}%',
                'aggregate_score': f'{sum(results):.2f}%'}
