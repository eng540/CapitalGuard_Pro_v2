"""A durable admission gate for one credential-free market data probe."""
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError


class PostgresSpotProbeGate:
    CLAIM_SECONDS = 120

    def __init__(self, engine):
        self.engine = engine

    def _update(self, sql, **params):
        if self.engine.dialect.name != 'postgresql':
            return False
        try:
            with self.engine.begin() as conn:
                conn.execute(text("SET LOCAL synchronous_commit = on"))
                conn.execute(text("SET LOCAL statement_timeout = '2s'"))
                conn.execute(text("SET LOCAL lock_timeout = '250ms'"))
                changed = conn.execute(text(sql), params).scalar_one_or_none()
            # Never start network I/O on an unconfirmed COMMIT.
            return changed == 1
        except SQLAlchemyError:
            return False

    def claim(self):
        claim = uuid4().hex
        acquired = self._update('''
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
        return self._update('''
            UPDATE native_spot_probe_gate SET claim = NULL, claim_expires_at = NULL,
                not_before = clock_timestamp() + make_interval(secs => :delay)
            WHERE id = 1 AND claim = :claim
              AND (claim_expires_at IS NULL OR claim_expires_at > clock_timestamp()) RETURNING id
        ''', claim=claim, delay=delay)

    def begin_observation(self, claim):
        """Durably bar takeover before contacting the provider; ambiguity stays held."""
        return self._update('''
            UPDATE native_spot_probe_gate SET claim_expires_at = NULL
            WHERE id = 1 AND claim = :claim AND claim_expires_at > clock_timestamp()
            RETURNING id
        ''', claim=claim)

    @staticmethod
    def fences_writer(session, claim):
        # Same transaction/row lock as the Lifecycle effect, not a preflight read.
        if not claim:
            return False
        return session.execute(text('''
            SELECT id FROM native_spot_probe_gate
            WHERE id=1 AND claim=:claim AND claim_expires_at IS NULL
            FOR UPDATE
        '''), {'claim': claim}).scalar_one_or_none() == 1
