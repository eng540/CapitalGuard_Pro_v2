from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from capitalguard.infrastructure.db.models import HistoricalMarketEvidence, HistoricalSignal, HistoricalSignalAttribution, HistoricalSignalEvent, HistoricalSignalEvidence

from .historical_signal_query_service import outside_own_system_publication, outside_public_channel_preview


@dataclass(frozen=True)
class HistoricalReputationSummary:
    analyst_id: int | None
    channel_id: int | None
    total_signals: int
    verified_signals: int
    rank_eligible_signals: int
    excluded_signals: int
    verified_replay_events: int
    confidence_weighted_sample: Decimal
    winning_signals: int = 0
    losing_signals: int = 0
    unfilled_signals: int = 0
    pnl_sum_percent: Decimal = Decimal("0")
    win_rate_percent: Decimal = Decimal("0")
    # Measurement only: signals whose evidence carries a descriptive source difference.
    # Performance accounting never reads this; it exists so divergences are measured.
    descriptive_divergence_signals: int = 0


@dataclass(frozen=True)
class HistoricalTrustQualityReport:
    analyst_id: int | None
    channel_id: int | None
    total_signals: int
    verified_signals: int
    rank_eligible_signals: int
    excluded_signals: int
    unfilled_signals: int
    verified_replay_events: int
    market_evidence_artifacts: int
    replay_coverage_percent: Decimal
    reviewed_attributions: int
    pending_attributions: int
    confidence_weighted_sample: Decimal
    descriptive_divergence_signals: int = 0   # ق-10/ق-11: the measured divergence, surfaced read-only


