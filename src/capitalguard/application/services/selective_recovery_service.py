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

Live wiring (evaluation only, owner decision 2027-01-01): feed gap
detection reports to ``on_gap_detected`` through an injected sink
(``BinanceWSClient.set_gap_sink`` / ``PriceStreamer.set_gap_sink``);
the gap is recorded/merged owner-only, then ``run_pending`` captures
oldest-retention-first across gaps -- final candles first (exclusion
only), aggTrades for ambiguous periods only -- verifies, and only
then evaluates through the injected existing engine, in true order.
This module never emits a user-facing gap notice and never runs the
old full catch-up: a gap without proven time bounds is held named,
not fetched whole.

Activation boundary (the catch-up freeze is NOT lifted here):
evaluation runs only when ``SELECTIVE_RECOVERY_EVALUATION_ENABLED``
is truthy in the environment (re-read on every run, default OFF) or
an explicit ``enabled=True`` is injected, AND a caller wires the sink
plus the candle/snapshot/agg/engine providers.  With the flag off,
intake still records the owner-only gap (retention clock preserved)
but no fetch and no evaluation happen.
"""
from __future__ import annotations

import json
import os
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

    def closed_gaps(self, venue: str, market: str,
                    symbol: str) -> list:
        """Gaps closed on verified evidence for one scope.

        CLOSED_PROVEN / CLOSED_NO_EFFECT only: an UNPROVABLE gap is
        terminal but proves no result, so it never counts as
        documented verified recovery for a boot gate."""
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapRow)
        rows = (self.session.query(MarketGapRow)
                .filter_by(venue=venue, market=market, symbol=symbol)
                .filter(MarketGapRow.state.in_(
                    [GapState.CLOSED_PROVEN.value,
                     GapState.CLOSED_NO_EFFECT.value]))
                .all())
        return [gap_from_row(r) for r in rows]

    def find_open_overlapping(self, venue: str, market: str, symbol: str,
                              start_agg_id, end_agg_id_exclusive
                              ) -> Optional[MarketGap]:
        """The non-terminal gap of this scope overlapping the interval.

        Unknown bounds overlap conservatively (merge-safe, mirroring
        ``MarketGap.overlaps``): a re-detection of the same episode
        extends the one durable gap instead of duplicating it.
        """
        from capitalguard.infrastructure.db.models.market_gap import (
            MarketGapRow)
        rows = (self.session.query(MarketGapRow)
                .filter_by(venue=venue, market=market, symbol=symbol)
                .all())
        probe = MarketGap(venue, market, symbol, GapCause.ID_JUMP,
                          start_agg_id=start_agg_id,
                          end_agg_id_exclusive=end_agg_id_exclusive)
        for row in rows:
            gap = gap_from_row(row)
            if not gap.is_terminal and gap.overlaps(probe):
                return gap
        return None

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
    prints: tuple = ()        # AggPrint interior, true agg_id order
    candles: tuple = ()       # Candle, for kind="candle"
    fingerprint: str = ""
    verified: bool = False
    reasons: tuple = ()
    # Predecessor/successor context prints bracketing the ambiguous
    # window: continuity proof only, never evaluated as gap prints.
    context_prints: tuple = ()


class ProvenAbsence(Exception):
    """A provider's proven-absence claim, carrying its evidence.

    Only this -- validated by ``AbsenceEvidence.validate`` -- may
    close a gap UNPROVABLE from the pipeline.  Transport failures,
    budget refusals and slowness raise ordinary exceptions and hold
    the gap named; they never close it.
    """

    def __init__(self, absence: AbsenceEvidence):
        super().__init__("proven_absence_claimed")
        self.absence = absence


#: Environment switch for live selective-recovery evaluation.
#: Default OFF: wiring the sink alone lifts nothing (freeze stands).
EVALUATION_ENABLED_ENV = "SELECTIVE_RECOVERY_EVALUATION_ENABLED"


def evaluation_enabled_from_env() -> bool:
    return os.environ.get(EVALUATION_ENABLED_ENV, "").strip().lower() \
        in ("1", "true", "yes", "on")


# Fetcher contracts (injected; transport lives outside this module):
#   fetch_agg(task, gap) -> Sequence[AggPrint] covering the task window
#       plus context prints when task.needs_context_prints.
#   fetch_candles(gap)   -> Sequence[Candle] final candles for the gap.
# Existing-engine contract:
#   evaluate(gap, plan, evidence) -> Optional[str] disposition, or None
#       when held.  The engine alone decides; this module never does.


class SelectiveRecoveryService:
    def __init__(self, repository: Optional[MarketGapRepository] = None,
                 *, enabled: Optional[bool] = None):
        self.repository = repository
        # None = read the environment on every run (default OFF).
        self._enabled_override = enabled
        # In-memory registry only when no durable repository is wired;
        # production wiring injects MarketGapRepository.
        self._known_gaps: list = []

    @property
    def evaluation_enabled(self) -> bool:
        if self._enabled_override is not None:
            return bool(self._enabled_override)
        return evaluation_enabled_from_env()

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
            except ProvenAbsence:
                raise  # proven-absence claim: judged by the pipeline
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

    # ------------------------------------------------------ live wiring
    # Gap intake -> capture oldest first -> candles exclude, agg only
    # for ambiguous -> verify -> existing engine in true order.
    # Owner-only throughout: nothing here is a user-facing surface.

    def on_gap_detected(self, payload: Optional[dict] = None, **kw
                        ) -> MarketGap:
        """Record/merge one feed-detected gap, owner-only.

        Accepts the sink payload dict (venue/market/symbol/cause/
        start_agg_id/end_agg_id_exclusive/start_time_ms/
        end_time_ms_exclusive/detected_at_ms) or the same as kwargs.
        A re-detection of an overlapping open episode extends the one
        durable gap (never shrinks, never duplicates); a proven end
        confirms SUSPECTED -> OPEN.  Recording happens even with
        evaluation disabled -- the retention clock must not be lost --
        but recording alone fetches and evaluates nothing.
        """
        data = dict(payload or {})
        data.update(kw)
        venue = str(data.get("venue") or "binance").lower()
        market = str(data.get("market") or "").lower()
        symbol = str(data.get("symbol") or "").upper()
        if not market or not symbol:
            raise RecoveryError("gap intake requires market and symbol")
        try:
            cause = GapCause(str(data.get("cause") or "id_jump"))
        except ValueError:
            raise RecoveryError(
                f"gap intake unknown cause: {data.get('cause')!r}")
        start_id = data.get("start_agg_id")
        end_id = data.get("end_agg_id_exclusive")
        start_ms = data.get("start_time_ms")
        end_ms = data.get("end_time_ms_exclusive")
        for name, value in (("start_agg_id", start_id),
                            ("end_agg_id_exclusive", end_id),
                            ("start_time_ms", start_ms),
                            ("end_time_ms_exclusive", end_ms)):
            if value is not None and type(value) is not int:
                raise RecoveryError(f"gap intake {name} must be int/None")
        if start_id is not None and end_id is not None \
                and end_id <= start_id:
            raise RecoveryError("gap intake empty agg interval refused")
        if start_ms is not None and end_ms is not None \
                and end_ms <= start_ms:
            # Time hints from two ticks can share a millisecond; the
            # agg interval is the proven bound, time stays unknown
            # rather than inventing a span.
            start_ms = end_ms = None

        gap = None
        if self.repository is not None:
            gap = self.repository.find_open_overlapping(
                venue, market, symbol, start_id, end_id)
        else:
            probe = MarketGap(venue, market, symbol, cause,
                              start_agg_id=start_id,
                              end_agg_id_exclusive=end_id)
            for known in self._known_gaps:
                if not known.is_terminal and known.overlaps(probe):
                    gap = known
                    break
        if gap is None:
            gap = MarketGap(
                venue, market, symbol, cause, start_agg_id=start_id,
                end_agg_id_exclusive=end_id, start_time_ms=start_ms,
                end_time_ms_exclusive=end_ms,
                financial_decisiveness=int(
                    data.get("financial_decisiveness") or 0))
            if self.repository is None:
                self._known_gaps.append(gap)
        else:
            # Extend-only merge of the re-detection; an earlier start
            # is adopted only while the gap is still SUSPECTED (no
            # evidence captured against the old bound yet).
            if gap.state is GapState.SUSPECTED:
                if start_id is not None and (gap.start_agg_id is None
                                             or start_id < gap.start_agg_id):
                    gap.start_agg_id = start_id
                if start_ms is not None and (gap.start_time_ms is None
                                             or start_ms < gap.start_time_ms):
                    gap.start_time_ms = start_ms
                    if gap.retention_deadline_ms is None:
                        gap.retention_deadline_ms = (
                            start_ms + 24 * 60 * 60 * 1000)
            elif start_id is not None and gap.start_agg_id is not None \
                    and start_id < gap.start_agg_id:
                gap.held_reason = "gap_redetected_earlier_start_held"
            # Extend-only: a stale smaller re-detection is ignored,
            # never an error on the feed path and never a shrink.
            gap.extend(
                end_agg_id_exclusive=(
                    end_id if end_id is not None and (
                        gap.end_agg_id_exclusive is None
                        or end_id > gap.end_agg_id_exclusive) else None),
                end_time_ms_exclusive=(
                    end_ms if end_ms is not None and (
                        gap.end_time_ms_exclusive is None
                        or end_ms > gap.end_time_ms_exclusive) else None))
        if gap.state is GapState.SUSPECTED and gap.end_known:
            gap.transition(GapState.OPEN,
                           at_ms=data.get("detected_at_ms"))
        self._persist(gap)
        return gap

    @staticmethod
    def owner_gap_view(gap: MarketGap) -> dict:
        """Owner-only gap record.  The ONLY view this module offers."""
        return {
            "owner_only": True,
            "gap_id": gap.gap_id, "venue": gap.venue,
            "market": gap.market, "symbol": gap.symbol,
            "cause": gap.cause.value, "state": gap.state.value,
            "start_agg_id": gap.start_agg_id,
            "end_agg_id_exclusive": gap.end_agg_id_exclusive,
            "start_time_ms": gap.start_time_ms,
            "end_time_ms_exclusive": gap.end_time_ms_exclusive,
            "retention_deadline_ms": gap.retention_deadline_ms,
            "held_reason": gap.held_reason,
            "disposition": gap.disposition,
            "unprovable_reason": (gap.unprovable_reason.value
                                  if gap.unprovable_reason else None),
        }

    @staticmethod
    def user_visible_gap_view(gap: MarketGap):
        """Gaps are owner-only (owner decision 2026-12-30): users,
        analysts and followers never see feed/evidence gaps."""
        return None

    @staticmethod
    def _split_context(evidence: Sequence[CapturedEvidence]) -> dict:
        """Derive proven agg id ranges from context prints.

        The fetcher returns the ambiguous window's prints plus one
        predecessor (last print before the window) and one successor
        (first print at/after its end).  Continuity is then proven
        arithmetically: interior ids must be exactly
        predecessor+1 .. successor-1.  Without a bracket on both
        sides no range is derived and verification refuses by name
        (``agg_id_range_unproven``) -- continuity is never assumed
        from timestamps.
        """
        ranges = {}
        for item in evidence:
            prints = sorted(item.prints, key=lambda p: p.agg_id)
            before = [p for p in prints
                      if p.event_time_ms < item.task.start_ms]
            after = [p for p in prints
                     if p.event_time_ms >= item.task.end_ms_exclusive]
            interior = [p for p in prints
                        if item.task.start_ms <= p.event_time_ms
                        < item.task.end_ms_exclusive]
            if before and after:
                predecessor = max(before, key=lambda p: p.agg_id)
                successor = min(after, key=lambda p: p.agg_id)
                item.context_prints = (predecessor, successor)
                item.prints = tuple(interior)
                ranges[(item.task.start_ms,
                        item.task.end_ms_exclusive)] = (
                    predecessor.agg_id + 1, successor.agg_id,
                    predecessor.agg_id, successor.agg_id)
            else:
                item.prints = tuple(interior) if (before or after) \
                    else tuple(prints)
        return ranges

    def _prepare(self, gap: MarketGap, *, fetch_candles: Callable,
                 snapshots_for: Callable, fetch_agg: Callable,
                 expected_agg_ranges_for: Optional[Callable],
                 now_ms: int) -> tuple:
        """Capture+verify one gap.  Returns (report, plan, evidence).

        Candles first (exclusion only), aggTrades for ambiguous
        periods only, verification before any evaluation.  Every
        refusal is a named held/unprovable report; nothing invented.
        """
        report = {"gap": self.owner_gap_view(gap), "status": "held",
                  "reason": None}
        if gap.is_terminal:
            report.update(status="terminal", reason=gap.state.value)
            return report, None, []
        if gap.start_time_ms is None or gap.end_time_ms_exclusive is None:
            # No proven time bounds: candle exclusion cannot run, and
            # fetching the whole span would be the old full catch-up.
            gap.held_reason = "gap_time_bounds_unproven"
            self._persist(gap)
            report["reason"] = gap.held_reason
            report["gap"] = self.owner_gap_view(gap)
            return report, None, []
        try:
            candles = tuple(fetch_candles(gap))
            snapshots = tuple(snapshots_for(gap))
        except ProvenAbsence as claim:
            return self._close_unprovable(gap, claim, report, now_ms), \
                None, []
        except Exception as exc:  # transport: held, never closing
            gap.held_reason = f"candle_fetch_failure:{type(exc).__name__}"
            self._persist(gap)
            report["reason"] = gap.held_reason
            report["gap"] = self.owner_gap_view(gap)
            return report, None, []
        if self.repository is not None and gap.gap_id is not None:
            candle_check = verify_candle_set(
                candles, gap_scope=gap.scope,
                start_ms=gap.start_time_ms,
                end_ms_exclusive=gap.end_time_ms_exclusive)
            self.repository.record_evidence(
                gap, kind="candle", start_ms=gap.start_time_ms,
                end_ms_exclusive=gap.end_time_ms_exclusive,
                fingerprint=candle_check.fingerprint,
                item_count=candle_check.count,
                verified=candle_check.ok, reasons=candle_check.reasons)
        plan = self.plan(gap, candles, snapshots)
        # Retention-expired ambiguity is NOT closed here
        # (reviewer 20501): it goes through capture like every
        # ambiguous period, and the injected fetch_agg provider
        # routes expired windows through the existing archive
        # source.  Archive evidence passes the same coverage /
        # sequence / fingerprint verification below; UNPROVABLE
        # is reachable only when the provider raises a validated
        # ProvenAbsence after actually checking the archive.
        report["plan"] = {
            "coverage_complete": plan.coverage_complete,
            "periods": [[p.start_ms, p.end_ms_exclusive,
                         p.classification.value, list(p.reasons)]
                        for p in plan.periods],
            "agg_tasks": [[t.start_ms, t.end_ms_exclusive]
                          for t in plan.capture_tasks],
        }
        try:
            captured = self.capture([(gap, plan)], fetch_agg, now_ms)
        except ProvenAbsence as claim:
            return self._close_unprovable(gap, claim, report, now_ms), \
                plan, []
        evidence = captured.get(id(gap), [])
        failures = self.capture_report.get("failures", {}).get(id(gap))
        if failures or gap.state is not GapState.CAPTURED_UNVERIFIED:
            report["reason"] = gap.held_reason or "capture_incomplete"
            report["gap"] = self.owner_gap_view(gap)
            return report, plan, evidence
        ranges = self._split_context(evidence)
        if expected_agg_ranges_for is not None:
            supplied = expected_agg_ranges_for(gap, plan, evidence) or {}
            ranges.update(supplied)
        if not self.verify(gap, plan, evidence,
                           expected_agg_ranges=ranges, now_ms=now_ms):
            report["reason"] = gap.held_reason
            report["gap"] = self.owner_gap_view(gap)
            return report, plan, evidence
        report.update(status="verified_ready", reason=None)
        report["gap"] = self.owner_gap_view(gap)
        return report, plan, evidence

    def _close_unprovable(self, gap, claim: ProvenAbsence, report,
                          now_ms) -> dict:
        try:
            self.mark_unprovable(gap, claim.absence, now_ms=now_ms)
        except RecoveryError as refused:
            # An unvalidated absence claim closes nothing.
            gap.held_reason = f"unprovable_claim_refused:{refused}"
            self._persist(gap)
            report.update(status="held", reason=gap.held_reason)
        else:
            report.update(status="unprovable",
                          reason=gap.unprovable_reason.value)
        report["gap"] = self.owner_gap_view(gap)
        return report

    def run_pending(self, *, fetch_candles: Callable,
                    snapshots_for: Callable, fetch_agg: Callable,
                    engine_evaluate: Callable, now_ms: int,
                    gaps: Optional[Iterable[MarketGap]] = None,
                    expected_agg_ranges_for: Optional[Callable] = None
                    ) -> list:
        """Capture all gaps oldest-first, then evaluate in true order.

        Structural order: every gap's evidence is captured and
        verified (nearest retention deadline first) before ANY
        evaluation runs; evaluations then run in that same order,
        through the injected existing engine alone, on prints sorted
        by agg_id.  One held/unprovable gap never blocks the rest.
        Disabled (default) = named refusal, zero fetches, zero
        evaluation -- the catch-up freeze is not lifted here.
        """
        if gaps is None:
            if self.repository is not None:
                gaps = self.repository.open_gaps(now_ms)
            else:
                gaps = list(self._known_gaps)
        ordered = order_gaps(list(gaps), now_ms)
        if not self.evaluation_enabled:
            return [{"gap": self.owner_gap_view(gap), "status": "held",
                     "reason":
                     "selective_recovery_evaluation_disabled_owner_only"}
                    for gap in ordered]
        prepared = []
        for gap in ordered:  # phase 1: capture + verify, oldest first
            report, plan, evidence = self._prepare(
                gap, fetch_candles=fetch_candles,
                snapshots_for=snapshots_for, fetch_agg=fetch_agg,
                expected_agg_ranges_for=expected_agg_ranges_for,
                now_ms=now_ms)
            prepared.append((gap, report, plan, evidence))
        for gap, report, plan, evidence in prepared:  # phase 2: evaluate
            if report["status"] != "verified_ready":
                continue
            for item in evidence:  # true order for the engine
                item.prints = tuple(sorted(item.prints,
                                           key=lambda p: p.agg_id))
            try:
                disposition = self.evaluate(
                    gap, plan, evidence, engine_evaluate, now_ms=now_ms)
            except Exception as exc:
                report.update(
                    status="held",
                    reason=f"evaluation_error:{type(exc).__name__}")
            else:
                if disposition:
                    report.update(status="closed", reason=None,
                                  disposition=disposition)
                else:
                    report.update(status="held",
                                  reason=gap.held_reason)
            report["gap"] = self.owner_gap_view(gap)
        return [report for _gap, report, _plan, _ev in prepared]

    def seed_legacy_holds(self, records) -> list:
        """Seed durable gaps from pre-existing held records.

        Legacy holds (declared before the gap sink existed, e.g.
        BTC 1228 / ETH item-26 from 2026-12-29) live only in the
        durable held store; without seeding, run_pending never sees
        them and the symbol stays degraded forever.  Only proven
        bounds are seeded: a timed window, or watermark/head agg
        ids.  A hold with neither is recorded with unknown bounds
        and held named by _prepare -- never fetched whole, never
        given invented bounds.  Idempotent: re-seeding merges into
        the one open gap per scope (on_gap_detected overlap merge).

        Flag gate is literal (reviewer 20503): seeding writes
        durable MarketGap rows, so with evaluation disabled it
        writes nothing at all and returns [].
        """
        if not self.evaluation_enabled:
            return []
        seeded = []
        for record in records or ():
            key = str(record.get("key") or "")
            symbol, _, market = key.partition(":")
            symbol = str(record.get("symbol") or symbol).upper()
            market = str(record.get("market") or market or "").lower()
            if market in ("futures", "future"):
                market = "futures"
            elif market == "spot":
                market = "spot"
            if not symbol or market not in ("futures", "spot"):
                continue
            start_ms = record.get("window_start_ms")
            end_ms = record.get("window_end_ms")
            if type(start_ms) is not int:
                start_ms = record.get("replay_from_ms")
            if type(start_ms) is not int or type(end_ms) is not int \
                    or end_ms <= start_ms:
                start_ms = end_ms = None
            # Producer semantics (reviewer 20592): watermark is
            # the last covered agg id (first_dropped - 1) and
            # observed_head is the newest seen id, dropped
            # unevaluated.  The missing half-open interval is
            # therefore [watermark + 1, observed_head + 1) --
            # copying either bound raw shifts it by one.
            watermark = record.get("watermark_agg_id")
            head = record.get("observed_head_agg_id")
            if type(watermark) is int and type(head) is int \
                    and head > watermark:
                start_id, end_id = watermark + 1, head + 1
            else:
                start_id = end_id = None
            seeded.append(self.on_gap_detected({
                "venue": "binance", "market": market, "symbol": symbol,
                "cause": "disconnect",
                "start_agg_id": start_id,
                "end_agg_id_exclusive": end_id,
                "start_time_ms": start_ms,
                "end_time_ms_exclusive": end_ms,
                "detected_at_ms": record.get("declared_at_ms"),
                "financial_decisiveness": 1,
            }))
        return seeded

    def seed_boot_degraded(self, records) -> list:
        """Seed durable gaps for boot-degraded scopes (2027-01-02).

        A scope the boot resumer declared degraded (``gap`` /
        ``hole:received`` / ``hole:persisted`` / ordering) is gated
        in memory only; without a durable MarketGap ``run_pending``
        never sees its hole, nothing ever closes, and the gate --
        which lifts only on a closed gap + proven live resync --
        stands forever (live 2027-01-02: 28 Futures scopes gated
        for over an hour with no lift).  ``records`` carries, per
        scope, the proven hole intervals derived by the caller from
        the durable progress snapshot and the neighbouring event-log
        rows: ``{venue, market, symbol, intervals: [(start_agg_id,
        end_agg_id_exclusive, start_time_ms, end_time_ms_exclusive),
        ...]}`` with time bounds None when unproven (the gap then
        holds named ``gap_time_bounds_unproven``, never fetched
        whole).  An interval already covered by a gap CLOSED on
        verified evidence is not re-seeded -- selective recovery
        writes no progress receipts, so the next boot re-names the
        same hole; the closed gap is the documented recovery and
        the caller lifts the gate once live resync is proven.
        UNPROVABLE coverage never counts.  Idempotent through the
        on_gap_detected overlap merge.  Flag gate is literal, as
        with legacy seeding: disabled writes nothing, returns [].

        Returns one entry per record: ``{venue, market, symbol,
        seeded: [gap...], covered: [(interval, gap_id)...],
        uncovered: [interval...]}`` so the caller can lift a gate
        whose every interval is covered and name the rest.
        """
        if not self.evaluation_enabled:
            return []
        results = []
        for record in records or ():
            venue = str(record.get("venue") or "binance").lower()
            market = str(record.get("market") or "").lower()
            symbol = str(record.get("symbol") or "").upper()
            if market in ("futures", "future"):
                market = "futures"
            if not symbol or market not in ("futures", "spot"):
                continue
            closed = []
            if self.repository is not None:
                closed = self.repository.closed_gaps(
                    venue, market, symbol)
            else:
                closed = [g for g in self._known_gaps
                          if g.scope == (venue, market, symbol)
                          and g.state in (GapState.CLOSED_PROVEN,
                                          GapState.CLOSED_NO_EFFECT)]
            seeded, covered, uncovered = [], [], []
            for interval in record.get("intervals") or ():
                start_id, end_id, start_ms, end_ms = interval
                covering = None
                if type(start_id) is int and type(end_id) is int:
                    for gap in closed:
                        if (type(gap.start_agg_id) is int
                                and type(gap.end_agg_id_exclusive)
                                is int
                                and gap.start_agg_id <= start_id
                                and gap.end_agg_id_exclusive >= end_id):
                            covering = gap
                            break
                if covering is not None:
                    covered.append((tuple(interval),
                                    covering.gap_id))
                    continue
                uncovered.append(tuple(interval))
                seeded.append(self.on_gap_detected({
                    "venue": venue, "market": market,
                    "symbol": symbol, "cause": "restart",
                    "start_agg_id": start_id,
                    "end_agg_id_exclusive": end_id,
                    "start_time_ms": start_ms,
                    "end_time_ms_exclusive": end_ms,
                    "financial_decisiveness": 1,
                }))
            results.append({
                "venue": venue, "market": market, "symbol": symbol,
                "seeded": seeded, "covered": covered,
                "uncovered": uncovered})
        return results

    def run_gap(self, gap: MarketGap, **providers) -> dict:
        """Single-gap convenience over ``run_pending`` (same gates)."""
        return self.run_pending(gaps=[gap], **providers)[0]
