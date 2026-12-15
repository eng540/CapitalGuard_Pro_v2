"""A durable admission gate for one credential-free market data probe."""
import logging
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


log = logging.getLogger("uvicorn.error.capitalguard.native_spot")


class PostgresSpotProbeGate:
    CLAIM_SECONDS = 120
    # Bounded observation hold: an in-flight or ambiguous provider outcome bars any
    # takeover for the full window, but a dead process's claim recovers automatically.
    OBSERVATION_HOLD_SECONDS = 3600

    def __init__(self, engine):
        self.engine = engine
        self._last_log_outcome = {}

    def _report(self, operation, outcome):
        # One entry per transition and operation, rather than a recurring
        # message for an unchanged hold. All labels are fixed by this code.
        if self._last_log_outcome.get(operation) != outcome:
            self._last_log_outcome[operation] = outcome
            log.info("native_spot gate operation=%s outcome=%s", operation, outcome)

    def _update(self, operation, sql, **params):
        if self.engine.dialect.name != 'postgresql':
            self._report(operation, 'unsupported_database')
            return False
        awaiting_commit = False
        try:
            with self.engine.begin() as conn:
                conn.execute(text("SET LOCAL synchronous_commit = on"))
                conn.execute(text("SET LOCAL statement_timeout = '2s'"))
                conn.execute(text("SET LOCAL lock_timeout = '250ms'"))
                changed = conn.execute(text(sql), params).scalar_one_or_none()
                awaiting_commit = True
            # Never start network I/O on an unconfirmed COMMIT.
        except SQLAlchemyError:
            self._report(operation, 'commit_unconfirmed' if awaiting_commit else 'sql_failed_before_commit')
            return False
        self._report(operation, 'committed_match' if changed == 1 else 'committed_no_match')
        return changed == 1

    def claim(self):
        claim = uuid4().hex
        acquired = self._update('claim', '''
            UPDATE native_spot_probe_gate SET claim = :claim, not_before = NULL,
                claim_expires_at = clock_timestamp() + make_interval(secs => :ttl)
            WHERE id = 1 AND (claim IS NULL OR claim_expires_at <= clock_timestamp())
              AND (not_before IS NULL OR not_before <= clock_timestamp())
            RETURNING id
        ''', claim=claim, ttl=self.CLAIM_SECONDS)
        return claim if acquired else None

    def finish(self, claim, delay):
        if type(delay) is not int or not 60 <= delay <= 9_999_999_999:
            return False  # incomplete or indefinite provider result: never steal or time out the claim
        return self._update('finish', '''
            UPDATE native_spot_probe_gate SET claim = NULL, claim_expires_at = NULL,
                not_before = clock_timestamp() + make_interval(secs => :delay)
            WHERE id = 1 AND claim = :claim
              AND (claim_expires_at IS NULL OR claim_expires_at > clock_timestamp()) RETURNING id
        ''', claim=claim, delay=delay)

    def begin_observation(self, claim):
        """Durably bar takeover before contacting the provider; the hold is bounded.

        A live ambiguous outcome keeps every other worker off the network for the
        full window; a stranded claim left by a dead process expires instead of
        freezing the probe until manual intervention.
        """
        return self._update('begin_observation', '''
            UPDATE native_spot_probe_gate
                SET claim_expires_at = clock_timestamp() + make_interval(secs => :ttl)
            WHERE id = 1 AND claim = :claim AND claim_expires_at > clock_timestamp()
            RETURNING id
        ''', claim=claim, ttl=self.OBSERVATION_HOLD_SECONDS)

    @staticmethod
    def fences_writer(session, claim):
        # Same transaction/row lock as the Lifecycle effect, not a preflight read.
        if not claim:
            return False
        return session.execute(text('''
            SELECT id FROM native_spot_probe_gate
            WHERE id=1 AND claim=:claim AND claim_expires_at > clock_timestamp()
            FOR UPDATE
        '''), {'claim': claim}).scalar_one_or_none() == 1
