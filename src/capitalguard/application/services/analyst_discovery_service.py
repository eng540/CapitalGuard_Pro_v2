"""R2 analyst discovery and sample-aware performance calculations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX

from sqlalchemy import select
from sqlalchemy.orm import Session

from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.application.services.position_returns import recorded_recommendation_result
from capitalguard.application.services.summary_contract import (
    MEASURABLE_CLOSED_BUCKETS, measurable_closed_result,
)
from capitalguard.domain.financial_metrics import effective_entry, price_return_pct
from capitalguard.infrastructure.db.models import AnalystProfile, Recommendation, User
from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection


class AnalystDiscoveryService:
    """Read-only discovery service with conservative sample-size handling."""

    def __init__(self, minimum_sample_size: int = 5):
        self.minimum_sample_size = max(1, int(minimum_sample_size))

    @staticmethod
    def _pnl_pct(recommendation: Recommendation) -> Decimal | None:
        native, weighted = recorded_recommendation_result(recommendation)
        if native:
            return weighted
        base = effective_entry(recommendation)
        if recommendation.exit_price is None or base is None:
            return None
        return price_return_pct(base, recommendation.exit_price, recommendation.side)

    def _stats(
        self,
        recommendations: list[Recommendation],
        *,
        window_days: int | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        closed = [
            recommendation
            for recommendation in recommendations
            if recommendation.status == RecommendationStatus.CLOSED
        ]
        # One declared denominator (reviewer item 19): the measurable closed population and
        # values are the summary contract's own - a closed record enters only with recorded
        # activation evidence (ACTIVATED / CREATED_ACTIVE / activated_at) and a measurable
        # result, exactly as /export and the analyst summary count it. The previous
        # CLOSED-plus-result population contradicted that contract on the same records.
        valid = []
        for recommendation in closed:
            bucket, pnl, _basis, _reason = measurable_closed_result(recommendation)
            if bucket in MEASURABLE_CLOSED_BUCKETS and pnl is not None:
                valid.append((recommendation, pnl))
        pnls = [pnl for _, pnl in valid]
        sample_size = len(pnls)
        winning = sum(1 for pnl in pnls if pnl > 0)
        total_pnl = sum(pnls, Decimal("0"))
        total_profit = sum((pnl for pnl in pnls if pnl > 0), Decimal("0"))
        total_loss = sum((pnl for pnl in pnls if pnl < 0), Decimal("0"))
        profit_factor = (total_profit / abs(total_loss)) if total_loss < 0 else (Decimal("Infinity") if total_profit > 0 else Decimal("0"))

        cumulative = Decimal("0")
        peak = Decimal("0")
        max_drawdown = Decimal("0")
        for _, pnl in sorted(valid, key=lambda pair: (pair[0].closed_at or pair[0].created_at, pair[0].id)):
            cumulative += pnl
            peak = max(peak, cumulative)
            max_drawdown = max(max_drawdown, peak - cumulative)

        active = [
            recommendation
            for recommendation in recommendations
            if recommendation.status in {RecommendationStatus.PENDING, RecommendationStatus.ACTIVE}
            and not recommendation.is_shadow
        ]
        activated = [
            recommendation
            for recommendation in active
            if recommendation.status == RecommendationStatus.ACTIVE
        ]
        risk_exposure_pct = Decimal("0")
        for recommendation in activated:
            entry = Decimal(str(effective_entry(recommendation) or 0))
            stop_loss = Decimal(str(recommendation.stop_loss or 0))
            if entry > 0:
                risk_exposure_pct += abs(entry - stop_loss) / entry * Decimal("100")

        freshness_source = [
            timestamp
            for recommendation, _ in valid
            for timestamp in (recommendation.closed_at, recommendation.created_at)
            if timestamp is not None
        ]
        latest_data_at = max(freshness_source) if freshness_source else None
        effective_as_of = as_of or datetime.now(timezone.utc)
        if latest_data_at is not None and latest_data_at.tzinfo is None:
            latest_data_at = latest_data_at.replace(tzinfo=timezone.utc)
        freshness_days = None
        if latest_data_at is not None:
            freshness_days = max(
                Decimal("0"),
                Decimal(str((effective_as_of - latest_data_at).total_seconds())) / Decimal("86400"),
            )

        assets = sorted({recommendation.asset for recommendation in active})
        activation_to_target_minutes: list[Decimal] = []
        reversed_before_entry = 0
        pair_pnl: dict[str, Decimal] = {}
        for recommendation, pnl in valid:
            pair_pnl[recommendation.asset] = pair_pnl.get(recommendation.asset, Decimal("0")) + pnl
            events = sorted(getattr(recommendation, "events", []) or [], key=lambda event: event.event_timestamp)
            activation = recommendation.activated_at or next((event.event_timestamp for event in events if event.event_type == "ACTIVATED"), None)
            first_target = next((event.event_timestamp for event in events if (lambda name: name.startswith("TP") and (name.endswith("HIT") or name[2:].isascii() and name[2:].isdigit()))(str(event.event_type).upper())), None)
            if activation is not None and first_target is not None:
                activation_to_target_minutes.append(Decimal(str((first_target - activation).total_seconds())) / Decimal("60"))
        # Terminations before activation (INVALIDATED, REVERSED_BEFORE_ENTRY). PENDING_CANCELLED is a
        # voluntary withdrawal, not a market reversal, so it is deliberately excluded here.
        for recommendation in closed:
            if any(
                str(event.event_type).upper() in {"INVALIDATED", "REVERSED_BEFORE_ENTRY"}
                for event in (getattr(recommendation, "events", []) or [])
            ):
                reversed_before_entry += 1
        signal_health = {
            "avg_minutes_to_first_target": (sum(activation_to_target_minutes, Decimal("0")) / Decimal(len(activation_to_target_minutes))) if activation_to_target_minutes else None,
            "target_observation_count": len(activation_to_target_minutes),
            "reversed_before_entry_count": reversed_before_entry,
            "most_profitable_pairs": sorted(({"asset": asset, "pnl_pct": pnl} for asset, pnl in pair_pnl.items()), key=lambda item: item["pnl_pct"], reverse=True)[:5],
        }
        return {
            "sample_size": sample_size,
            "win_rate_pct": (Decimal(winning) / Decimal(sample_size) * Decimal("100")) if sample_size else Decimal("0"),
            "total_pnl_pct": total_pnl,
            "profit_factor": profit_factor,
            "max_drawdown_pct": max_drawdown,
            "active_recommendations": len(active),
            "activated_recommendations": len(activated),
            "active_assets": assets,
            # Kept for compatibility; consumers should prefer risk_exposure_pct.
            "exposure_proxy": len(active),
            "risk_exposure_pct": risk_exposure_pct,
            "window_days": window_days,
            "as_of": effective_as_of,
            "latest_data_at": latest_data_at,
            "freshness_days": freshness_days,
            "eligible_for_ranking": sample_size >= self.minimum_sample_size,
            "minimum_sample_size": self.minimum_sample_size,
            "signal_health": signal_health,
            "as_of": effective_as_of,
        }

    def _recommendations_for(
        self,
        session: Session,
        analyst_id: int,
        *,
        window_days: int | None = None,
        as_of: datetime | None = None,
    ) -> list[Recommendation]:
        query = (
            select(Recommendation)
            .where(
                Recommendation.analyst_id == analyst_id,
                Recommendation.is_shadow.is_(False),
                scalar_recommendation_projection(),
                (Recommendation.native_acceptance_revision.is_(None)
                 | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
            )
            .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
        )
        if window_days:
            effective_as_of = as_of or datetime.now(timezone.utc)
            query = query.where(
                Recommendation.created_at >= effective_as_of - timedelta(days=max(1, int(window_days)))
            )
        return session.execute(query).scalars().all()

    def get_analyst(
        self,
        session: Session,
        analyst_id: int,
        *,
        window_days: int | None = None,
        as_of: datetime | None = None,
    ) -> dict[str, Any] | None:
        row = session.execute(
            select(User, AnalystProfile)
            .outerjoin(AnalystProfile, AnalystProfile.user_id == User.id)
            .where(User.id == analyst_id, User.user_type == UserType.ANALYST)
        ).first()
        if row is None:
            return None
        user, profile = row
        stats = self._stats(
            self._recommendations_for(session, analyst_id, window_days=window_days, as_of=as_of),
            window_days=window_days,
            as_of=as_of,
        )
        return {
            "analyst_id": user.id,
            "analyst_code": user.analyst_code,
            "public_ref": user.public_ref,
            "public_name": (profile.public_name if profile else None) or user.first_name or user.username or user.analyst_code,
            "bio": profile.bio if profile else None,
            "specialty_market": profile.specialty_market if profile else None,
            "strategy_style": profile.strategy_style if profile else None,
            "is_public": bool(profile and profile.is_public),
            **stats,
        }

    def find_analysts(
        self,
        session: Session,
        search: str | None = None,
        include_ineligible: bool = False,
        limit: int = 20,
        window_days: int | None = None,
    ) -> list[dict[str, Any]]:
        query = (
            select(User.id)
            .outerjoin(AnalystProfile, AnalystProfile.user_id == User.id)
            .where(User.user_type == UserType.ANALYST)
            .where((AnalystProfile.is_public.is_(True)) | (AnalystProfile.id.is_(None)))
            .order_by(User.id.asc())
        )
        candidate_ids = [row[0] for row in session.execute(query).all()]
        results = []
        needle = search.strip().lower() if search else None
        for analyst_id in candidate_ids:
            record = self.get_analyst(session, analyst_id, window_days=window_days)
            if record is None:
                continue
            haystack = " ".join(
                str(record.get(key) or "")
                for key in (
                    "analyst_code",
                    "public_ref",
                    "public_name",
                    "bio",
                    "specialty_market",
                    "strategy_style",
                )
            ).lower()
            if needle and needle not in haystack:
                continue
            if not include_ineligible and not record["eligible_for_ranking"]:
                continue
            results.append(record)

        results.sort(
            key=lambda item: (
                item["eligible_for_ranking"],
                item["win_rate_pct"],
                item["sample_size"],
                -item["max_drawdown_pct"],
            ),
            reverse=True,
        )
        if limit is None:
            # A caller that ranks by its own contract asks for the uncapped candidate set;
            # the default keeps the legacy cap for every other caller.
            return results
        return results[: max(1, min(int(limit), 50))]
