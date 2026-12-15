"""Database-backed shared provider-throttle gate.

One singleton row holds the instant before which no historical market-data request may
start. Writes commit in their own session so the gate survives caller rollbacks, restarts
and other workers. Never stores payloads - only the wait and its coarse reason class.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

GATE_ROW_ID = 1

# Process-local fallback: when the durable write fails, the process that OBSERVED the
# provider's wait still honors it here. Never shared with other workers and never
# presented as durable; a read failure without a local observation fails CLOSED.
_LOCAL_NOT_BEFORE = None


class ProviderThrottleUnavailable(RuntimeError):
    """The shared cooldown state could not be read; callers must defer, not send."""


def _is_missing_table(exc) -> bool:
    """True only when the gate TABLE itself is absent (no wait could have been persisted)."""
    current = exc
    while current is not None:
        sqlstate = getattr(current, "sqlstate", None)
        if sqlstate == "42P01":   # PostgreSQL undefined_table
            return True
        current = getattr(current, "orig", None) or getattr(current, "__cause__", None)
    return "no such table" in str(exc).lower()   # SQLite


from contextlib import contextmanager


class ProviderThrottleStore:
    def __init__(self, clock=None, session_factory=None, allow_missing_table=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # Independent sessions by default (uow); tests inject the disposable-PG factory.
        self._session_factory = session_factory
        # Fail-closed is the default everywhere, including a missing gate table: a schema or
        # routing error is not proof that no cooldown exists. The ONLY way to allow a missing
        # table is this constructor argument, passed by test fixtures in code - there is no
        # environment variable or config a deployment could set to weaken the gate.
        self._allow_missing_table = bool(allow_missing_table)

    @contextmanager
    def _session(self):
        if self._session_factory is not None:
            session = self._session_factory()
            try:
                yield session
            finally:
                session.close()
            return
        from capitalguard.infrastructure.db.uow import session_scope
        with session_scope() as session:
            yield session

    def throttled_until(self) -> datetime | None:
        """The active wait's end (durable row and this process's own observed fallback), or
        None when no wait is active. A read failure with no local observation raises
        ProviderThrottleUnavailable: callers must defer rather than send blind."""
        from capitalguard.infrastructure.db.models import ProviderThrottle
        now = self._clock()
        try:
            with self._session() as session:
                row = session.get(ProviderThrottle, GATE_ROW_ID)
                durable = None
                if row is not None and row.not_before is not None:
                    durable = row.not_before
                    if durable.tzinfo is None:
                        durable = durable.replace(tzinfo=timezone.utc)
        except Exception as exc:
            if _is_missing_table(exc) and self._allow_missing_table:
                # Explicit test-fixture opt-out only: a fixture database without the gate table
                # cannot hold a persisted wait, so the gate is open for this process alone.
                if _LOCAL_NOT_BEFORE is not None and _LOCAL_NOT_BEFORE > now:
                    return _LOCAL_NOT_BEFORE
                return None
            if _LOCAL_NOT_BEFORE is not None and _LOCAL_NOT_BEFORE > now:
                log.warning("provider throttle read failed; honoring this process's observed wait: %s", type(exc).__name__)
                return _LOCAL_NOT_BEFORE
            raise ProviderThrottleUnavailable("provider throttle state unreadable") from exc
        candidates = [durable] if durable else []
        if _LOCAL_NOT_BEFORE is not None:
            candidates.append(_LOCAL_NOT_BEFORE)
        until = max(candidates) if candidates else None
        return until if until is not None and until > now else None

    def remaining_seconds(self) -> float | None:
        """Seconds left on the active wait, on the store's own clock; None when open."""
        until = self.throttled_until()
        return None if until is None else max(0.0, (until - self._clock()).total_seconds())

    def record_wait(self, seconds: float, reason: str) -> datetime:
        """Extend the gate to now + seconds (never backwards) and commit independently.

        Concurrency: two workers may both find the row missing; the loser of the singleton
        insert retries once and extends the existing row instead of erroring. The forward-only
        max() keeps the longest provider wait authoritative."""
        global _LOCAL_NOT_BEFORE
        from sqlalchemy.exc import IntegrityError
        from capitalguard.infrastructure.db.models import ProviderThrottle
        now = self._clock()
        requested = now + timedelta(seconds=max(0.0, seconds))
        last_error = None
        for _attempt in range(2):
            try:
                with self._session() as session:
                    row = (
                        session.query(ProviderThrottle)
                        .filter(ProviderThrottle.id == GATE_ROW_ID)
                        .with_for_update()
                        .one_or_none()
                    )
                    if row is None:
                        row = ProviderThrottle(id=GATE_ROW_ID)
                        session.add(row)
                    current = row.not_before
                    if current is not None and current.tzinfo is None:
                        current = current.replace(tzinfo=timezone.utc)
                    if current is None or requested > current:
                        row.not_before = requested
                    row.reason = reason[:24]
                    session.commit()   # atomic max: the row lock serializes concurrent writers
                    current = row.not_before
                    if current.tzinfo is None:
                        current = current.replace(tzinfo=timezone.utc)
                    return current
            except IntegrityError as exc:
                log.info("provider throttle: singleton row created concurrently; extending it (%s)", type(exc).__name__)
                continue   # the other worker created the singleton row; extend it under its lock
            except Exception as exc:
                last_error = exc
                break
        # The provider's wait was observed even if the durable record failed: keep it in this
        # process so at least this worker honors it, then surface the failure.
        if _LOCAL_NOT_BEFORE is None or requested > _LOCAL_NOT_BEFORE:
            _LOCAL_NOT_BEFORE = requested
        if last_error is not None:
            raise last_error
        raise RuntimeError("provider throttle gate write raced twice")
