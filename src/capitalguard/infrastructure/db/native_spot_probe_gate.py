"""Durable admission for the legacy venue probe and the continuous paper writer."""
from datetime import datetime, timezone
import logging
import time
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed


log = logging.getLogger("uvicorn.error.capitalguard.native_spot")


_NONMATCH_SNAPSHOT = text("""
    SELECT CASE
      WHEN claim IS NOT NULL AND claim_expires_at IS NULL THEN
        CASE WHEN not_before > statement_timestamp() THEN 'unbounded_claim_and_cooldown' ELSE 'unbounded_claim' END
      WHEN claim IS NOT NULL AND claim_expires_at > statement_timestamp() THEN
        CASE WHEN not_before > statement_timestamp() THEN 'bounded_claim_and_cooldown' ELSE 'bounded_claim' END
      WHEN not_before > statement_timestamp() THEN 'provider_cooldown'
      ELSE 'eligible_on_read'
    END
    FROM native_spot_probe_gate WHERE id = 1
""")
_SNAPSHOT_STATES = frozenset({
    'unbounded_claim_and_cooldown', 'unbounded_claim', 'bounded_claim_and_cooldown',
    'bounded_claim', 'provider_cooldown', 'eligible_on_read',
})


class PostgresSpotProbeGate:
    CLAIM_SECONDS = 120
    # A continuous writer uses only fresh database transactions. It does
    # not need an hour-long no-repeat hold for uncertain provider I/O.
    WRITER_LEASE_SECONDS = 20
    NONMATCH_SNAPSHOT_INTERVAL_SECONDS = 300
    CLAIM_CHECK_LOG_INTERVAL_SECONDS = 300
    # Bounded observation hold: an in-flight or ambiguous provider outcome bars any
    # takeover for the full window, but a dead process's claim recovers automatically.
    OBSERVATION_HOLD_SECONDS = 3600

    def __init__(self, engine):
        self.engine = engine
        self._last_log_outcome = {}
        self._next_nonmatch_snapshot = 0.0
        self._next_claim_check_log = 0.0

    def _report(self, operation, outcome):
        # One entry per transition and operation, rather than a recurring
        # message for an unchanged hold. All labels are fixed by this code.
        if self._last_log_outcome.get(operation) != outcome:
            self._last_log_outcome[operation] = outcome
            log.info("native_spot gate operation=%s outcome=%s", operation, outcome)

    def _report_claim_check(self, outcome, snapshot='not_sampled', *, writer=False):
        # A dated periodic readout of completed checks, not a separate task or
        # database read. Do not replay an older nonmatch snapshot as current.
        try:
            now = time.monotonic()
            if now < self._next_claim_check_log:
                return
            self._next_claim_check_log = now + self.CLAIM_CHECK_LOG_INTERVAL_SECONDS
            checked_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
            template = ('native_spot gate operation=writer_claim_check outcome=%s snapshot=%s checked_at=%s'
                        if writer else 'native_spot gate operation=claim_check outcome=%s snapshot=%s checked_at=%s')
            log.info(template, outcome, snapshot, checked_at)
        except Exception as exc:
            # An unavailable diagnostics clock or sink must not change admission.
            _log_swallowed(log, 'native_spot_probe_gate:claim_check_log', exc, level=logging.DEBUG)

    def _update(self, operation, sql, **params):
        admission = operation in ('claim', 'writer_claim')
        writer = operation == 'writer_claim'
        if self.engine.dialect.name != 'postgresql':
            self._report(operation, 'unsupported_database')
            if admission:
                self._report_claim_check('unsupported_database', writer=writer)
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
            outcome = 'commit_unconfirmed' if awaiting_commit else 'sql_failed_before_commit'
            self._report(operation, outcome)
            if admission:
                self._report_claim_check(outcome, writer=writer)
            return False
        outcome = 'committed_match' if changed == 1 else 'committed_no_match'
        self._report(operation, outcome)
        if admission:
            snapshot = 'not_sampled'
            if changed != 1:
                now = time.monotonic()
                if now >= self._next_nonmatch_snapshot:
                    self._next_nonmatch_snapshot = now + self.NONMATCH_SNAPSHOT_INTERVAL_SECONDS
                    snapshot = self._read_nonmatch_snapshot()
                    self._report('post_nonmatch_snapshot', snapshot)
            else:
                self._last_log_outcome.pop('post_nonmatch_snapshot', None)
            self._report_claim_check(outcome, snapshot, writer=writer)
        return changed == 1

    def _read_nonmatch_snapshot(self):
        # A separate read-only transaction cannot change admission, even if it
        # sees a different state from the UPDATE. Never log persisted values.
        try:
            with self.engine.begin() as conn:
                conn.execute(text('SET TRANSACTION READ ONLY'))
                conn.execute(text("SET LOCAL lock_timeout = '100ms'"))
                conn.execute(text("SET LOCAL statement_timeout = '500ms'"))
                state = conn.execute(_NONMATCH_SNAPSHOT).scalar_one_or_none()
        except SQLAlchemyError:
            return 'read_unavailable'
        return ('row_missing' if state is None else state if isinstance(state, str) and state in _SNAPSHOT_STATES
                else 'read_unavailable')

    def claim(self):
        return self._claim('claim', self.CLAIM_SECONDS)

    def claim_writer(self):
        # Same singleton/CAS as older binaries: never shorten or replace an
        # unexpired token. This also makes a mixed-version rollout safe.
        return self._claim('writer_claim', self.WRITER_LEASE_SECONDS)

    def _claim(self, operation, ttl):
        token = uuid4().hex
        # The prefix is outside the legacy hex alphabet, preserving the
        # 32-byte column and allowing only writer tokens to use short APIs.
        claim = 'w' + token[1:] if operation == 'writer_claim' else token
        acquired = self._update(operation, '''
            UPDATE native_spot_probe_gate SET claim = :claim, not_before = NULL,
                claim_expires_at = clock_timestamp() + make_interval(secs => :ttl)
            WHERE id = 1 AND (claim IS NULL OR claim_expires_at <= clock_timestamp())
              AND (not_before IS NULL OR not_before <= clock_timestamp())
            RETURNING id
        ''', claim=claim, ttl=ttl)
        return claim if acquired else None

    def renew_writer(self, claim):
        # Called by the writer between completed units of work, never by an
        # independent heartbeat that could keep a stalled writer alive.
        if not isinstance(claim, str) or len(claim) != 32 or not claim.startswith('w'):
            return False
        return self._extend('writer_renew', claim, self.WRITER_LEASE_SECONDS)

    def release_writer(self, claim):
        # Only for a drained writer; no provider Retry-After was created.
        if not isinstance(claim, str) or len(claim) != 32 or not claim.startswith('w'):
            return False
        return self._update('writer_release', '''
            UPDATE native_spot_probe_gate SET claim=NULL, claim_expires_at=NULL
            WHERE id=1 AND claim=:claim AND claim_expires_at > clock_timestamp() RETURNING id
        ''', claim=claim)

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
        return self._extend('begin_observation', claim, self.OBSERVATION_HOLD_SECONDS)

    def _extend(self, operation, claim, ttl):
        return self._update(operation, '''
            UPDATE native_spot_probe_gate
                SET claim_expires_at = clock_timestamp() + make_interval(secs => :ttl)
            WHERE id = 1 AND claim = :claim AND claim_expires_at > clock_timestamp()
            RETURNING id
        ''', claim=claim, ttl=ttl)

    def ownership(self, claim):
        """True/False only after a completed read; None means not confirmed.

        A read can force a stale local writer to relinquish its token; it does
        not supply authority to write. The writer's own transaction still
        checks and locks the matching, unexpired token before any effect.
        """
        if not claim or self.engine.dialect.name != 'postgresql':
            return None
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SET LOCAL statement_timeout = '1s'"))
                return conn.execute(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM native_spot_probe_gate WHERE id=1 AND claim=:claim
                        AND claim_expires_at > clock_timestamp()
                    )
                """), {'claim': claim}).scalar_one()
        except SQLAlchemyError:
            return None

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
