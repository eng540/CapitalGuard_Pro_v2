"""Boot resumer over the five progress checkpoints (final
architecture audit 2026-12-31, section 5.1 boot steps and section
8.7: kill at every boundary between the five points, then boot with
no skip, no repeat, no lost committed work, holes named).

Within this owner's boundary the resumer performs boot steps
(2)-(6) and (9) for one scope at a time:

2. load progress points, holes and the evaluation marker;
3. verify chain + tail anchor + ordering before any use -- a
   tampered, deleted or unanchored tail consumes nothing;
4. reconcile ambiguous commitments: legacy receipts reconstructed
   named from the log, persisted coverage folded from the verified
   log, evaluated coverage backfilled from committed deposits,
   archive manifests adopted/orphaned/regressed by probe, and
   financially-committed proof supplied explicitly per interval
   (never assumed from a deposit alone);
6. evaluate VERIFIED_READY intervals oldest first -- and, where no
   selective-recovery provider is wired, the verified contiguous
   unevaluated intervals of the existing recovery plan -- in true
   agg_id order, stopping named at the first gap, unverified
   interval or non-ready state: never jumping over it, never
   repeating an already-recorded interval;
9. each interval's results, deposit, marker and progress points
   commit in one transaction, so a kill between intervals or
   between points resumes exactly at the last committed bound.

Steps (1) lease/shard acquisition, (5) condition-index build,
(7) gap capture priority and (8)/(10) subscription/degradation
belong to their owners; this resumer takes the existing evaluation
generation fencing as its ownership token and accepts
VERIFIED_READY intervals through a provider so selective recovery
feeds it without either side touching the other's files.  A
VERIFIED_READY interval whose evidence is not persisted in a
verified event-log batch is a named blocker
(``verified_ready_not_persisted``), never evaluated on trust.
No lifecycle or financial rule is read or changed here: the
evaluator callback owns evaluation, this module owns progress.

Live boot wiring (2027-01-01): Core startup calls
``boot_resume_wiring.run_boot_progress_resume`` before the
market observers start.  Ownership is the worker lease, held by
that wiring loop outside this module: it CAS-acquires the path
lease per scope, passes that grant's generation explicitly into
``resume_scope`` for the same scope (never a bare checkpoint
raise past the CAS), and releases at once so the live alert
worker acquires next at a higher generation; a scope held by a
live owner stops named ``lease_held_by_live_owner`` and is
never fenced by boot.  Scopes are
discovered from the durable tables themselves (batch heads,
progress rows, evaluation markers), never from in-memory state a
restart has lost.  Production has no synchronous interval evaluator
to inject -- the live evaluator is the alert tick path, which
writes its own lifecycle transactions and checkpoint deposits, so
injecting it here would double-advance; that boundary stays named
``boot_evaluator_unavailable:...:owner=alert_evaluation`` instead
of depositing a verified-but-unevaluated interval as evaluated on
trust.  Financial proof is supplied from existing rows only where
they prove it (evaluated action row + no transition row =
no-transition); transition intervals have no durable
interval-to-outbox-intent link and stay ``financial_proof_pending``.
No archive object probe is wired in production yet: evidence
completeness then stops named
``evidence_manifest_probe_unavailable`` as a report blocker for a
PENDING manifest of any age, a COMMITTED manifest, and a scope
with no manifests at all, with status and coverage untouched --
provider absence is never read as object absence.  Nothing is
skipped: bounds stay at the last contiguous proven interval, so
the alert checkpoint flush
picks up exactly there, with no loss and no repeat.
"""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import itertools
import re

from capitalguard.application.services.evaluation_checkpoint import (
    AdvanceOutcome, CheckpointKey, EvaluationCheckpointStore)
from capitalguard.application.services.progress_checkpoints import (
    ProgressCheckpointStore, ProgressPoint)
from capitalguard.infrastructure.db.models.evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit)
from capitalguard.infrastructure.db.models.event_log import (
    MarketEventBatchHead)
from capitalguard.infrastructure.db.models.progress_checkpoint import (
    PathProgressCheckpoint)


@dataclass(frozen=True)
class VerifiedReadyInterval:
    start_agg_id: int
    end_agg_id: int
    batch_seq: int | None = None
    state: str = "VERIFIED_READY"
    gap_id: str | None = None


