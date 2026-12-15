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


from contextlib import contextmanager


class ProviderThrottleStore:
    def __init__(self, clock=None, session_factory=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        # Independent sessions by default (uow); tests inject the disposable-PG factory.
        self._session_factory = session_factory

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
        """The active wait's end, or None when no wait is active. Fails open to None so a
        database hiccup never manufactures a wait the provider did not ask for."""
        from capitalguard.infrastructure.db.models import ProviderThrottle
        try:
            with self._session() as session:
                row = session.get(ProviderThrottle, GATE_ROW_ID)
                if row is None or row.not_before is None:
                    return None
                until = row.not_before
                if until.tzinfo is None:
                    until = until.replace(tzinfo=timezone.utc)
                return until if until > self._clock() else None
        except Exception as exc:
            log.warning("provider throttle read failed: %s", type(exc).__name__)
            return None

    def remaining_seconds(self) -> float | None:
        """Seconds left on the active wait, on the store's own clock; None when open."""
        until = self.throttled_until()
        return None if until is None else max(0.0, (until - self._clock()).total_seconds())

    def record_wait(self, seconds: float, reason: str) -> datetime:
        """Extend the gate to now + seconds (never backwards) and commit independently."""
        from capitalguard.infrastructure.db.models import ProviderThrottle
        now = self._clock()
        with self._session() as session:
            row = session.get(ProviderThrottle, GATE_ROW_ID)
            if row is None:
                row = ProviderThrottle(id=GATE_ROW_ID)
                session.add(row)
            current = row.not_before
            if current is not None and current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            row.not_before = max(current, now + timedelta(seconds=max(0.0, seconds))) if current else now + timedelta(seconds=max(0.0, seconds))
            row.reason = reason[:24]
            session.commit()
            return row.not_before
