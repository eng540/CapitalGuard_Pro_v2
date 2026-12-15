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
ATTEMPT_LIMIT_24H = 3           # V5-03: at most three completion attempts per item in any 24 hours
ATTEMPT_WINDOW = timedelta(hours=24)
# Rounds are hourly. A committed attempt younger than this is the same logical round - or an
# overlapping handoff after lock loss - and the later worker must refuse, not write again.
ROUND_MIN_SPACING = timedelta(minutes=55)
# Cross-worker round admission: a PostgreSQL advisory lock on a dedicated pooled connection,
# held for the whole sweep, so two overlapping sweeps (second process, restart overlap) can
# never admit the same work. It dies with the connection on a crash.
SWEEP_ADVISORY_LOCK_KEY = 782349177239


class _RoundDeadlineReached(RuntimeError):
    """An automated sweep reached its limit before a new provider request."""


class _RoundTransportRetryDoesNotFit(RuntimeError):
    """Defer this group's uncompleted transport retry; later groups may still fit."""


def _hit_target_indices(events) -> set[int]:
    return {int(e.event_type[2:]) for e in events if e.event_type.startswith("TP") and e.event_type[2:].isdigit()}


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


def _hourly_execution_order(picked: list, now: datetime) -> list:
    """Rotate precedence only within the admitted set, including the leader of a shared fetch.

    New rounds must not restart at the same candidate when a prior group exhausted the round.
    The UTC hourly slot keeps this deterministic across workers/restarts without a mutable cursor.
    This grants first opportunity over consecutive hourly rounds with a stable cohort, not a
    guarantee of a usable provider window, continued eligibility, or a future result.
    """
    if len(picked) < 2:
        return picked
    first = (int(now.timestamp()) // 3600) % len(picked)
    return picked[first:] + picked[:first]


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

    def open_signals(self, session, *, cap: int = CYCLE_CAP, now: datetime | None = None):
        """Admit the newest `cap` eligible signals whose simulation has no terminal outcome yet.

        Signals without an approved market are returned separately and do not take an evaluation slot.
        Open means: no SL, not all targets hit, and no durable entry rejection. A signal with no events can be open
        (nobody ever pressed it; the completion runs from its decision timestamp). A signal that
        already spent its attempt budget (ATTEMPT_LIMIT_24H attempts inside the last 24 hours) waits
        for the budget to reopen: no expiry, no inferred outcome, just no repeated attempt.
        """
        exhausted = set()
        if now is not None:
            window_start = self.replay._utc(now) - ATTEMPT_WINDOW
            rows = session.execute(
                select(HistoricalCompletionAttempt.signal_id, func.count())
                .where(HistoricalCompletionAttempt.attempted_at >= window_start)
                .group_by(HistoricalCompletionAttempt.signal_id)
            ).all()
            exhausted = {signal_id for signal_id, count in rows if count >= ATTEMPT_LIMIT_24H}
        candidates = session.scalars(
            select(HistoricalSignal).where(~entry_rejected_clause(HistoricalSignal.id))
            .order_by(HistoricalSignal.id.desc()).limit(CANDIDATE_POOL)
        ).all()
        picked, unproven = [], []
        for signal in candidates:
            if signal.id in exhausted:
                continue
            events = self._events(session, signal.id)
            if _terminal_reached(events, len(signal.targets or [])):
                continue
            market = self.replay._fetch_market(signal)
            if not market:
                unproven.append(signal.id)
                continue
            last_ts = events[-1].event_timestamp if events else signal.decision_timestamp
            picked.append((signal, self.replay._utc(last_ts), market))
            if len(picked) >= cap:
                break
        return picked, unproven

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
            .filter(HistoricalSignal.id == signal_id)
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
                        HistoricalCompletionAttempt.attempted_at >= window_start)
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

        if provider is None:
            from capitalguard.infrastructure.market.binance_client import BinanceClient
            from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider

            # Only automated Q9 has this deadline. The same paginator and venue gate remain in charge.
            provider = BinanceHistoricalOhlcvProvider(client=BinanceClient(
                before_ohlcv_send=assert_time_remains, before_ohlcv_transport_retry=require_retry_time,
            ))
        picked, unproven = self.open_signals(session, cap=cap, now=now)
        round_at = now.isoformat()
        picked_ids = [signal.id for signal, _, _ in picked]
        if audit_records is not None:
            audit_records.append(("q9 selection: round=%s picked=%s", round_at,
                                  ",".join(map(str, picked_ids)) or "none"))
        recorded = set()

        def observe(signal_id, explicit_market, outcome):
            if audit_records is not None:
                audit_records.append(("q9 evidence: round=%s signal=%d explicit_market=%s outcome=%s",
                                      round_at, signal_id, explicit_market, outcome))
                recorded.add(signal_id)

        groups: dict[tuple[str, str, bool], list] = {}
        for signal, start, stated_or_assumed_market in _hourly_execution_order(picked, now):
            market = str(stated_or_assumed_market).upper()
            key = (self.replay._provider_symbol(signal), market, self._allows_spot_fallback(signal, market))
            groups.setdefault(key, []).append((signal, start))
        results = [{"signal_id": signal_id, "status": MARKET_UNPROVEN, "new_events": 0}
                   for signal_id in unproven]
        for (_symbol, _market, _fallback), items in groups.items():
            if self._clock() - round_started >= ROUND_TIME_CAP_SECONDS:
                break   # round budget spent: the rest wait for the next cycle, untouched
            earliest = min(start for _signal, start in items)
            try:
                candles = self._fetch_gap(session, items[0][0], start=earliest, end=now, provider=provider)
            except _RoundTransportRetryDoesNotFit:
                # This fetch did not finish. Do not replay a partial prefix or charge a budget slot.
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", "TRANSPORT_RETRY_DEFERRED")
                continue
            except _RoundDeadlineReached:
                # Do not replay a truncated window, charge an attempt, or switch markets.
                log.info("q9 sweep: round deadline reached before market-data request; remaining work deferred")
                break
            except Exception as exc:
                log.warning("q9 sweep: provider failed for %s/%s: %s", _symbol, _market, type(exc).__name__)
                results.extend({"signal_id": s.id, "status": "PROVIDER_FAILED", "new_events": 0} for s, _st in items)
                for item, _ in items:
                    observe(item.id, "NOT_CHECKED", "PROVIDER_FAILED")
                continue
            for signal, start in items:
                if self._clock() - round_started >= ROUND_TIME_CAP_SECONDS:
                    break
                signal_id = signal.id  # retain the ID before commit/rollback can expire the row
                sweep_evidence = {"explicit_market": "NOT_CHECKED"}
                commit_started = False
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
                observe(signal_id, sweep_evidence["explicit_market"], audit_outcome)
        for signal_id in picked_ids:
            if signal_id not in recorded:
                observe(signal_id, "NOT_CHECKED", "DEFERRED_DEADLINE")
        return results
