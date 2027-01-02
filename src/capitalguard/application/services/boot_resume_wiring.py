"""Live boot wiring for the progress resumer (2027-01-01).

Ownership lives here, outside ``progress_resumer``: for each
scope this loop CAS-acquires the worker path lease, commits,
passes that grant's generation explicitly into
``BootProgressResumer.resume_scope`` for the same scope, and
releases at once so the live alert worker acquires next at a
higher generation.  A scope held by a live owner stops named
``lease_held_by_live_owner`` and is never fenced by boot; one
scope's blocker or failure never stops the others.  Keeping the
acquire -> generation -> resume_scope chain in the production
caller (instead of a convenience loop inside the resumer module)
is what the decisive acceptance gate proves: reachability with
``generation=None`` would bypass lease ownership.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from dataclasses import replace

from capitalguard.application.services.progress_resumer import (
    BootProgressResumer, ResumeReport, iter_progress_scopes,
    existing_financial_proof_provider)
from capitalguard.application.services.worker_lease import (
    DEFAULT_LEASE_TTL_SECONDS, DEFAULT_RENEW_INTERVAL_SECONDS,
    LeaseGrant, LeaseHeldError, LeaseRenewalFailed, WorkerLeaseStore,
    shard_key_for)

log = logging.getLogger(__name__)
_NO_GRANT = object()


def _named_failure(exc) -> str:
    """Type + SQLSTATE only: raw exception text may carry hosts,
    credentials or SQL and must never reach reports/logs."""
    from capitalguard.infrastructure.observability.swallow import (
        sqlstate_of)
    code = sqlstate_of(exc)
    return f"{type(exc).__name__}" + (f":{code}" if code else "")


def _transient_db_failure(exc) -> bool:
    """Connection/statement/lock failures worth one bounded retry.
    A commit whose outcome is unknown surfaces here too: retrying
    the whole scope is safe because every resume step is
    idempotent (deposits/progress unique, already-recorded
    intervals excluded), so a landed commit is observed, never
    repeated."""
    from sqlalchemy.exc import (
        DBAPIError, OperationalError, TimeoutError as SATimeoutError)
    if isinstance(exc, (OperationalError, SATimeoutError,
                        TimeoutError, ConnectionError)):
        return True
    return isinstance(exc, DBAPIError) and bool(
        getattr(exc, "connection_invalidated", False))


def _release(session_factory, lease_store, key, owner_id, grant,
             reports):
    session = session_factory()
    try:
        lease_store.release(session, key, owner_id, grant.generation)
        session.commit()
    except Exception as exc:
        session.rollback()
        log.error(
            "Boot resume lease release failed for %s (%s); lease "
            "left to expire by TTL.", key.scope, _named_failure(exc))
        report = reports.get(key.scope)
        if report is not None and not any(
                b.startswith("lease_release_failed")
                for b in report.blockers):
            reports[key.scope] = replace(
                report,
                blockers=report.blockers + (
                    f"lease_release_failed:{_named_failure(exc)}",))
    finally:
        session.close()


class _LeaseRenewer:
    """Renew the boot lease while ``resume_scope`` verifies a scope.

    The lease TTL is the live worker's (15s, renewed on a loop);
    boot verification of a large scope over a remote database can
    outlast it, and without renewal the scope fences itself stale
    at its first healing write (``StaleLeaseError``, live
    2027-01-02 BNB) even though nobody else took the lease.
    Renewal is the same exact owner+generation CAS the live worker
    uses: a foreign takeover or an already-expired lease fails the
    CAS, renewal stops, and the fencing check inside the write
    transaction still rejects whole, named -- renewal never
    resurrects or extends a lost lease.  Stopped before release.
    """

    def __init__(self, session_factory, lease_store, key, owner_id,
                 generation, *, ttl_seconds, interval_seconds):
        self._session_factory = session_factory
        self._lease_store = lease_store
        self._key = key
        self._owner_id = owner_id
        self._generation = generation
        self._ttl_seconds = ttl_seconds
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        self._thread = threading.Thread(
            target=self._run, name="boot-lease-renewer", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 5)
            if self._thread.is_alive():
                # Join edge (reviewer 20918): a database call hung
                # past the join timeout does not prove the thread
                # ended before release.  Release still proceeds:
                # renewal is an exact owner+generation CAS on an
                # active, unexpired lease, so a late renewal either
                # lands before release (same generation, then
                # released) or fails the CAS after it -- it can
                # never resurrect or extend a released lease, and
                # a foreign takeover stays StaleLeaseError fatal.
                # Named, never silent.
                log.error(
                    "Boot resume lease renewer for %s still alive "
                    "after join timeout; release proceeds, CAS "
                    "prevents resurrection.", self._key.scope)
        return False

    def _run(self):
        while not self._stop.wait(self._interval):
            session = self._session_factory()
            try:
                self._lease_store.renew(
                    session, self._key, self._owner_id,
                    self._generation, ttl_seconds=self._ttl_seconds)
                session.commit()
            except LeaseRenewalFailed:
                session.rollback()
                log.error(
                    "Boot resume lease renewal lost for %s; "
                    "fencing will reject any healing write named.",
                    self._key.scope)
                return
            except Exception as exc:
                session.rollback()
                log.error(
                    "Boot resume lease renewal failed for %s (%s); "
                    "retrying next interval, fencing unchanged.",
                    self._key.scope, _named_failure(exc))
            finally:
                session.close()


def resume_scopes_with_lease(session_factory,
                             resumer: BootProgressResumer,
                             keys, *, lease_owner_id=None,
                             frontier_agg_id=None,
                             progress_callback=None,
                             retry_delays=(2, 5),
                             lease_ttl_seconds=(
                                 DEFAULT_LEASE_TTL_SECONDS),
                             lease_renew_interval_seconds=None) -> dict:
    """Resume each scope under its own acquired lease generation,
    with bounded retry on transient database failure (including a
    commit whose outcome is unknown -- resume is idempotent, so
    the retry observes a landed commit instead of repeating it).
    One scope's blocker or failure stops that scope named, never
    the others; the lease is held only for that scope."""
    owner_id = lease_owner_id or f"boot-resumer:{uuid.uuid4().hex}"
    # Healing writes inside resume_scope verify fencing against
    # this exact owner+generation (reviewer 20846).
    resumer._lease_owner_id = owner_id
    lease_store: WorkerLeaseStore = WorkerLeaseStore()
    renew_interval = (
        DEFAULT_RENEW_INTERVAL_SECONDS
        if lease_renew_interval_seconds is None
        else lease_renew_interval_seconds)
    reports = {}
    total = len(keys) if hasattr(keys, "__len__") else None
    done = 0
    for key in keys:
        if progress_callback is not None:
            progress_callback(done, total, key.scope)
        key = key.normalized()
        attempt = 0
        while True:
            attempt += 1
            grant = _NO_GRANT
            try:
                # Acquire inline so the decisive wiring gate can
                # prove generation derives from this acquire for
                # this scope (helper indirection hid the chain).
                _session = session_factory()
                try:
                    grant = lease_store.acquire(
                        _session, key, owner_id,
                        ttl_seconds=lease_ttl_seconds)
                except LeaseHeldError as held:
                    try:
                        _session.rollback()
                    except BaseException:
                        _session.close()
                        raise
                    if held.owner_id != owner_id:
                        _session.close()
                        raise
                    # Our own ambiguous-commit lease: release it
                    # and re-acquire a fresh generation -- never
                    # fence with a generation we did not just
                    # acquire, never treat our own lease as
                    # foreign (fail-open).
                    try:
                        lease_store.release(
                            _session, key, owner_id, held.generation)
                        _session.commit()
                    except BaseException:
                        _session.close()
                        raise
                    try:
                        grant = lease_store.acquire(
                            _session, key, owner_id,
                            ttl_seconds=lease_ttl_seconds)
                    except BaseException:
                        _session.close()
                        raise
                except LeaseHeldError:
                    raise
                except BaseException:
                    _session.close()
                    raise
                try:
                    _session.commit()
                except BaseException:
                    _session.close()
                    raise
                _session.close()
                # Renew the held lease for the whole verification:
                # stopped before the finally-release below, so the
                # live worker still acquires next at a higher
                # generation immediately after this scope.
                with _LeaseRenewer(
                        session_factory, lease_store, key, owner_id,
                        grant.generation,
                        ttl_seconds=lease_ttl_seconds,
                        interval_seconds=renew_interval):
                    reports[key.scope] = resumer.resume_scope(
                        key, generation=grant.generation,
                        frontier_agg_id=frontier_agg_id)
                break
            except LeaseHeldError as held:
                reports[key.scope] = ResumeReport(
                    key, None, (), (), (), (),
                    (f"lease_held_by_live_owner:"
                     f"owner_sha256="
                     f"{hashlib.sha256(str(held.owner_id).encode()).hexdigest()[:12]}"
                     f":generation={held.generation}"
                     f":state={held.state}",), None)
                break
            except Exception as exc:
                if _transient_db_failure(exc) \
                        and attempt <= len(retry_delays):
                    log.error(
                        "Boot resume scope %s attempt %d failed "
                        "(%s); retrying, no bound consumed on trust.",
                        key.scope, attempt, _named_failure(exc))
                    if grant is not _NO_GRANT:
                        _release(session_factory, lease_store, key,
                                 owner_id, grant, reports)
                    time.sleep(retry_delays[attempt - 1])
                    continue
                reports[key.scope] = ResumeReport(
                    key,
                    grant.generation if grant is not _NO_GRANT else None,
                    (), (), (), (),
                    (f"resume_failed:{_named_failure(exc)}",), None)
                break
            finally:
                if grant is not _NO_GRANT and key.scope in reports:
                    _release(session_factory, lease_store, key,
                             owner_id, grant, reports)
        done += 1
    if progress_callback is not None:
        progress_callback(done, total, None)
    return reports

def run_boot_progress_resume(session_factory, evaluator=None, *,
                             verified_ready_provider=None,
                             financial_proof_provider=None,
                             object_probe=None,
                             lease_owner_id=None,
                             progress_callback=None) -> dict:
    """The Core-startup entry: discover scopes, resume each in
    isolation under its acquired lease generation, return
    ``{scope: ResumeReport}``.

    Per-scope failures are named inside their report and never
    stop the other scopes.  Only scope discovery itself may
    raise, so the startup caller can name that one failure and
    continue starting -- healthy symbols are not held hostage
    to a resume bookkeeping failure, and no result is invented
    either way.
    """
    keys = iter_progress_scopes(session_factory)
    if financial_proof_provider is None:
        financial_proof_provider = existing_financial_proof_provider(
            session_factory)
    resumer: BootProgressResumer = BootProgressResumer(
        session_factory, evaluator,
        verified_ready_provider=verified_ready_provider,
        financial_proof_provider=financial_proof_provider,
        object_probe=object_probe)
    return resume_scopes_with_lease(
        session_factory, resumer, keys,
        lease_owner_id=lease_owner_id,
        progress_callback=progress_callback)
