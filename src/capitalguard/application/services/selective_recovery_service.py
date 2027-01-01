"""Selective-recovery orchestration: capture first, evaluate last.

Sections 4.2/4.4 of the approved final architecture audit.  This is a
new module beside the existing engines; it does not modify
alert_service, checkpoint/lease files, or the old backfill path, and
it contains no evaluation logic of its own: evaluation is delegated
to the existing engine through an injected callable, and only ever on
``VERIFIED_READY`` evidence.

Order of operations is structural, not conventional:

1. ``plan``       -- proof plan per gap (final candles exclude only
                     proven influencer-free periods; aggTrades are
                     requested for ambiguous periods only).
2. ``capture``    -- evidence fetched oldest / nearest retention
                     deadline first across gaps and manifested with
                     fingerprints *before* any evaluation.
3. ``verify``     -- deterministic verification (id continuity,
                     fingerprints, candle finality/coverage).  Failure
                     returns the gap to CAPTURING with named reasons;
                     it never closes as UNPROVABLE.
4. ``evaluate``   -- only from VERIFIED_READY, through the existing
                     engine.  A held/None disposition returns the gap
                     to VERIFIED_READY with a named reason; no result
                     is invented here.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Sequence

from capitalguard.domain.selective_recovery import (
    AbsenceEvidence, AggPrint, Candle, CaptureTask, GapCause, GapState,
    MarketGap, ProofPlan, RecommendationSnapshot, RecoveryError,
    build_proof_plan, order_capture_tasks, order_gaps,
    retention_escalation, verify_agg_sequence, verify_candle_set,
)


# ------------------------------------------------------------ persistence

def gap_to_row(gap: MarketGap, row=None):
    from capitalguard.infrastructure.db.models.market_gap import MarketGapRow
    row = row if row is not None else MarketGapRow()
    row.venue, row.market, row.symbol = gap.venue, gap.market, gap.symbol
    row.cause = gap.cause.value
    row.state = gap.state.value
    row.start_agg_id = gap.start_agg_id
    row.end_agg_id_exclusive = gap.end_agg_id_exclusive
    row.start_time_ms = gap.start_time_ms
    row.end_time_ms_exclusive = gap.end_time_ms_exclusive
    row.retention_deadline_ms = gap.retention_deadline_ms
    row.financial_decisiveness = gap.financial_decisiveness
    row.origin_ids_json = json.dumps(list(gap.origin_ids))
    row.unprovable_reason = (gap.unprovable_reason.value
                             if gap.unprovable_reason else None)
    row.held_reason = gap.held_reason
    row.disposition = gap.disposition
    row.history_json = json.dumps([list(h) for h in gap.history])
    return row


def gap_from_row(row) -> MarketGap:
    from capitalguard.domain.selective_recovery import UnprovableReason
    gap = MarketGap(
        venue=row.venue, market=row.market, symbol=row.symbol,
        cause=GapCause(row.cause), state=GapState(row.state),
        start_agg_id=row.start_agg_id,
        end_agg_id_exclusive=row.end_agg_id_exclusive,
        start_time_ms=row.start_time_ms,
        end_time_ms_exclusive=row.end_time_ms_exclusive,
        retention_deadline_ms=row.retention_deadline_ms,
        financial_decisiveness=row.financial_decisiveness or 0,
        origin_ids=tuple(json.loads(row.origin_ids_json or "[]")),
        gap_id=row.id, held_reason=row.held_reason,
        disposition=row.disposition,
        unprovable_reason=(UnprovableReason(row.unprovable_reason)
                           if row.unprovable_reason else None))
    gap.history = [tuple(h) for h in json.loads(row.history_json or "[]")]
    return gap


class MarketGapRepository:
    """Durable gap store.  Session is injected; no engine is created."""

    def __init__(self, session):
        self.session = session

    def save(self, gap: MarketGap, proof_plan: Optional[ProofPlan] = None):
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapRow)
        row = None
        if gap.gap_id is not None:
            row = self.session.get(MarketGapRow, gap.gap_id)
        row = gap_to_row(gap, row)
        if proof_plan is not None:
            row.proof_plan_fingerprint = proof_plan.fingerprint()
        self.session.add(row)
        self.session.flush()
        gap.gap_id = row.id
        return row

    def get(self, gap_id: int) -> Optional[MarketGap]:
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapRow)
        row = self.session.get(MarketGapRow, gap_id)
        return gap_from_row(row) if row is not None else None

    def open_gaps(self, now_ms: int) -> list:
        """Non-terminal gaps in capture order (retention, then money)."""
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapRow)
        rows = (self.session.query(MarketGapRow)
                .filter(MarketGapRow.state.notin_(
                    [s.value for s in GapState
                     if s.name.startswith("CLOSED") or s is GapState.UNPROVABLE]))
                .all())
        return order_gaps([gap_from_row(r) for r in rows], now_ms)

    def record_evidence(self, gap: MarketGap, *, kind: str, start_ms: int,
                        end_ms_exclusive: int, fingerprint: str,
                        item_count: int, verified: bool,
                        reasons: Sequence[str] = ()):
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapEvidenceRow)
        if gap.gap_id is None:
            raise RecoveryError("evidence manifest requires a persisted gap")
        existing = (self.session.query(MarketGapEvidenceRow)
                    .filter_by(gap_id=gap.gap_id, kind=kind,
                               start_ms=start_ms,
                               end_ms_exclusive=end_ms_exclusive,
                               fingerprint=fingerprint).first())
        if existing is not None:
            existing.verified = bool(verified)
            existing.verify_reasons_json = json.dumps(list(reasons))
            self.session.flush()
            return existing
        row = MarketGapEvidenceRow(
            gap_id=gap.gap_id, kind=kind, start_ms=start_ms,
            end_ms_exclusive=end_ms_exclusive, fingerprint=fingerprint,
            item_count=item_count, verified=bool(verified),
            verify_reasons_json=json.dumps(list(reasons)))
        self.session.add(row)
        self.session.flush()
        return row


# ----------------------------------------------------------- orchestration

@dataclass
class CapturedEvidence:
    task: CaptureTask
    prints: tuple = ()        # AggPrint, for kind="agg"
    candles: tuple = ()       # Candle, for kind="candle"
    fingerprint: str = ""
    verified: bool = False
    reasons: tuple = ()


# Fetcher contracts (injected; transport lives outside this module):
#   fetch_agg(task, gap) -> Sequence[AggPrint] covering the task window
#       plus context prints when task.needs_context_prints.
#   fetch_candles(gap)   -> Sequence[Candle] final candles for the gap.
# Existing-engine contract:
#   evaluate(gap, plan, evidence) -> Optional[str] disposition, or None
#       when held.  The engine alone decides; this module never does.


class SelectiveRecoveryService:
    def __init__(self, repository: Optional[MarketGapRepository] = None):
        self.repository = repository

    def _persist(self, gap, plan=None):
        if self.repository is not None:
            self.repository.save(gap, plan)

    def plan(self, gap: MarketGap, candles: Sequence[Candle],
             snapshots: Sequence[RecommendationSnapshot]) -> ProofPlan:
        plan = build_proof_plan(gap, candles, snapshots)
        self._persist(gap, plan)
        if self.repository is not None and gap.gap_id is not None:
            self.repository.record_evidence(
                gap, kind="proof_plan", start_ms=gap.start_time_ms,
                end_ms_exclusive=gap.end_time_ms_exclusive,
                fingerprint=plan.fingerprint(),
                item_count=len(plan.periods), verified=True)
        return plan

    def capture(self, jobs: Iterable[tuple], fetch_agg: Callable,
                now_ms: int) -> dict:
        """Capture evidence for ``(gap, plan)`` jobs, retention first.

        All capture happens before any evaluation anywhere: this method
        never evaluates.  A transport failure returns that gap to OPEN
        (retryable) and is reported by name; it never closes a gap.
        Returns ``{id(gap): [CapturedEvidence]}`` plus failures under
        the ``"failures"`` key of the returned dict's companion -- see
        ``capture_report``.
        """
        jobs = list(jobs)
        ordered_gaps = order_gaps([g for g, _ in jobs], now_ms)
        plan_by_gap = {id(g): p for g, p in jobs}
        # Global task order: oldest / nearest retention deadline first.
        all_tasks = []
        for gap in ordered_gaps:
            for task in plan_by_gap[id(gap)].capture_tasks:
                all_tasks.append((task, gap))
        all_tasks.sort(key=lambda tg: tg[0].order_key())

        captured: dict = {id(g): [] for g, _ in jobs}
        failures: dict = {}
        started: set = set()
        for task, gap in all_tasks:
            if gap.is_terminal:
                continue
            if id(gap) not in started:
                if gap.state is GapState.SUSPECTED:
                    gap.transition(GapState.OPEN, at_ms=now_ms)
                if gap.state is GapState.OPEN:
                    gap.transition(GapState.CAPTURING, at_ms=now_ms)
                started.add(id(gap))
                self._persist(gap)
            try:
                prints = tuple(fetch_agg(task, gap))
            except Exception as exc:  # transport: retryable, never closing
                failures.setdefault(id(gap), []).append(
                    f"transport_failure:{type(exc).__name__}")
                continue
            evidence = CapturedEvidence(task=task, prints=prints)
            captured[id(gap)].append(evidence)
            if self.repository is not None and gap.gap_id is not None:
                from capitalguard.domain.selective_recovery import (
                    verify_agg_sequence as _v)
                ids = [p.agg_id for p in prints]
                fp = _v(prints, expected_first_id=min(ids) if ids else 0,
                        expected_end_id_exclusive=(max(ids) + 1 if ids else 0)
                        ).fingerprint
                evidence.fingerprint = fp
                self.repository.record_evidence(
                    gap, kind="agg", start_ms=task.start_ms,
                    end_ms_exclusive=task.end_ms_exclusive, fingerprint=fp,
                    item_count=len(prints), verified=False)
        for gap, _plan in jobs:
            if id(gap) not in started and not gap.is_terminal:
                # No agg tasks (every period candle-excluded/proven):
                # capture is vacuously complete, verification still
                # gates evaluation.
                if gap.state is GapState.SUSPECTED:
                    gap.transition(GapState.OPEN, at_ms=now_ms)
                if gap.state is GapState.OPEN:
                    gap.transition(GapState.CAPTURING, at_ms=now_ms)
                started.add(id(gap))
            if id(gap) in failures:
                if gap.state is GapState.CAPTURING:
                    gap.transition(GapState.OPEN, at_ms=now_ms)
                    gap.held_reason = ";".join(failures[id(gap)])
            elif gap.state is GapState.CAPTURING:
                gap.transition(GapState.CAPTURED_UNVERIFIED, at_ms=now_ms)
            self._persist(gap)
        self.capture_report = {"captured": captured, "failures": failures}
        return captured

    def verify(self, gap: MarketGap, plan: ProofPlan,
               evidence: Sequence[CapturedEvidence], *,
               expected_agg_ranges: Optional[dict] = None,
               now_ms: Optional[int] = None) -> bool:
        """Deterministic verification; success -> VERIFIED_READY.

        ``expected_agg_ranges`` maps ``(start_ms, end_ms_exclusive)`` to
        ``(first_id, end_id_exclusive, predecessor_id, successor_id)``
        for each agg task.  Without a proven id range a task cannot be
        verified -- continuity is not assumed from timestamps.
        """
        if gap.state is not GapState.CAPTURED_UNVERIFIED:
            raise RecoveryError(
                f"verify requires CAPTURED_UNVERIFIED, gap is "
                f"{gap.state.value}")
        reasons: list[str] = []
        by_window = {(e.task.start_ms, e.task.end_ms_exclusive): e
                     for e in evidence}
        for task in plan.capture_tasks:
            item = by_window.get((task.start_ms, task.end_ms_exclusive))
            if item is None:
                reasons.append(
                    f"missing_captured_evidence:{task.start_ms}")
                continue
            rng = (expected_agg_ranges or {}).get(
                (task.start_ms, task.end_ms_exclusive))
            if rng is None:
                reasons.append(
                    f"agg_id_range_unproven:{task.start_ms}")
                item.verified, item.reasons = False, tuple(reasons[-1:])
                continue
            first, end_exclusive, predecessor, successor = rng
            result = verify_agg_sequence(
                item.prints, expected_first_id=first,
                expected_end_id_exclusive=end_exclusive,
                predecessor_id=predecessor, successor_id=successor)
            item.fingerprint = result.fingerprint
            item.verified = result.ok
            item.reasons = result.reasons
            if not result.ok:
                reasons.extend(result.reasons)
            if self.repository is not None and gap.gap_id is not None:
                self.repository.record_evidence(
                    gap, kind="agg", start_ms=task.start_ms,
                    end_ms_exclusive=task.end_ms_exclusive,
                    fingerprint=result.fingerprint,
                    item_count=result.count, verified=result.ok,
                    reasons=result.reasons)
        if reasons:
            gap.transition(GapState.CAPTURING, at_ms=now_ms)
            gap.held_reason = ";".join(dict.fromkeys(reasons))
            self._persist(gap, plan)
            return False
        gap.held_reason = None
        gap.transition(GapState.VERIFIED_READY, at_ms=now_ms)
        self._persist(gap, plan)
        return True

    def verify_candles(self, gap: MarketGap,
                       candles: Sequence[Candle]):
        return verify_candle_set(
            candles, gap_scope=gap.scope, start_ms=gap.start_time_ms,
            end_ms_exclusive=gap.end_time_ms_exclusive)

    def evaluate(self, gap: MarketGap, plan: ProofPlan,
                 evidence: Sequence[CapturedEvidence],
                 engine_evaluate: Callable, *,
                 now_ms: Optional[int] = None) -> Optional[str]:
        """Delegate to the existing engine, VERIFIED_READY only.

        All-excluded plans close as CLOSED_NO_EFFECT without touching
        the engine.  A held disposition (None) returns the gap to
        VERIFIED_READY named; nothing is invented.
        """
        gap.assert_evaluable()
        if plan.all_excluded_no_effect:
            gap.transition(GapState.EVALUATING, at_ms=now_ms)
            gap.transition(GapState.CLOSED_NO_EFFECT, at_ms=now_ms,
                           proof_plan=plan)
            self._persist(gap, plan)
            return gap.disposition
        gap.transition(GapState.EVALUATING, at_ms=now_ms)
        self._persist(gap, plan)
        try:
            disposition = engine_evaluate(gap, plan, evidence)
        except Exception as exc:
            # An engine failure is held, never a stuck EVALUATING gap
            # and never an invented disposition; the error propagates.
            gap.transition(
                GapState.VERIFIED_READY, at_ms=now_ms,
                held_reason=f"evaluation_error:{type(exc).__name__}")
            self._persist(gap, plan)
            raise
        if not disposition:
            gap.transition(GapState.VERIFIED_READY, at_ms=now_ms,
                           held_reason="evaluation_held_no_disposition")
            self._persist(gap, plan)
            return None
        gap.transition(GapState.CLOSED_PROVEN, at_ms=now_ms,
                       disposition=str(disposition))
        self._persist(gap, plan)
        return gap.disposition

    def mark_unprovable(self, gap: MarketGap, absence: AbsenceEvidence,
                        *, now_ms: Optional[int] = None) -> None:
        """UNPROVABLE only on proven absence / retention / conflict."""
        gap.transition(GapState.UNPROVABLE, at_ms=now_ms, absence=absence)
        self._persist(gap)

    def escalations(self, gaps: Iterable[MarketGap], now_ms: int) -> list:
        out = []
        for gap in gaps:
            reason = retention_escalation(gap, now_ms)
            if reason:
                out.append((gap, reason))
        return out