@dataclass(frozen=True)
class EvaluationOutcome:
    """What the evaluator hands back for one interval.

    ``result_writer(session)`` links/deposits the interval's actual
    result rows in the checkpoint transaction and returns
    ``(result_count, result_fingerprint)`` (existing contract).
    Financially committed advances in the same transaction only
    with proof: ``outbox_intent_keys`` the evaluator committed in
    this session, or ``no_transition=True`` backed by the evaluated
    action row.  Without proof the interval is evaluated and the
    financial hole is named, never assumed."""
    result_writer: object
    outbox_intent_keys: tuple = ()
    no_transition: bool = False


@dataclass(frozen=True)
class ResumeReport:
    key: CheckpointKey
    generation: int | None
    evaluated_intervals: tuple
    financially_committed_intervals: tuple
    already_recorded_intervals: tuple
    reconciled: tuple
    blockers: tuple
    snapshot: object
    # Per-scope boot healing report (owner-only, reviewer 20846):
    # what was re-anchored from the verified log, what ordering
    # healed, and what remains named degraded because the source
    # data is absent/unproven.  Empty only for reports built
    # outside resume_scope (lease-held / resume-failed wiring).
    healing: tuple = ()


_SAFE_BLOCKER_RE = re.compile(
    r"(?:ordering|progress|receipt|evidence|financial|evaluated|"
    r"invalid|lease|verified|anchored|tail|unanchored|missing|"
    r"prev|count|event|batch|chain|hole|gap)"
    r"[a-z0-9_]*(?::[a-z0-9_]+(?:>[a-z0-9_]+)?)*"
    r"(?::[0-9]+(?:-[0-9]+)?(?:>[0-9]+)?)?")


def _safe_blocker(exc) -> str:
    """Named blocker code only: a well-formed internal code passes,
    arbitrary exception text (hosts/SQL/secrets) never does."""
    text = str(exc).split(";")[0].strip()
    if _SAFE_BLOCKER_RE.fullmatch(text):
        return text
    return type(exc).__name__


# Blockers that are designed non-fatal states: verification
# completed, the named owner/next step is pending, and live
# evaluation over proven bounds may start.  Everything else
# (chain/anchor/horizon tamper, resume failure, ordering,
# reconcile refusal) is fatal to Ready: fail-closed.
NONFATAL_BLOCKER_PREFIXES = (
    "boot_evaluator_unavailable:",
    "evidence_manifest_probe_unavailable:",
    "financial_proof_pending:",
    "hole:financially_committed:",
    "hole:evidence_complete:",
)

# Exact non-fatal blocker codes (no prefix widening).
# ``awaiting_batch`` is the verified recovery plan's named stop
# when chain + tail anchor verified clean and no unevaluated
# batch exists after the recorded one: either the scope has no
# batch yet (its checkpoint marker was created by lease
# acquisition before the first tick batch landed) or it is fully
# caught up to the anchored tail.  No interval is handed out, no
# bound is consumed, and the next batch can only be written by
# the market observers -- which start only after a completed
# boot resume -- so classifying it fatal deadlocks startup
# against itself (live 2027-01-02: 11 Spot scopes, observers and
# outbox never started).  Integrity failures never reach the
# report as this code: a tampered/deleted/unanchored tail stops
# resume earlier with its own named blocker, and any hole or
# ordering violation beside it keeps its own classification.
NONFATAL_BLOCKERS = frozenset({"awaiting_batch"})


def _is_nonfatal_blocker(blocker: str) -> bool:
    return blocker in NONFATAL_BLOCKERS or blocker.startswith(
        NONFATAL_BLOCKER_PREFIXES)


# Scope-local degraded states (reviewer 20846, live 2027-01-02):
# a received/persisted hole whose source data is absent from every
# durable table, or a persisted>received ordering that re-anchoring
# receipts from the verified log could not close.  Verification
# still ran in full and no bound is consumed past the hole; the
# scope is declared degraded owner-only and must not hold healthy
# scopes or startup hostage.  This is deliberately narrow:
# integrity failures (tamper/anchor/chain), evaluated/financial
# ordering, lease-held and resume failures stay fatal below --
# no verification threshold is widened or disabled.
DEGRADED_BLOCKER_PREFIXES = (
    "hole:received:",
    "hole:persisted:",
    "ordering:persisted>received",
    "ordering:persisted_without_received",
    "reconcile_blocked:ordering:persisted>received",
    "reconcile_blocked:ordering:persisted_without_received",
)

