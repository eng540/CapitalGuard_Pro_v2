"""ق-9: completion of open simulations, the single owner of the completion write.

Phase definition (owner, 2026-12-15): an hourly sweep completes the simulation of open
recommendations nobody pressed, until closure; ONE owner performs completion; a per-cycle
cap; grouping by symbol and interval; a manual «إكمال المحاكاة» button runs the same path.

This service is that single owner: the hourly sweeper (simulation_completion_sweeper) and
the manual card action (_complete_sim_press in historical_forwarding_handler) both call
`complete_one`, and no other writer completes simulations. The completion itself reuses the
ONE evaluator, HistoricalMarketReplayService.replay_candles, resuming from the state the
stored events give (the same initial_state mechanism evaluate_follow_gap uses for its
read-only verdict) - but this path COMMITS, which is the point of the phase.

Counts only, no content. A provider failure fails the group, never the cycle.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from capitalguard.application.services.historical_signal_query_service import outside_public_channel_preview
from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError, HistoricalValidationReason
from capitalguard.infrastructure.db.models import (
    HistoricalCompletionAttempt, HistoricalMessageRevision, HistoricalRecommendationDraft,
    HistoricalSignal, HistoricalSignalEvent, HistoricalSignalMaterialization,
)

log = logging.getLogger(__name__)
CYCLE_CAP = 10            # per-cycle cap (owner definition): at most this many signals complete per sweep
CANDIDATE_POOL = 500      # newest signals examined per cycle to find the open ones (counts-only bound)
MARKET_UNPROVEN = "MARKET_UNPROVEN"
ENTRY_REJECTED = "ENTRY_REJECTED"  # fixed outcome code in the existing Q9 ledger, not a fill/close
INTERVAL = "1m"           # the evaluator's interval; grouping is by (symbol, interval) with interval fixed
ROUND_TIME_CAP_SECONDS = 60.0   # V5-03: one round stops starting new work once this much time has passed
# In-round scheduling bound (V5-03 unchanged): one group's market-data wait may never starve the
# round's other picks. A group whose fetch exceeds this slice is deferred with its case named and
# the round moves to the next group, so every picked group gets its fetch attempted within the cap.
GROUP_FETCH_BUDGET_SECONDS = 25.0
ATTEMPT_LIMIT_24H = 3           # V5-03: at most three completion attempts per item in any 24 hours
ATTEMPT_WINDOW = timedelta(hours=24)
# Rounds are hourly. A committed attempt younger than this is the same logical round - or an
# overlapping handoff after lock loss - and the later worker must refuse, not write again.
ROUND_MIN_SPACING = timedelta(minutes=55)
DEFERRED_DEADLINE = "DEFERRED_DEADLINE"   # audit outcome: picked but unreached before the round ended (marker ledgered)
DEFERRED_OWN_FETCH = "DEFERRED_OWN_FETCH"   # audit outcome: the signal's own group fetch hit the round deadline (no marker by design)
TRANSPORT_RETRY_DEFERRED = "TRANSPORT_RETRY_DEFERRED"   # audit outcome: the group's transport retry did not fit
# Durable ledger codes for deferrals (the ledger column is String(16), so the audit labels above
# map to these compact codes). A deferral is NOT an attempt: it never spends the 24h attempt
# budget and never triggers the round spacing. It exists so the next round reprioritizes on it.
LEDGER_DEFERRED = "DEFERRED"
LEDGER_RETRY_DEFERRED = "RETRY_DEFERRED"
REAL_ATTEMPT_OUTCOMES = ("OPEN", "CLOSED", ENTRY_REJECTED)   # a market check actually happened
DEFERRAL_LEDGER_OUTCOMES = (LEDGER_DEFERRED, LEDGER_RETRY_DEFERRED)
# Cross-worker round admission: a PostgreSQL advisory lock on a dedicated pooled connection,
# held for the whole sweep, so two overlapping sweeps (second process, restart overlap) can
# never admit the same work. It dies with the connection on a crash.
SWEEP_ADVISORY_LOCK_KEY = 782349177239
# Per-category admission lines name at most this many signal ids, then "+N more": bounded log volume.
ADMISSION_LINE_ID_BOUND = 50


class _RoundDeadlineReached(RuntimeError):
    """An automated sweep reached its limit before a new provider request."""


class _RoundTransportRetryDoesNotFit(RuntimeError):
    """Defer this group's uncompleted transport retry; later groups may still fit."""


class _GroupFetchBudgetExceeded(RuntimeError):
    """This group's own fetch spent its announced slice of the round; other groups still get theirs."""


def _hit_target_indices(events) -> set[int]:
    return {int(e.event_type[2:]) for e in events if e.event_type.startswith("TP") and e.event_type[2:].isascii() and e.event_type[2:].isdigit()}