class HistoricalReputationService:
    """Read-only summary; it never writes to live AnalystStats."""

    @staticmethod
    def _pnl_percent(signal: HistoricalSignal, events: list[HistoricalSignalEvent]) -> Decimal:
        entry = Decimal(str(signal.entry)) if signal.entry is not None else None
        # A gap fill happens at the candle open, not at the planned entry: the real fill price is the ACTIVATED event's.
        fill = next((Decimal(str(e.price)) for e in sorted(events, key=lambda item: item.event_timestamp) if e.event_type == "ACTIVATED" and e.price is not None), None)
        if fill is not None and fill > 0:
            entry = fill
        if entry is None or entry <= 0:
            return Decimal("0")
        side = str(signal.side or "").upper()
        targets = signal.targets if isinstance(signal.targets, list) else []
        pnl = Decimal("0")
        closed_percent = Decimal("0")
        for event in sorted(events, key=lambda item: item.event_timestamp):
            if event.event_type.startswith("TP") and event.price is not None:
                index = int(event.event_type[2:]) - 1
                close_percent = Decimal("0")
                if 0 <= index < len(targets) and isinstance(targets[index], dict):
                    close_percent = Decimal(str(targets[index].get("close_percent") or 0))
                if close_percent <= 0 and index == len(targets) - 1:
                    close_percent = Decimal("100") - closed_percent
                move = (Decimal(str(event.price)) - entry) / entry
                if side == "SHORT":
                    move = -move
                pnl += move * close_percent
                closed_percent += close_percent
            elif event.event_type == "SL" and event.price is not None:
                remaining = max(Decimal("0"), Decimal("100") - closed_percent)
                move = (Decimal(str(event.price)) - entry) / entry
                if side == "SHORT":
                    move = -move
                pnl += move * remaining
        return (pnl).quantize(Decimal("0.0001"))

    @classmethod
    def summarize(
        cls,
        session: Session,
        *,
        analyst_id: int | None = None,
        channel_id: int | None = None,
    ) -> HistoricalReputationSummary:
        statement = select(HistoricalSignal).where(outside_public_channel_preview(), outside_own_system_publication())
        if analyst_id is not None:
            statement = statement.where(HistoricalSignal.analyst_id == analyst_id)
        if channel_id is not None:
            statement = statement.where(HistoricalSignal.channel_id == channel_id)
        signals = list(session.execute(statement).scalars().all())
        verified_tiers = {"VERIFIED_LIVE", "VERIFIED_HISTORY", "RECONSTRUCTED"}
        verified = [signal for signal in signals if signal.trust_tier in verified_tiers]
        eligible = [
            signal for signal in signals
            if signal.eligible_for_ranking and signal.trust_tier in verified_tiers
        ]
        weighted = sum(
            (Decimal(str(signal.confidence_score or 0)) for signal in eligible),
            Decimal("0"),
        )
        verified_events = session.execute(
            select(HistoricalSignalEvent).where(
                HistoricalSignalEvent.signal_id.in_([signal.id for signal in signals]),
                HistoricalSignalEvent.replay_status == "VERIFIED",
            )
        ).scalars().all() if signals else []
        # B19: a fill whose replay is UNVERIFIED (a candle gap came first) is still a fill. Such a signal is not
        # "unfilled", and it contributes to no win/loss/PnL count (those use VERIFIED events only).
        activated_any = {
            row for row in session.execute(
                select(HistoricalSignalEvent.signal_id).where(
                    HistoricalSignalEvent.signal_id.in_([signal.id for signal in signals]),
                    HistoricalSignalEvent.event_type == "ACTIVATED",
                )
            ).scalars().all()
        } if signals else set()
        events_by_signal: dict[int, list[HistoricalSignalEvent]] = {signal.id: [] for signal in signals}
        for event in verified_events:
            events_by_signal.setdefault(event.signal_id, []).append(event)
        winning = 0
        losing = 0
        unfilled = 0
        pnl_sum = Decimal("0")
        terminal_count = 0
        for signal in signals:
            events = events_by_signal.get(signal.id, [])
            event_types = {event.event_type for event in events}
            if "ACTIVATED" not in event_types:
                if signal.id not in activated_any:
                    unfilled += 1
                continue
            if "SL" in event_types:
                losing += 1
                terminal_count += 1
                pnl_sum += cls._pnl_percent(signal, events)
                continue
            target_count = len(signal.targets) if isinstance(signal.targets, list) else 0
            hit_target_count = len({event.event_type for event in events if event.event_type.startswith("TP")})
            if target_count and hit_target_count >= target_count:
                winning += 1
                terminal_count += 1
                pnl_sum += cls._pnl_percent(signal, events)
        win_rate = (Decimal(winning) / Decimal(terminal_count) * Decimal("100")) if terminal_count else Decimal("0")
        # Divergence measurement (ق-10/ق-11): count signals whose evidence metadata carries a
        # descriptive source difference. Counts only; never enters win/loss/PnL above.
        divergence = 0
        signals_per_evidence = Counter(signal.evidence_id for signal in signals if signal.evidence_id)
        if signals_per_evidence:
            for row in session.execute(
                    select(HistoricalSignalEvidence).where(HistoricalSignalEvidence.id.in_(list(signals_per_evidence)))).scalars().all():
                metadata = row.metadata_json or {}
                if ((metadata.get("financial_outcome") or {}).get("status") == "MISMATCH"
                        or (metadata.get("timeline_reconciliation") or {}).get("is_consistent") is False):
                    divergence += signals_per_evidence[row.id]
        return HistoricalReputationSummary(
            analyst_id=analyst_id,
            channel_id=channel_id,
            total_signals=len(signals),
            verified_signals=len(verified),
            rank_eligible_signals=len(eligible),
            excluded_signals=len(signals) - len(eligible),
            verified_replay_events=len(verified_events),
            confidence_weighted_sample=weighted,
            winning_signals=winning,
            losing_signals=losing,
            unfilled_signals=unfilled,
            pnl_sum_percent=pnl_sum.quantize(Decimal("0.0001")),
            win_rate_percent=win_rate.quantize(Decimal("0.0001")),
            descriptive_divergence_signals=divergence,
        )

    @classmethod
    def quality_report(
        cls,
        session: Session,
        *,
        analyst_id: int | None = None,
        channel_id: int | None = None,
    ) -> HistoricalTrustQualityReport:
        summary = cls.summarize(session, analyst_id=analyst_id, channel_id=channel_id)
        statement = select(HistoricalSignal.id).where(outside_public_channel_preview(), outside_own_system_publication())
        if analyst_id is not None:
            statement = statement.where(HistoricalSignal.analyst_id == analyst_id)
        if channel_id is not None:
            statement = statement.where(HistoricalSignal.channel_id == channel_id)
        # This report needs counts, not artifact payloads or per-row ORM objects.
        # Keep the scope and denominator in one statement, without a large IN list.
        scoped = statement.cte("quality_signal_scope")
        scope_count = select(func.count()).select_from(scoped).scalar_subquery()
        reviewed_count = select(func.count()).select_from(HistoricalSignalAttribution).join(
            scoped, HistoricalSignalAttribution.signal_id == scoped.c.id,
        ).where(
            HistoricalSignalAttribution.status == "VERIFIED",
            HistoricalSignalAttribution.reviewed_by_user_id.is_not(None),
            HistoricalSignalAttribution.reviewed_at.is_not(None),
            HistoricalSignalAttribution.proof_type != "",
            HistoricalSignalAttribution.proof_ref != "",
        ).scalar_subquery()
        pending_count = select(func.count()).select_from(HistoricalSignalAttribution).join(
            scoped, HistoricalSignalAttribution.signal_id == scoped.c.id,
        ).where(HistoricalSignalAttribution.status.in_(("PROPOSED", "PENDING_REVIEW"))).scalar_subquery()
        artifact_count, covered_signals, signal_count, reviewed, pending = session.execute(
            select(
                func.count(HistoricalMarketEvidence.id),
                func.count(HistoricalMarketEvidence.signal_id.distinct()),
                scope_count, reviewed_count, pending_count,
            ).select_from(HistoricalMarketEvidence).join(scoped, HistoricalMarketEvidence.signal_id == scoped.c.id)
        ).one()
        coverage = (Decimal(covered_signals) / Decimal(signal_count) * Decimal("100")).quantize(Decimal("0.0001")) if signal_count else Decimal("0")
        return HistoricalTrustQualityReport(
            analyst_id=analyst_id,
            channel_id=channel_id,
            total_signals=summary.total_signals,
            verified_signals=summary.verified_signals,
            rank_eligible_signals=summary.rank_eligible_signals,
            excluded_signals=summary.excluded_signals,
            unfilled_signals=summary.unfilled_signals,
            verified_replay_events=summary.verified_replay_events,
            market_evidence_artifacts=artifact_count,
            replay_coverage_percent=coverage,
            reviewed_attributions=reviewed,
            pending_attributions=pending,
            confidence_weighted_sample=summary.confidence_weighted_sample,
            descriptive_divergence_signals=summary.descriptive_divergence_signals,
        )