# Exact degraded blocker codes (no prefix widening).  ``gap`` is the
# verified recovery plan's named stop when the next verified batch
# after the recorded one starts past ``last_evaluated + 1``: an
# unevaluated hole between verified batches.  It is only reachable
# after chain + tail anchor verified clean in ``resume_scope`` -- a
# deleted or tampered intermediate batch stops earlier with its own
# fatal code -- so it is the same source-data-absent class as
# ``hole:received/persisted`` above, and classifying it fatal held
# every healthy scope and startup hostage (live 2027-01-02: ten
# Futures scopes, observers/outbox never started).  No interval is
# handed over the hole and the marker never moves; selective
# recovery is the designed healer.  The candidate form
# ``gap:<a>-<b>`` and ``late_refill_batch:<seq>`` stay fatal.
DEGRADED_BLOCKERS = frozenset({"gap"})


def _is_degraded_blocker(blocker: str) -> bool:
    return blocker in DEGRADED_BLOCKERS or blocker.startswith(
        DEGRADED_BLOCKER_PREFIXES)


def degraded_boot_scopes(reports) -> dict:
    """{scope: degraded blockers} for scopes declared degraded at
    boot: named, owner-only, and not blocking the other scopes."""
    return {
        scope: tuple(b for b in report.blockers
                     if _is_degraded_blocker(b))
        for scope, report in reports.items()
        if any(_is_degraded_blocker(b) for b in report.blockers)}


def fatal_boot_blockers(reports) -> dict:
    return {
        scope: tuple(b for b in report.blockers
                     if not _is_nonfatal_blocker(b)
                     and not _is_degraded_blocker(b))
        for scope, report in reports.items()
        if any(not _is_nonfatal_blocker(b)
               and not _is_degraded_blocker(b)
               for b in report.blockers)}