def _terminal_reached(events, total_targets: int) -> bool:
    """A simulation is closed when the stop was touched or every target was hit (the evaluator's own terminal rule)."""
    if any(e.event_type == "SL" for e in events):
        return True
    return total_targets > 0 and len(_hit_target_indices(events)) >= total_targets


def entry_rejected_clause(signal_id):
    """The ledger entry is the Q9 disposition, independent of the attempt budget/window."""
    return select(HistoricalCompletionAttempt.id).where(
        HistoricalCompletionAttempt.signal_id == signal_id,
        HistoricalCompletionAttempt.outcome == ENTRY_REJECTED,
    ).exists()


def _entry_rejection(signal_id):
    return {"signal_id": signal_id, "status": ENTRY_REJECTED, "new_events": 0,
            "reason": HistoricalValidationReason.ENTRY_IMPLAUSIBLE.value}


def _starvation_key(signal_id, entry):
    """Within the deferred: a never-served signal outranks a served-then-redeferred one;
    ties go longest-waiting first (first deferral), then least-recently-served, then newest."""
    last_attempt, first_deferral, _last_deferral = entry
    if last_attempt is None:
        return (0, first_deferral, -signal_id)
    return (1, last_attempt, -signal_id)


def _service_order(picked: list, history: dict) -> list:
    """Order the admitted set by durable service history, most-starved first.

    A signal a previous round picked but never reached (a ledgered deferral newer than its last
    real attempt) leads, longest-waiting first; a signal with no ledger row at all (admitted for
    the first time) is next, newest first; an already-served signal waits behind them,
    least-recently-served first. This replaces the old hour-slot rotation: the rotation advanced
    one position per round regardless of who was actually deferred, so a signal near the lead
    could be re-served while a deferred one waited, and a fresh admission could shift the
    alignment entirely. The deferral ledger is what makes the priority deterministic across
    workers and restarts. First opportunity only: never a guarantee of a usable provider
    window, continued eligibility, or a future result.
    """
    def key(item):
        signal, _start, _market = item
        entry = history.get(signal.id, (None, None, None))
        last_attempt, _first_deferral, last_deferral = entry
        if last_deferral is not None and (last_attempt is None or last_deferral > last_attempt):
            return (0,) + _starvation_key(signal.id, entry)
        if last_attempt is None:
            return (1, None, -signal.id)
        return (2, last_attempt, -signal.id)

    return sorted(picked, key=key)


FOCUS_SIGNAL_LIMIT = 20   # bounded: at most this many focus ids are classified per round


def _focus_signal_ids() -> list[int]:
    """The optional owner-set focus list (diagnostics only). Malformed entries are skipped."""
    from capitalguard.config import settings

    ids = []
    for part in str(getattr(settings, "Q9_ADMISSION_FOCUS_SIGNAL_IDS", "") or "").split(","):
        part = part.strip()
        if len(part) <= 20 and part.isdecimal():
            ids.append(int(part))
    return ids[:FOCUS_SIGNAL_LIMIT]


