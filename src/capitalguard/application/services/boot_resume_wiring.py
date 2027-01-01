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

import logging
import uuid
from dataclasses import replace

from capitalguard.application.services.progress_resumer import (
    BootProgressResumer, ResumeReport, discover_progress_scopes,
    existing_financial_proof_provider)
from capitalguard.application.services.worker_lease import (
    LeaseHeldError, WorkerLeaseStore)

log = logging.getLogger(__name__)


def _acquire_boot_lease(session_factory, key, owner_id):
    """CAS-acquire one scope's lease and commit it.

    Raises LeaseHeldError for a live owner (never fenced; the
    uncommitted acquire transaction is discarded by closing the
    session); the returned grant is the ownership token whose
    generation resume_scope must fence with.
    """
    lease_store: WorkerLeaseStore = WorkerLeaseStore()
    session = session_factory()
    try:
        grant = lease_store.acquire(session, key, owner_id)
        session.commit()
    except BaseException:
        session.close()
        raise
    session.close()
    return grant


def resume_scopes_with_lease(session_factory,
                             resumer: BootProgressResumer,
                             keys, *, lease_owner_id=None,
                             frontier_agg_id=None,
                             progress_callback=None) -> dict:
    """Resume each scope under its own acquired lease generation.

    Per-scope isolation: one scope's blocker or failure stops
    that scope named, never the others (architecture audit
    section 8.6).  The lease is held only for that scope's
    resume, never across scopes.
    """
    owner_id = lease_owner_id or f"boot-resumer:{uuid.uuid4().hex}"
    lease_store: WorkerLeaseStore = WorkerLeaseStore()
    reports = {}
    for index, key in enumerate(keys, start=1):
        if progress_callback is not None:
            progress_callback(index - 1, len(keys), key.scope)
        key = key.normalized()
        try:
            grant = _acquire_boot_lease(
                session_factory, key, owner_id)
        except LeaseHeldError as held:
            reports[key.scope] = ResumeReport(
                key, None, (), (), (), (),
                (f"lease_held_by_live_owner:"
                 f"owner={held.owner_id}"
                 f":generation={held.generation}"
                 f":state={held.state}",), None)
            continue
        except Exception as exc:  # named per scope, others continue
            reports[key.scope] = ResumeReport(
                key, None, (), (), (), (),
                (f"resume_failed:{type(exc).__name__}:{exc}",), None)
            continue
        try:
            # The generation resume_scope fences with is the
            # lease grant's -- acquired above for this same
            # scope, never minted inside the resumer past the
            # ownership CAS.
            reports[key.scope] = resumer.resume_scope(
                key, generation=grant.generation,
                frontier_agg_id=frontier_agg_id)
        except Exception as exc:  # named per scope, others continue
            reports[key.scope] = ResumeReport(
                key, grant.generation, (), (), (), (),
                (f"resume_failed:{type(exc).__name__}:{exc}",), None)
        finally:
            # Release at once: boot resume must not hold the
            # path against the live worker that starts next.
            session = session_factory()
            try:
                lease_store.release(
                    session, key, owner_id, grant.generation)
                session.commit()
            except Exception as exc:
                session.rollback()
                log.error(
                    "Boot resume lease release failed for %s "
                    "(%s); lease left to expire by TTL.",
                    key.scope, type(exc).__name__)
                report = reports.get(key.scope)
                if report is not None:
                    reports[key.scope] = replace(
                        report,
                        blockers=report.blockers + (
                            "lease_release_failed:"
                            f"{type(exc).__name__}",))
            finally:
                session.close()
    if progress_callback is not None:
        progress_callback(len(keys), len(keys), None)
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
    keys = discover_progress_scopes(session_factory)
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