class BootProgressResumer:
    def __init__(self, session_factory, evaluator=None, *,
                 verified_ready_provider=None,
                 financial_proof_provider=None,
                 object_probe=None,
                 orphan_after_seconds: int = 3600,
                 lease_owner_id=None):
        self._session_factory = session_factory
        # Boot ownership is the worker lease, acquired by the
        # wiring loop (boot_resume_wiring) which passes the
        # grant's generation into resume_scope; this class never
        # acquires ownership itself on the live path.
        self._evaluator = evaluator
        self._verified_ready_provider = verified_ready_provider
        self._financial_proof_provider = financial_proof_provider
        self._object_probe = object_probe
        self._orphan_after_seconds = orphan_after_seconds
        # Set by the wiring loop that acquired the lease: healing
        # writes verify fencing (exact owner+generation) inside
        # their transaction and stamp that generation, never a
        # side path (reviewer 20846).
        self._lease_owner_id = lease_owner_id
        self._progress = ProgressCheckpointStore()
        self._checkpoints = EvaluationCheckpointStore()

    def _verify_fencing(self, session, key, generation):
        owner = getattr(self, "_lease_owner_id", None)
        if owner and type(generation) is int:
            from capitalguard.application.services.worker_lease import (
                WorkerLeaseStore)
            WorkerLeaseStore().verify_fencing(
                session, key, owner, generation)

    @staticmethod
    def _healing_entries(before, after, reconstructed):
        """Per-scope proof report: re-anchored / healed / remained
        degraded, from the snapshots bracketing reconciliation."""
        entries = []
        if reconstructed:
            entries.append(
                f"receipts_reconstructed:{reconstructed}"
                ":reanchored_from_verified_log")
        before_violations = before.violations if before else ()
        after_violations = after.violations if after else ()
        ordering_before = [v for v in before_violations
                           if v.startswith(
                               ("ordering:persisted>received",
                                "ordering:persisted_without_received"))]
        ordering_after = [v for v in after_violations
                          if v.startswith(
                              ("ordering:persisted>received",
                               "ordering:persisted_without_received"))]
        if ordering_before and not ordering_after:
            entries.append(
                "ordering_healed:persisted<=received"
                f":received_bound="
                f"{after.bound(ProgressPoint.RECEIVED)}")
        for violation in ordering_after:
            entries.append(f"degraded:{violation}:remained")
        if after is not None:
            for point in (ProgressPoint.RECEIVED,
                          ProgressPoint.PERSISTED):
                for hole in after.points[point].holes:
                    entries.append(
                        f"degraded:{point.value}_gap:"
                        f"{hole.start}-{hole.end}"
                        ":source_data_absent_or_unproven")
        if not entries:
            entries.append("verified_no_healing_needed")
        return tuple(dict.fromkeys(entries))

    def resume_scope(self, key: CheckpointKey, *, generation=None,
                     frontier_agg_id=None) -> ResumeReport:
        key = key.normalized()
        reconciled: list = []
        blockers: list = []
        reconstructed = 0
        before = None
        session = self._session_factory()
        try:
            if generation is None:
                generation = self._checkpoints.acquire(session, key)
                session.commit()
                reconciled.append(f"ownership_acquired:{generation}")
            before = self._progress.snapshot(session, key)
            # (3) Verify before any use.  An empty scope has no chain
            # to verify and simply awaits its first batch.
            context = self._progress.verify_chain_context(
                session, key)
            self._last_context = context
            if context.through_batch_seq is not None:
                problems = context.problems
                if problems:
                    session.rollback()
                    snapshot = self._progress.snapshot(session, key)
                    return ResumeReport(
                        key, generation, (), (), (),
                        tuple(reconciled), problems, snapshot,
                        healing=(f"healing_not_attempted:"
                                 f"{problems[0]}",))
            # (4a) Re-anchor Received from the verified log first,
            # in its own fenced transaction: reconstructed receipts
            # are proven facts (idempotent), so they land even if a
            # later reconcile step refuses -- the healing that can
            # land must not roll back with the part that cannot
            # (live 2027-01-02: 29 scopes, every boot).
            try:
                self._verify_fencing(session, key, generation)
                reconstructed = \
                    self._progress.reconcile_legacy_receipts(
                        session, key, generation=generation)
                if reconstructed:
                    reconciled.append(
                        f"legacy_receipts_reconstructed:{reconstructed}")
                session.commit()
            except ValueError as exc:
                session.rollback()
                snapshot = self._progress.snapshot(session, key)
                return ResumeReport(
                    key, generation, (), (), (), tuple(reconciled),
                    (f"reconcile_blocked:{_safe_blocker(exc)}",),
                    snapshot,
                    healing=self._healing_entries(
                        before, snapshot, 0))
            # (4b) Reconcile the remaining ambiguous commitments,
            # one fenced transaction.  An ordering/conflict refusal
            # here is a named blocker for this scope, never an
            # exception escaping resume: this transaction rolls
            # back whole and nothing is consumed over the
            # inconsistency (the receipts above already landed).
            try:
                self._verify_fencing(session, key, generation)
                # Reuse the one verification context from above:
                # sync neither reloads heads nor rechecks the
                # anchor nor reverifies settled history.
                _state, problems = self._progress.sync_persisted(
                    session, key, verified_context=context,
                    generation=generation)
                if problems and problems != ("awaiting_batch",):
                    session.rollback()
                    snapshot = self._progress.snapshot(session, key)
                    return ResumeReport(
                        key, generation, (), (), (), tuple(reconciled),
                        problems, snapshot,
                        healing=self._healing_entries(
                            before, snapshot, reconstructed))
                if self._progress.backfill_evaluated_from_deposits(
                        session, key) is not None:
                    reconciled.append(
                        "evaluated_backfilled_from_deposits")
                manifest_problems = self._progress.reconcile_manifests(
                    session, key, object_probe=self._object_probe,
                    orphan_after_seconds=self._orphan_after_seconds)
                for problem in manifest_problems:
                    # Adoption is a reconciliation; every other
                    # manifest outcome (probe unavailable, orphan,
                    # missing object, deletion blocked) is a named
                    # blocker in the report, never buried as
                    # reconciled.
                    if problem.startswith("evidence_orphan_adopted:"):
                        reconciled.append(problem)
                    else:
                        blockers.append(problem)
                financial_done = self._reconcile_financial(
                    session, key, generation, reconciled, blockers)
            except ValueError as exc:
                session.rollback()
                snapshot = self._progress.snapshot(session, key)
                return ResumeReport(
                    key, generation, (), (), (), tuple(reconciled),
                    (f"reconcile_blocked:{_safe_blocker(exc)}",),
                    snapshot,
                    healing=self._healing_entries(
                        before, snapshot, reconstructed))
            violations = self._progress.snapshot(session, key).violations
            if violations and not all(
                    _is_degraded_blocker(v) for v in violations):
                session.rollback()
                # The reconcile transaction rolled back whole: no
                # financially-committed interval from it may be
                # reported as done.
                reconciled = [item for item in reconciled
                              if not item.startswith(
                                  "financial_reconciled:")]
                snapshot = self._progress.snapshot(session, key)
                return ResumeReport(
                    key, generation, (), (), (),
                    tuple(reconciled), tuple(violations), snapshot,
                    healing=self._healing_entries(
                        before, snapshot, reconstructed))
            if violations:
                # Degraded-class ordering remains after re-anchoring
                # everything the log proves: commit the healing,
                # declare the scope degraded named, consume nothing
                # past the hole, and let the other scopes proceed.
                blockers.extend(violations)
            session.commit()
        finally:
            session.close()

        # (6)/(9) Evaluate ready intervals oldest first, one
        # transaction per interval segment.
        evaluated: list = []
        already: list = []
        session = self._session_factory()
        try:
            snapshot = self._progress.snapshot(session, key)
            evaluated_bound = snapshot.bound(ProgressPoint.EVALUATED)
            origin = snapshot.points[ProgressPoint.RECEIVED].origin_agg_id
            expected = (evaluated_bound + 1 if evaluated_bound is not None
                        else origin)
            candidates, plan_blocker = self._candidates(
                session, key, frontier_agg_id=frontier_agg_id)
            if plan_blocker:
                blockers.append(plan_blocker)
            for candidate in candidates:
                if candidate.state != "VERIFIED_READY":
                    blockers.append(
                        f"not_verified_ready:{candidate.state}:"
                        f"{candidate.start_agg_id}-{candidate.end_agg_id}")
                    break
                if expected is not None \
                        and candidate.end_agg_id < expected:
                    already.append((candidate.start_agg_id,
                                    candidate.end_agg_id))
                    continue
                start = candidate.start_agg_id if expected is None \
                    else max(candidate.start_agg_id, expected)
                if expected is not None and start > expected:
                    # No jump over an unevaluated hole.
                    blockers.append(
                        f"gap:{expected}-{start - 1}")
                    break
                if self._evaluator is None:
                    # Reconciled bounds above already committed;
                    # evaluating this verified interval belongs to
                    # the alert evaluation owner.  Named and left
                    # exactly at the proven bound -- never deposited
                    # as evaluated without evaluation, never jumped.
                    blockers.append(
                        "boot_evaluator_unavailable:"
                        f"{start}-{candidate.end_agg_id}"
                        ":owner=alert_evaluation")
                    break
                stopped = False
                for page in self._segment_pages(
                        session, key, start, candidate.end_agg_id,
                        candidate.batch_seq):
                    if page is None:
                        blockers.append(
                            "verified_ready_not_persisted:"
                            f"{start}-{candidate.end_agg_id}")
                        stopped = True
                        break
                    for seg_start, seg_end, batch_seq in page:
                        outcome_blocker = self._evaluate_segment(
                            session, key, seg_start, seg_end, batch_seq,
                            generation, evaluated, financial_done)
                        if outcome_blocker:
                            blockers.append(outcome_blocker)
                            stopped = True
                            break
                        expected = seg_end + 1
                    if stopped:
                        break
                if stopped:
                    break
            snapshot = self._progress.snapshot(session, key)
            for point in ProgressPoint:
                for hole in snapshot.points[point].holes:
                    blockers.append(
                        f"hole:{point.value}:{hole.start}-{hole.end}:"
                        f"{hole.reason}")
            return ResumeReport(
                key, generation, tuple(evaluated),
                tuple(financial_done), tuple(already),
                tuple(reconciled), tuple(dict.fromkeys(blockers)),
                snapshot,
                healing=self._healing_entries(
                    before, snapshot, reconstructed))
        finally:
            session.close()

    # -- internals ------------------------------------------------------
    def _heads(self, session, key, *, start=None, end=None,
               batch_seq=None):
        """Heads overlapping one interval (or one batch), paged by
        batch_seq cursor: never the scope's whole head history and
        never truncated at an arbitrary page count."""
        cursor = 0
        while True:
            query = session.query(MarketEventBatchHead).filter_by(
                venue=key.venue, market=key.market, symbol=key.symbol)
            query = query.filter(
                MarketEventBatchHead.batch_seq > cursor)
            if batch_seq is not None:
                query = query.filter(
                    MarketEventBatchHead.batch_seq == batch_seq)
            if start is not None:
                query = query.filter(
                    MarketEventBatchHead.id_max >= start)
            if end is not None:
                query = query.filter(
                    MarketEventBatchHead.id_min <= end)
            page = query.order_by(
                MarketEventBatchHead.batch_seq).limit(250).all()
            if not page:
                return
            yield from page
            cursor = page[-1].batch_seq
            if len(page) < 250:
                return

    def _reconcile_financial(self, session, key, generation,
                             reconciled, blockers) -> list:
        """Advance Financially committed over already-evaluated
        deposits only with explicit proof per interval.  Stops at
        the first unproven interval and names the hole; evaluating
        newer intervals is not blocked by financial lag (ordering
        allows Evaluated >= Financially committed)."""
        done: list = []
        snapshot = self._progress.snapshot(session, key)
        financial_bound = snapshot.bound(
            ProgressPoint.FINANCIALLY_COMMITTED)
        query = (session.query(
                     EvaluationIntervalDeposit.interval_start_agg_id,
                     EvaluationIntervalDeposit.interval_end_agg_id)
                 .filter_by(venue=key.venue, market=key.market,
                            symbol=key.symbol))
        if financial_bound is not None:
            # Only deposits past the committed bound can advance it;
            # settled history is not rescanned every boot.
            query = query.filter(
                EvaluationIntervalDeposit.interval_end_agg_id
                > financial_bound)
        def _deposit_pages():
            cursor = None
            while True:
                page_query = query
                if cursor is not None:
                    page_query = page_query.filter(
                        EvaluationIntervalDeposit
                        .interval_start_agg_id > cursor)
                page = (page_query.order_by(
                    EvaluationIntervalDeposit.interval_start_agg_id)
                    .limit(250).all())
                if not page:
                    return
                yield from page
                cursor = page[-1].interval_start_agg_id
                if len(page) < 250:
                    return

        for deposit in _deposit_pages():
            start, end = (deposit.interval_start_agg_id,
                          deposit.interval_end_agg_id)
            if financial_bound is not None and end <= financial_bound:
                continue
            expected = None if financial_bound is None \
                else financial_bound + 1
            if expected is not None and start > expected:
                blockers.append(
                    f"financial_proof_pending:{expected}-{start - 1}")
                break
            proof = self._financial_proof_provider(key, start, end) \
                if self._financial_proof_provider is not None else None
            if proof is None:
                blockers.append(
                    f"financial_proof_pending:{start}-{end}")
                break
            outbox_keys, no_transition = proof
            try:
                self._progress.mark_financially_committed(
                    session, key, start=start, end=end,
                    generation=generation,
                    outbox_intent_keys=tuple(outbox_keys),
                    no_transition=bool(no_transition))
            except ValueError as exc:
                # Named hole, earlier reconciled intervals in this
                # transaction still commit; newer evaluation is not
                # blocked by financial lag.
                blockers.append(
                    f"financial_reconcile_blocked:{start}-{end}:"
                    f"{_safe_blocker(exc)}")
                break
            done.append((start, end))
            financial_bound = end
            reconciled.append(f"financial_reconciled:{start}-{end}")
        return done

    def _candidates(self, session, key, *, frontier_agg_id):
        candidates: list = []
        plan_blocker = None
        if self._verified_ready_provider is not None:
            provided = itertools.islice(
                self._verified_ready_provider(key) or (), 250)
            for item in provided:
                if isinstance(item, VerifiedReadyInterval):
                    candidates.append(item)
                else:  # duck-typed interval from selective recovery
                    candidates.append(VerifiedReadyInterval(
                        start_agg_id=item.start_agg_id,
                        end_agg_id=item.end_agg_id,
                        batch_seq=getattr(item, "batch_seq", None),
                        state=getattr(item, "state", "VERIFIED_READY"),
                        gap_id=getattr(item, "gap_id", None)))
        # With no evaluator the walk stops named at the first
        # verified interval, so verifying every unevaluated batch
        # in the scope first is pure boot latency (thousands of
        # remote round trips live, 2027-01-01) with no consumer.
        # The first interval still verifies in full; nothing is
        # deposited or consumed past it either way.
        context = getattr(self, "_last_context", None)
        plan = self._checkpoints.verified_recovery_plan(
            session, key, frontier_agg_id=frontier_agg_id,
            max_intervals=1 if self._evaluator is None else 250,
            trusted_through_batch_seq=(
                context.through_batch_seq if context else None),
            trusted_event_total=(
                context.verified_event_total if context else None))
        for interval in plan.intervals:
            candidates.append(VerifiedReadyInterval(
                start_agg_id=interval.start_agg_id,
                end_agg_id=interval.end_agg_id,
                batch_seq=interval.batch_seq))
        if plan.blocked_reason and plan.blocked_reason not in (
                "awaiting_batch",):
            plan_blocker = plan.blocked_reason
        elif not candidates and plan.blocked_reason:
            plan_blocker = plan.blocked_reason
        candidates.sort(key=lambda c: (c.start_agg_id, c.end_agg_id))
        # Dedupe identical intervals from provider + plan.
        deduped = []
        seen = set()
        for candidate in candidates:
            identity = (candidate.start_agg_id, candidate.end_agg_id,
                        candidate.state)
            if identity not in seen:
                seen.add(identity)
                deduped.append(candidate)
        return deduped, plan_blocker

    def _segment_pages(self, session, key, start, end, batch_seq):
        """Yield pages (<=250) of per-batch segments; None page
        when no verified batch covers some id.  Memory is one
        page however large the candidate backlog."""
        heads = self._heads(session, key, start=start, end=end,
                            batch_seq=batch_seq)
        if batch_seq is not None:
            first = next(heads, None)
            if first is None:
                heads = self._heads(session, key, start=start, end=end)
            else:
                heads = itertools.chain([first], heads)
        page = []
        cursor = start
        for head in heads:
            if head.id_max < cursor or head.id_min > end:
                continue
            if head.id_min > cursor:
                yield None
                return
            seg_end = min(end, head.id_max)
            if self._checkpoints.verified_interval_fingerprint(
                    session, key, start=cursor, end=seg_end,
                    batch_seq=head.batch_seq) is None:
                yield None
                return
            page.append((cursor, seg_end, head.batch_seq))
            cursor = seg_end + 1
            if len(page) >= 250:
                yield page
                page = []
            if cursor > end:
                if page:
                    yield page
                return
        if cursor > end:
            if page:
                yield page
        else:
            yield None

    def _evaluate_segment(self, session, key, start, end, batch_seq,
                          generation, evaluated, financial_done):
        fingerprint = self._checkpoints.verified_interval_fingerprint(
            session, key, start=start, end=end, batch_seq=batch_seq)
        if fingerprint is None:
            return f"unverified_batch:{start}-{end}"
        try:
            outcome = self._evaluator(
                session, key,
                VerifiedReadyInterval(start, end, batch_seq))
            financially = bool(outcome.outbox_intent_keys) \
                or outcome.no_transition
            result = self._checkpoints.advance_with_deposit(
                session, key, interval_start_agg_id=start,
                interval_end_agg_id=end, batch_seq=batch_seq,
                interval_fingerprint=fingerprint,
                generation=generation,
                result_writer=outcome.result_writer,
                financially_committed=financially,
                outbox_intent_keys=tuple(outcome.outbox_intent_keys),
                no_transition=outcome.no_transition)
        except Exception as exc:
            session.rollback()
            return f"evaluation_failed:{start}-{end}:{type(exc).__name__}"
        if result.outcome is AdvanceOutcome.ALREADY_RECORDED:
            session.rollback()
            return None
        if result.outcome is not AdvanceOutcome.ADVANCED:
            session.rollback()
            return f"{result.outcome.value}:{start}-{end}"
        session.commit()
        evaluated.append((start, end))
        if financially:
            financial_done.append((start, end))
        return None