class SimulationCompletionService:
    """Selects open simulations, completes them through the one evaluator, and reports counts."""

    def __init__(self, replay_service=None, clock=None):
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        self.replay = replay_service or HistoricalMarketReplayService()
        # Monotonic clock, injectable so the round cap is testable without sleeping.
        self._clock = clock or time.monotonic

    @staticmethod
    def _events(session, signal_id: int):
        return (
            session.query(HistoricalSignalEvent)
            .filter(HistoricalSignalEvent.signal_id == signal_id)
            .order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id)
            .all()
        )

    def _service_history(self, session, signal_ids, now: datetime):
        """(last real attempt, first deferral, last deferral) per signal inside the attempt window.

        The deferral memory has the same bound as the attempt budget (ATTEMPT_WINDOW) and the
        candidate scan below (CANDIDATE_POOL): a deferral older than 24 hours or a signal outside
        the newest candidates no longer claims priority.
        """
        window_start = self.replay._utc(now) - ATTEMPT_WINDOW
        real = HistoricalCompletionAttempt.outcome.in_(REAL_ATTEMPT_OUTCOMES)
        defer = HistoricalCompletionAttempt.outcome.in_(DEFERRAL_LEDGER_OUTCOMES)
        query = (
            select(
                HistoricalCompletionAttempt.signal_id,
                func.max(HistoricalCompletionAttempt.attempted_at).filter(real),
                func.min(HistoricalCompletionAttempt.attempted_at).filter(defer),
                func.max(HistoricalCompletionAttempt.attempted_at).filter(defer),
            )
            .where(HistoricalCompletionAttempt.attempted_at >= window_start)
            .group_by(HistoricalCompletionAttempt.signal_id)
        )
        if signal_ids is not None:
            query = query.where(HistoricalCompletionAttempt.signal_id.in_(signal_ids))
        return {signal_id: (last_attempt, first_deferral, last_deferral)
                for signal_id, last_attempt, first_deferral, last_deferral in session.execute(query).all()}

    def _classify_focus_signal(self, session, signal_id, *, picked_ids, admission, marker_ids):
        """One focus id's observed admission classification for this round's bounded scan.

        PICKED / TERMINAL / BUDGET_WAIT / MARKET_UNPROVEN come from the scan's own bookkeeping.
        CAP_UNPROCESSED means the scan saw the signal but the cohort cap filled before its turn -
        a capacity/order interaction, not an eligibility verdict. Only a focus id absent from all
        of those gets ONE bounded primary-key read to separate ENTRY_REJECTED (its disposition was
        logged when written) from NOT_IN_POOL (beyond the newest-CANDIDATE_POOL scan; eligibility
        never examined) and NOT_FOUND. No eligibility is guessed anywhere.
        """
        if signal_id in picked_ids:
            return "PICKED"
        for classification, key in (("TERMINAL", "terminal"), ("BUDGET_WAIT", "budget_wait"),
                                    ("MARKET_UNPROVEN", "unproven")):
            if signal_id in admission[key]:
                return classification
        if signal_id in admission["cap_unprocessed"]:
            return "CAP_UNPROCESSED"
        row = session.execute(
            select(HistoricalSignal.id, entry_rejected_clause(HistoricalSignal.id).label("rej"))
            .where(HistoricalSignal.id == signal_id, outside_public_channel_preview())
        ).one_or_none()
        if row is None:
            return "NOT_FOUND"
        return "ENTRY_REJECTED" if row.rej else "NOT_IN_POOL"

    def open_signals(self, session, *, cap: int = CYCLE_CAP, now: datetime | None = None):
        """Admit up to `cap` eligible signals whose simulation has no terminal outcome yet.

        Signals without an approved market are returned separately and do not take an evaluation slot.
        Open means: no SL, not all targets hit, and no durable entry rejection. A signal with no events can be open
        (nobody ever pressed it; the completion runs from its decision timestamp). A signal that
        already spent its attempt budget (ATTEMPT_LIMIT_24H real attempts inside the last 24 hours) waits
        for the budget to reopen: no expiry, no inferred outcome, just no repeated attempt.

        Admission order: a signal a previous round picked but never reached (ledgered deferral,
        same bounded memory as the budget) is admitted first, longest-waiting first, so cohort
        growth cannot push it out of the next round; the remaining slots keep the owner-defined
        newest-first order.

        Returns (picked, unproven, admission): admission names, per category and per signal id,
        why each candidate seen in the bounded scan was not admitted (rejected / terminal /
        budget wait / market unproven / never reached because the cap filled). Counts and ids
        only; nothing outside the scan is classified.
        """
        exhausted, deferred_first = set(), []
        if now is not None:
            window_start = self.replay._utc(now) - ATTEMPT_WINDOW
            rows = session.execute(
                select(HistoricalCompletionAttempt.signal_id, func.count())
                .where(HistoricalCompletionAttempt.attempted_at >= window_start,
                       HistoricalCompletionAttempt.outcome.in_(REAL_ATTEMPT_OUTCOMES))
                .group_by(HistoricalCompletionAttempt.signal_id)
            ).all()
            exhausted = {signal_id for signal_id, count in rows if count >= ATTEMPT_LIMIT_24H}
            for signal_id, entry in self._service_history(session, None, now).items():
                last_attempt, _first_deferral, last_deferral = entry
                if last_deferral is not None and (last_attempt is None or last_deferral > last_attempt):
                    deferred_first.append((_starvation_key(signal_id, entry), signal_id))
            deferred_first.sort()
        # One bounded scan as before (same rows, same order, same filter): durably rejected
        # signals never consume pool slots; their disposition was logged when it was written.
        # Nothing outside this scan is seen: candidates beyond the newest CANDIDATE_POOL and
        # rejected signals are never classified here.
        candidates = session.scalars(
            select(HistoricalSignal).where(outside_public_channel_preview(), ~entry_rejected_clause(HistoricalSignal.id))
            .order_by(HistoricalSignal.id.desc()).limit(CANDIDATE_POOL)
        ).all()
        by_id = {signal.id: signal for signal in candidates}
        ordered = [by_id.pop(signal_id) for _key, signal_id in deferred_first if signal_id in by_id]
        ordered.extend(signal for signal in candidates if signal.id in by_id)
        picked, unproven = [], []
        excluded = {"TERMINAL": [], "BUDGET_WAIT": []}
        processed_to = 0
        for index, signal in enumerate(ordered):
            processed_to = index + 1
            if signal.id in exhausted:
                excluded["BUDGET_WAIT"].append(signal.id)
                continue
            events = self._events(session, signal.id)
            if _terminal_reached(events, len(signal.targets or [])):
                excluded["TERMINAL"].append(signal.id)
                continue
            market = self.replay._fetch_market(signal)
            if not market:
                unproven.append(signal.id)
                continue
            last_ts = events[-1].event_timestamp if events else signal.decision_timestamp
            picked.append((signal, self.replay._utc(last_ts), market))
            if len(picked) >= cap:
                break
        # Signals past the break were never admission-checked this round because the cohort
        # cap filled first; that is a capacity/order interaction, not a disqualification -
        # eligibility is unknown for them, and a marker among them only means the cap filled
        # with earlier-ordered markers first.
        cap_unprocessed = [signal.id for signal in ordered[processed_to:]]
        marker_ids = {signal_id for _key, signal_id in deferred_first}
        admission = {
            "terminal": excluded["TERMINAL"],
            "budget_wait": excluded["BUDGET_WAIT"],
            "unproven": list(unproven),
            "cap_unprocessed": cap_unprocessed,
            "cap_unprocessed_marker": [signal_id for signal_id in cap_unprocessed if signal_id in marker_ids],
            "marker_picked": [signal.id for signal, _start, _market in picked if signal.id in marker_ids],
            # Every current marker in the deferral window (already loaded), including any whose
            # signal sits outside the scan: a NOT_IN_POOL focus line must not imply marker absence.
            "marker_ids": sorted(marker_ids),
        }
        return picked, unproven, admission

    def _has_explicit_market_at_decision(self, session, signal, market):
        """Verify the original source revision, not a current market column or an inferred label."""
        from .claimed_post_time import SOURCE_FORWARD
        from .historical_ai_first_adapter import stated_market

        root, revision, draft = HistoricalSignalMaterialization, HistoricalMessageRevision, HistoricalRecommendationDraft
        roots = session.execute(
            select(root, revision, draft)
            .join(revision, revision.id == root.revision_id).join(draft, draft.id == root.draft_id)
            .where(root.signal_id == signal.id, root.related_materialization_id.is_(None)).limit(2)
        ).all()
        if len(roots) != 1:
            return False
        original, source, accepted = roots[0]
        decision = self.replay._utc(signal.decision_timestamp)
        provenance = original.provenance_json
        if (original.evidence_id != signal.evidence_id or source.evidence_id != signal.evidence_id
                or accepted.revision_id != source.id or accepted.status != 'ACCEPTED'
                or accepted.draft_kind != 'NEW_RECOMMENDATION' or original.materialization_kind != 'NEW_RECOMMENDATION'
                or source.revision_number != 1 or source.source_timestamp is None
                or self.replay._utc(source.source_timestamp) != decision
                or self.replay._utc(original.source_timestamp) != decision
                or (source.source_edit_date is not None and self.replay._utc(source.source_edit_date) > decision)
                or not isinstance(provenance, dict) or provenance.get('decision_time_source') != SOURCE_FORWARD):
            return False
        chain = accepted.evidence_chain_json
        projection = chain.get('semantic_materialization') if isinstance(chain, dict) else None
        if not isinstance(projection, dict) or projection.get('status') != 'SUCCESS':
            return False
        resolution, canonical = projection.get('market_resolution'), projection.get('canonical')
        if (not isinstance(resolution, dict) or not isinstance(canonical, dict)
                or resolution.get('source') != 'EXPLICIT' or resolution.get('stated_in') not in ('TEXT', 'CAPTION')
                or resolution.get('note') or projection.get('conflicting_fields')
                or 'market' in (projection.get('image_disagreement') or [])
                or str(resolution.get('value') or '').upper() != market
                or str(canonical.get('market') or '').upper() != market):
            return False
        # The projection is not authority by itself. The immutable source text on that exact
        # original revision must independently name this one market, not both or neither.
        return stated_market(source.raw_text) == market

    @staticmethod
    def _allows_spot_fallback(signal, market):
        return not signal.market and str(market).upper() == "FUTURES"

    def _fetch_gap(self, session, signal, *, start: datetime, end: datetime, provider=None):
        """Fetch the gap candles with the replay service's own series decision (its market, SPOT fallback)."""
        if provider is None:
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
            provider = BinanceHistoricalOhlcvProvider()
        fetch_args = dict(
            asset=self.replay._provider_symbol(signal), interval=INTERVAL,
            start=self.replay._utc(start), end=self.replay._utc(end), limit=1500,
        )
        market = self.replay._fetch_market(signal)
        if not market:
            raise ValueError("Completion requires a proven or explicitly assumed market")
        primary_error = None
        candles = []
        try:
            candles, _endpoint = provider.fetch(market=market, **fetch_args)
        except Exception as exc:
            from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
            if not isinstance(exc, HistoricalMarketProviderError):
                raise
            primary_error = exc
        # The replay service's own fallback (replay_from_binance): an unset market retries on SPOT,
        # whether the primary failed or returned nothing.
        if (primary_error is not None or not candles) and self._allows_spot_fallback(signal, market):
            candles, _endpoint = provider.fetch(market="SPOT", **fetch_args)
        elif primary_error is not None:
            raise primary_error
        return list(candles or [])

    def complete_one(self, session, *, signal_id: int, now: datetime, candles=None, provider=None,
                     ledger_attempt: bool = False, sweep_evidence: dict | None = None) -> dict:
        """Complete one signal's simulation up to `now`, committing the new events. Row-locked: concurrent
        sweep/manual presses serialize, and the second one sees the terminal state and no-ops.

        With ledger_attempt=True (the sweep path) the attempt budget is enforced HERE, inside the
        row-locked transaction that also writes the events and the ledger row: even if the round's
        advisory lock is lost mid-cycle and a takeover worker already committed an attempt, this
        worker sees it under the row lock and refuses instead of double-writing. The check is on
        committed ledger rows, so it holds across processes and restarts; the advisory lock remains
        the cooperative fast path that keeps overlapping workers from fetching at all. The manual
        press (ledger_attempt=False) is not budgeted. Both paths persist a confirmed entry rejection once.
        A visit with no new candles evaluates nothing and is not an attempt: no ledger row."""
        from capitalguard.application.services.adaptive_historical_replay import LifecycleState

        locked = (
            session.query(HistoricalSignal)
            .filter(HistoricalSignal.id == signal_id, outside_public_channel_preview())
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if locked is None:
            return {"signal_id": signal_id, "status": "MISSING", "new_events": 0}
        if session.scalar(select(entry_rejected_clause(signal_id))):
            return _entry_rejection(signal_id)
        signal, _entry, stop, levels = self.replay._signal_levels(session, signal_id)
        events = self._events(session, signal_id)
        if _terminal_reached(events, len(levels)):
            return {"signal_id": signal_id, "status": "ALREADY_CLOSED", "new_events": 0}
        # Check under the writer's lock even for grouped candles supplied by the sweep.
        if not self.replay._fetch_market(signal):
            return {"signal_id": signal_id, "status": MARKET_UNPROVEN, "new_events": 0}
        if ledger_attempt:
            window_start = self.replay._utc(now) - ATTEMPT_WINDOW
            recent = (
                session.query(HistoricalCompletionAttempt)
                .filter(HistoricalCompletionAttempt.signal_id == signal_id,
                        HistoricalCompletionAttempt.attempted_at >= window_start,
                        HistoricalCompletionAttempt.outcome.in_(REAL_ATTEMPT_OUTCOMES))
                .all()
            )
            if len(recent) >= ATTEMPT_LIMIT_24H:
                return {"signal_id": signal_id, "status": "BUDGET_EXHAUSTED", "new_events": 0}
            if recent and self.replay._utc(now) - max(a.attempted_at for a in recent) < ROUND_MIN_SPACING:
                return {"signal_id": signal_id, "status": "ROUND_ALREADY_ATTEMPTED", "new_events": 0}
        if events:
            hit = _hit_target_indices(events)
            activated = bool(hit) or any(e.event_type == "ACTIVATED" for e in events)
            state = LifecycleState(
                activated=activated, hit_target_indices=frozenset(hit),
                remaining_target_indices=frozenset(set(range(1, len(levels) + 1)) - hit),
                current_stop=stop,
                lifecycle_state="ACTIVE_POSITION" if activated else "PENDING_ORDER",
                last_processed_timestamp=self.replay._utc(events[-1].event_timestamp),
            )
            start = state.last_processed_timestamp
        else:
            state = LifecycleState(
                activated=False, hit_target_indices=frozenset(),
                remaining_target_indices=frozenset(range(1, len(levels) + 1)),
                current_stop=stop, lifecycle_state="PENDING_ORDER", last_processed_timestamp=None,
            )
            start = self.replay._utc(signal.decision_timestamp)
        if candles is None:
            candles = self._fetch_gap(session, signal, start=start, end=now, provider=provider)
        # A persisted event excludes its entire minute. A first run instead
        # admits a complete candle opening exactly on the decision boundary.
        if events:
            gap = [c for c in candles if self.replay._utc(c.open_time) > start]
        else:
            gap = [c for c in candles if self.replay._utc(c.open_time) >= start]
        if not gap:
            return {"signal_id": signal_id, "status": "OPEN", "new_events": 0}
        # Only the typed pre-fill price guard can produce this terminal disposition. An assumed
        # market or an unlabelled/mismatched series is not sufficient evidence for a durable refusal.
        market = str(signal.market or "").upper()
        proven_series = not events and market in {"FUTURES", "SPOT"} and all(
            str(c.market or "").upper() == market
            and str(c.asset or "").upper() == self.replay._provider_symbol(signal).upper()
            for c in gap
        )
        try:
            with session.begin_nested():
                new_events = self.replay.replay_candles(
                    session, signal_id=signal_id, candles=gap, replay_end=now, interval=INTERVAL,
                    fetched_at=now, initial_state=state,
                )
        except HistoricalSignalValidationError as exc:
            if exc.reason is not HistoricalValidationReason.ENTRY_IMPLAUSIBLE or not proven_series:
                raise
            explicit_market = self._has_explicit_market_at_decision(session, signal, market)
            if sweep_evidence is not None:
                sweep_evidence["explicit_market"] = "PROVEN" if explicit_market else "NOT_PROVEN"
            if not explicit_market:
                raise
            # Undo evaluator work, keep the outer signal lock, then commit only the fixed audit
            # outcome with the existing caller's transaction. No candle, execution or ranking event.
            session.add(HistoricalCompletionAttempt(signal_id=signal_id, attempted_at=now,
                                                     outcome=ENTRY_REJECTED))
            session.flush()
            return _entry_rejection(signal_id)
        closed = _terminal_reached(self._events(session, signal_id), len(levels))
        status = "CLOSED" if closed else "OPEN"
        if ledger_attempt:
            session.add(HistoricalCompletionAttempt(signal_id=signal_id, attempted_at=now, outcome=status))
        return {"signal_id": signal_id, "status": status, "new_events": len(new_events)}

    def sweep(self, session, *, now: datetime, provider=None, cap: int = CYCLE_CAP,
              audit_records: list | None = None) -> list[dict]:
        """One hourly cycle: the newest `cap` open simulations, grouped by (symbol, interval) so one fetch
        serves every signal of the same series, each completed in its own transaction.

        Round bounds (V5-03): one attempt per item per round is inherent; an item's attempt is
        recorded only when its own transaction commits, so a provider failure never burns budget;
        no item is retried inside the round; and once the round is ROUND_TIME_CAP_SECONDS old the
        sweep stops starting new work - provider waits already in flight are honored, never cut.

        Fair scheduling (2026-12-16): a picked signal the round never reached is ledgered as a
        deferral (a durable, non-budgeted disposition) and the next round's admission and
        execution order put ledgered-deferred signals first, so a picked signal cannot be
        deferred round after round without its market check while fresher work goes ahead.
        Deferral evidence names the case explicitly: DEFERRED_OWN_FETCH (the signal's own group
        fetch consumed the round; marker=NONE, never ledgered) versus DEFERRED_DEADLINE /
        TRANSPORT_RETRY_DEFERRED (marker=STORED only after the durable commit returned, or
        COMMIT_UNCONFIRMED when the commit raised - never claimed absent).
        The manual button calls complete_one directly: an explicit authorized request (the batch
        owner's own card, enforced by the caller's ownership check), unbounded by the sweep budget
        and never ledgered here.

        Cross-worker admission: the whole round runs under one advisory lock held on a dedicated
        pooled connection (SWEEP_ADVISORY_LOCK_KEY), because per-item commits can hand the
        session's own connection back to the pool. A second overlapping sweep - another process,
        or a restart overlap - admits nothing and touches nothing; the lock dies with the
        connection if the worker crashes, so the next round can start.
        """
        now = self.replay._utc(now)
        # The round lock lives on its own pooled connection, held for the whole sweep: the
        # per-item commits may return the session's connection to the pool, which would orphan
        # a session-level lock on it. A crashed worker's connection dies and releases the lock.
        lock_conn = session.get_bind().raw_connection()
        try:
            cur = lock_conn.cursor()
            cur.execute("SELECT pg_try_advisory_lock(%s)", (SWEEP_ADVISORY_LOCK_KEY,))
            got = cur.fetchone()[0]
            if not got:
                log.info("q9 sweep: another worker holds the round; this one admits nothing")
                return []
            try:
                return self._sweep_locked(session, now=now, provider=provider, cap=cap, audit_records=audit_records)
            finally:
                try:
                    unlock = lock_conn.cursor()
                    unlock.execute("SELECT pg_advisory_unlock(%s)", (SWEEP_ADVISORY_LOCK_KEY,))
                except Exception as exc:   # a dead connection releases the lock itself
                    log.warning("q9 sweep: advisory unlock failed: %s", type(exc).__name__)
        finally:
            lock_conn.close()

    def _sweep_locked(self, session, *, now: datetime, provider=None, cap: int = CYCLE_CAP,
                      audit_records: list | None) -> list[dict]:
        round_started = self._clock()

        def assert_time_remains():
            if self._clock() - round_started >= ROUND_TIME_CAP_SECONDS:
                raise _RoundDeadlineReached()

        def require_retry_time(delay):
            remaining = ROUND_TIME_CAP_SECONDS - (self._clock() - round_started)
            if delay >= remaining:
                raise _RoundTransportRetryDoesNotFit()

        default_provider = provider is None
        if default_provider:
            from capitalguard.infrastructure.market.binance_client import BinanceClient
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
        picked, unproven, admission = self.open_signals(session, cap=cap, now=now)
        round_at = now.isoformat()
        picked_ids = [signal.id for signal, _, _ in picked]
        if audit_records is not None:
            audit_records.append(("q9 selection: round=%s picked=%s", round_at,
                                  ",".join(map(str, picked_ids)) or "none"))

            def _id_list(ids):
                shown = ",".join(map(str, ids[:ADMISSION_LINE_ID_BOUND]))
                return f"{shown} (+{len(ids) - ADMISSION_LINE_ID_BOUND} more)" if len(ids) > ADMISSION_LINE_ID_BOUND else shown

            # Named, verifiable admission diagnostics for the bounded scan only: why each seen
            # candidate was not admitted. Candidates outside the newest CANDIDATE_POOL are never
            # seen and never classified. Ids and category codes only, same operational audience.
            for category, ids in (("TERMINAL", admission["terminal"]),
                                  ("BUDGET_WAIT", admission["budget_wait"]),
                                  ("MARKET_UNPROVEN", admission["unproven"])):
                if ids:
                    audit_records.append(("q9 admission: round=%s excluded=%s signals=%s",
                                          round_at, category, _id_list(ids)))
            if admission["marker_picked"]:
                # Which admitted picks carried a deferral marker this round (ids only, same
                # bounded list). The selection line itself stays byte-identical.
                audit_records.append(("q9 admission: round=%s marker_picked=%s",
                                      round_at, _id_list(admission["marker_picked"])))
            if admission["cap_unprocessed"]:
                audit_records.append(("q9 admission: round=%s not_admitted=CAP_UNPROCESSED signals=%s marker_signals=%s",
                                      round_at, _id_list(admission["cap_unprocessed"]),
                                      _id_list(admission["cap_unprocessed_marker"]) or "none"))
            marker_id_set = set(admission["marker_ids"])
            for focus_id in _focus_signal_ids():
                classification = self._classify_focus_signal(
                    session, focus_id, picked_ids=set(picked_ids), admission=admission,
                    marker_ids=marker_id_set)
                audit_records.append(("q9 admission focus: round=%s signal=%d classification=%s marker=%s",
                                      round_at, focus_id, classification,
                                      "CURRENT" if focus_id in marker_id_set else "NONE"))
        recorded: set[int] = set()
        fetched: set[int] = set()
        # Per-stage attribution: the round's cumulative seconds in market-data fetches versus
        # per-item evaluation/commits. Every evidence line carries the split, so a deferred
        # signal's line names the phase the round was consumed in (stage=FETCH when no candles
        # for its series ever arrived, stage=COMPLETE when its fetch landed but the round ended before its evaluation). Timings only.
        elapsed = {"fetch": 0.0, "eval": 0.0}

        def observe(signal_id, explicit_market, outcome, stage, marker=None):
            recorded.add(signal_id)
            if audit_records is not None:
                # marker is only meaningful on deferral outcomes and is reported strictly after
                # the durable-commit result is known: STORED (commit returned), COMMIT_UNCONFIRMED
                # (the commit raised - the row may still be durable, so absence is never claimed),
                # NONE (no marker write by design). A prior round's durable marker is unaffected
                # either way; this field reports THIS round's write only.
                marker_field = f" marker={marker}" if marker is not None else ""
                audit_records.append((
                    "q9 evidence: round=%s signal=%d explicit_market=%s outcome=%s stage=%s fetch_s=%.1f eval_s=%.1f"
                    + marker_field,
                    round_at, signal_id, explicit_market, outcome, stage,
                    elapsed["fetch"], elapsed["eval"]))

        def record_deferrals(signal_ids, outcome):
            """Durable, non-budgeted deferral disposition: what the next round reprioritizes on.

            Written only by this sweep (the completion owner); the manual press never ledgers a
            deferral, and these rows never feed the attempt budget or the round spacing.
            Returns True only when the commit returned; on a raised commit the row may still be
            durable (lost acknowledgment), so False means UNCONFIRMED, never proven absent.
            """
            for deferred_id in signal_ids:
                session.add(HistoricalCompletionAttempt(signal_id=deferred_id, attempted_at=now, outcome=outcome))
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                log.warning("q9 sweep: deferral ledger commit unconfirmed: %s", type(exc).__name__)
                return False
            return True

        history = self._service_history(session, picked_ids, now)
        groups: dict[tuple[str, str, bool], list] = {}
        for signal, start, stated_or_assumed_market in _service_order(picked, history):
            market = str(stated_or_assumed_market).upper()
            key = (self.replay._provider_symbol(signal), market, self._allows_spot_fallback(signal, market))
            groups.setdefault(key, []).append((signal, start))
        results = [{"signal_id": signal_id, "status": MARKET_UNPROVEN, "new_events": 0}
                   for signal_id in unproven]
        # Cheapest window first: the group whose earliest start is newest is served before a group
        # whose fetch must page a long history, so a slow group can never starve the cheap ones.
        ordered_groups = sorted(groups.items(), key=lambda kv: min(start for _s, start in kv[1]), reverse=True)
        for (_symbol, _market, _fallback), items in ordered_groups:
            if self._clock() - round_started >= ROUND_TIME_CAP_SECONDS:
                break   # round budget spent: the rest wait for the next cycle, untouched
            earliest = min(start for _signal, start in items)
            fetch_started = self._clock()
            if default_provider:
                # Only automated Q9 has these deadlines. The same paginator and venue gate remain in
                # charge; the per-group budget is checked before every page, mid-fetch.
                def assert_fetch_budget(_started=fetch_started):
                    if self._clock() - _started >= GROUP_FETCH_BUDGET_SECONDS:
                        raise _GroupFetchBudgetExceeded()
                provider = BinanceHistoricalOhlcvProvider(client=BinanceClient(
                    before_ohlcv_send=lambda: (assert_time_remains(), assert_fetch_budget()),
                    before_ohlcv_transport_retry=require_retry_time,
                ))
            try:
                candles = self._fetch_gap(session, items[0][0], start=earliest, end=now, provider=provider)
            except _GroupFetchBudgetExceeded:
                elapsed["fetch"] += self._clock() - fetch_started
                # The group announced its slice is spent: no partial replay, no attempt charged, no
                # deferral priority - and the round moves on instead of starving the other groups.
                log.info("q9 sweep: group fetch budget spent for %s/%s; group deferred, round continues", _symbol, _market)
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", DEFERRED_OWN_FETCH, "FETCH", "NONE")
                continue
            except _RoundTransportRetryDoesNotFit:
                elapsed["fetch"] += self._clock() - fetch_started
                # This fetch did not finish. Do not replay a partial prefix or charge a budget slot.
                stored = record_deferrals([item.id for item, _ in items], LEDGER_RETRY_DEFERRED)
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", TRANSPORT_RETRY_DEFERRED, "FETCH",
                            "STORED" if stored else "COMMIT_UNCONFIRMED")
                continue
            except _RoundDeadlineReached:
                elapsed["fetch"] += self._clock() - fetch_started
                # Do not replay a truncated window, charge an attempt, or switch markets. This
                # group's own fetch consumed the round: said explicitly (DEFERRED_OWN_FETCH,
                # marker=NONE), and it earns no deferral priority - the signals that never got
                # any budget lead next.
                log.info("q9 sweep: round deadline reached before market-data request; remaining work deferred")
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", DEFERRED_OWN_FETCH, "FETCH", "NONE")
                break
            except Exception as exc:
                elapsed["fetch"] += self._clock() - fetch_started
                log.warning("q9 sweep: provider failed for %s/%s: %s", _symbol, _market, type(exc).__name__)
                results.extend({"signal_id": s.id, "status": "PROVIDER_FAILED", "new_events": 0} for s, _st in items)
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", "PROVIDER_FAILED", "FETCH")
                continue
            elapsed["fetch"] += self._clock() - fetch_started
            fetched.update(item.id for item, _ in items)
            for signal, start in items:
                if self._clock() - round_started >= ROUND_TIME_CAP_SECONDS:
                    break
                signal_id = signal.id  # retain the ID before commit/rollback can expire the row
                sweep_evidence = {"explicit_market": "NOT_CHECKED"}
                commit_started = False
                item_started = self._clock()
                try:
                    result = self.complete_one(
                        session, signal_id=signal_id, now=now, candles=candles, ledger_attempt=True,
                        sweep_evidence=sweep_evidence)
                    commit_started = True
                    session.commit()
                    results.append(result)
                    audit_outcome = result["status"]
                except Exception as exc:
                    session.rollback()
                    reason = exc.reason if isinstance(exc, HistoricalSignalValidationError) else None
                    reason_field = f" reason={reason.value}" if isinstance(reason, HistoricalValidationReason) else ""
                    log.warning("q9 sweep: completion failed for signal %s: %s%s", signal_id, type(exc).__name__, reason_field)
                    results.append({"signal_id": signal_id, "status": "FAILED", "new_events": 0})
                    audit_outcome = "COMMIT_UNCONFIRMED" if commit_started else "FAILED"
                finally:
                    elapsed["eval"] += self._clock() - item_started
                observe(signal_id, sweep_evidence["explicit_market"], audit_outcome, "COMPLETE")
        remaining = [signal_id for signal_id in picked_ids if signal_id not in recorded]
        if remaining:
            stored = record_deferrals(remaining, LEDGER_DEFERRED)
            for signal_id in remaining:
                observe(signal_id, "NOT_CHECKED", DEFERRED_DEADLINE,
                        "COMPLETE" if signal_id in fetched else "FETCH",
                        "STORED" if stored else "COMMIT_UNCONFIRMED")
        return results