# -- live boot wiring ----------------------------------------------------
def existing_financial_proof_provider(session_factory):
    """Financial proof from the existing evaluation-result rows.

    An interval whose evaluated action row covers it and which no
    transition row overlaps is proven no-transition from durable
    rows alone (``mark_financially_committed`` revalidates the
    evaluated row in its own transaction).  An interval with
    transition rows returns None: no durable link from an interval
    to its publication-outbox intent keys exists in the schema, so
    that proof stays a named ``financial_proof_pending`` hole --
    never assumed from a deposit or an outbox row's mere presence.
    """
    from capitalguard.infrastructure.db.models.evaluation_checkpoint \
        import EvaluationResult

    def proof(key, start, end):
        key = key.normalized()
        session = session_factory()
        try:
            base = (session.query(EvaluationResult.id)
                    .filter_by(venue=key.venue, market=key.market,
                               symbol=key.symbol)
                    .filter(EvaluationResult.agg_start <= end,
                            EvaluationResult.agg_end >= start))
            evaluated = base.filter(
                EvaluationResult.action == "evaluated",
                EvaluationResult.agg_start <= start,
                EvaluationResult.agg_end >= end).limit(1).first()
            transition = base.filter(
                EvaluationResult.action != "evaluated").limit(1).first()
            if evaluated is not None and transition is None:
                return ((), True)
            return None
        finally:
            session.close()

    return proof


def _skip_scan_scopes(session, model):
    """Scopes in one table by index skip-scan, streamed: one
    LIMIT 1 seek per scope over the (venue, market, symbol, ...)
    unique index, never a DISTINCT scan whose cost grows with
    rows per scope, and never a materialized scope set."""
    from sqlalchemy import tuple_

    columns = (model.venue, model.market, model.symbol)
    last = None
    while True:
        query = session.query(*columns)
        if last is not None:
            query = query.filter(tuple_(*columns) > last)
        row = query.order_by(*columns).limit(1).first()
        if row is None:
            return
        last = (row[0], row[1], row[2])
        venue, market, symbol = last
        if venue and market and symbol:
            yield CheckpointKey(
                str(venue), str(market),
                str(symbol)).normalized().scope


def iter_progress_scopes(session_factory):
    """Every scope with durable progress state, streamed in
    sorted order with cross-table dedupe by merge: memory is
    O(1) in scope count.  Union of batch heads, progress rows
    and evaluation markers.  Raises on database failure; the
    caller names it and retries bounded -- a partial scope
    stream must never pass as the whole resume (the wiring
    loop only completes after the stream exhausts)."""
    session = session_factory()
    try:
        streams = [_skip_scan_scopes(session, model)
                   for model in (MarketEventBatchHead,
                                 PathProgressCheckpoint,
                                 EvaluationCheckpoint)]
        previous = None
        for scope in heapq.merge(*streams):
            if scope != previous:
                previous = scope
                yield CheckpointKey(*scope)
    finally:
        session.close()


def discover_progress_scopes(session_factory) -> tuple:
    """Materialized form for tests/diagnostics; production boot
    streams via ``iter_progress_scopes``."""
    return tuple(iter_progress_scopes(session_factory))


def boot_resume_summary(reports) -> dict:
    """Owner-visible, JSON-safe summary of one boot resume.

    Bounds are the contiguous proven bound per point (``None`` =
    unknown/absent, never zero); blockers keep their named form so
    the owner sees exactly which scope stopped where and who owns
    the next step.  Internal diagnostics only -- feed/evidence gaps
    are owner-only and this summary is not a user surface."""
    summary = {}
    for scope, report in sorted(reports.items()):
        bounds = {}
        if report.snapshot is not None:
            for point in ProgressPoint:
                bounds[point.value] = report.snapshot.bound(point)
        summary[":".join(scope)] = {
            "generation": report.generation,
            "bounds": bounds,
            "evaluated": [list(i) for i in report.evaluated_intervals],
            "financially_committed": [
                list(i) for i in report.financially_committed_intervals],
            "already_recorded": [
                list(i) for i in report.already_recorded_intervals],
            "reconciled": list(report.reconciled),
            "blockers": list(report.blockers),
            "healing": list(getattr(report, "healing", ())),
            "degraded": any(_is_degraded_blocker(b)
                            for b in report.blockers),
        }
    return summary
