"""Worker lease / fencing ownership and virtual-shard assignment.

Architecture final audit section 4.5 (approved reference, no broker
before a measured threshold, no lifecycle rule change):

* The checkpoint generation already fences writes, but ``acquire``
  raised it unconditionally -- any process that started stole the
  path from a live owner.  This unit adds the missing lease half:
  ``path_leases`` names the owner, its generation, the assignment
  epoch and an expiry judged by the database clock alone.
  Acquisition is a single atomic CAS update (or conflict-do-nothing
  insert) that succeeds only when the lease row is absent, expired
  by the database clock, or evacuated.  Only the CAS winner then
  raises the existing evaluation-checkpoint generation -- the same
  fencing token, never a parallel one -- inside the same
  transaction, so the generation rises exactly when ownership
  changes and a losing racer bumps nothing.
* The lease is for liveness, the generation for safety.  Renewal is
  CAS on owner+generation+unexpired, written with the database
  clock; a worker's local clock is never an input anywhere in this
  module, so a skewed worker clock has no effect.  Renewal failure
  means stop accepting new work immediately.  A paused old owner
  that wakes after transfer and writes is rejected whole:
  ``verify_fencing`` runs inside the caller's write transaction,
  locks the lease row, checks owner+generation+active+unexpired,
  then delegates to the checkpoint store's generation check under
  its row lock -- both locks held until the caller commits, so a
  transfer cannot slip between check and commit.
* Distribution is fixed virtual shards (default 256) by stable hash
  of the scope, an audited shard->worker assignment table stamped
  with a monotonic epoch, and a dedicated shard per hot symbol --
  simpler to audit than consistent hashing with the same effect.
* Rebalance: the old owner begins evacuation at an agg_id bound
  (stops receiving past it), commits its checkpoint up to that
  bound, then evacuates; only then can the new owner CAS-acquire
  with a higher generation and resume after the bound.  Capturing
  evidence before ownership is allowed elsewhere; financial
  evaluation is not -- it needs the lease.

Transaction ownership matches the checkpoint store: this service
only flushes; the caller commits acquisition/renewal/evacuation/
release, and rolls back whole on any raised refusal.  Wired live
into ``alert_service`` symbol workers, independent of
EVENT_LOG_SHADOW_ENABLED (the shadow switch gates checkpoint
staging/advance only, never ownership): a worker acquires before
it evaluates a tick, the renewal thread renews every held lease
(and releases a retired symbol's lease), any renewal failure --
CAS refusal or transient DB error -- revokes that symbol's grant
at once with no evaluation under the unrenewed generation,
``verify_fencing`` runs inside the lifecycle result transaction
(once per transaction; both row locks are then held to commit)
and before every checkpoint advance, and ``stop()`` releases
every lease so the next owner acquires at once instead of
waiting out the TTL.  No Kafka/NATS/Redis is introduced.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from capitalguard.application.services.evaluation_checkpoint import (
    CheckpointKey, EvaluationCheckpointStore)
from capitalguard.infrastructure.db.models.path_lease import (
    PathLease, ShardAssignment)

# Audit 4.5 starting point, to be tuned by measurement.
DEFAULT_LEASE_TTL_SECONDS = 15
DEFAULT_RENEW_INTERVAL_SECONDS = 5
DEFAULT_VIRTUAL_SHARDS = 256


class LeaseHeldError(ValueError):
    """Acquisition CAS lost: a live (unexpired, unevacuated) owner
    holds the path.  Names the holder for the owner record."""

    def __init__(self, key, owner_id, generation, state):
        self.key, self.owner_id = key, owner_id
        self.generation, self.state = generation, state
        super().__init__(
            f"lease_held:{key.venue}:{key.market}:{key.symbol}"
            f":owner={owner_id}:generation={generation}:state={state}")


class LeaseRenewalFailed(ValueError):
    """Renewal CAS lost (foreign owner/generation, expired, or
    evacuating): the worker must stop accepting new work at once."""

    def __init__(self, key, owner_id, generation):
        self.key, self.owner_id, self.generation = key, owner_id, generation
        super().__init__(
            f"lease_renewal_failed:{key.venue}:{key.market}:{key.symbol}"
            f":owner={owner_id}:generation={generation}")


class StaleLeaseError(ValueError):
    """Fencing check inside a write transaction failed: the writer
    is not the current lease owner at this generation.  Raised so
    the caller rolls the whole transaction back -- no partial
    financial effect from a stale owner commits."""

    def __init__(self, key, owner_id, generation, current_owner,
                 current_generation, current_state):
        self.key, self.owner_id, self.generation = key, owner_id, generation
        self.current_owner = current_owner
        self.current_generation = current_generation
        self.current_state = current_state
        super().__init__(
            f"stale_lease_rejected:{key.venue}:{key.market}:{key.symbol}"
            f":worker={owner_id}:{generation}"
            f":current={current_owner}:{current_generation}:{current_state}")


class EvacuationNotReady(ValueError):
    """Evacuation refused: the checkpoint marker has not durably
    reached the drain bound, so handing over would skip ids."""

    def __init__(self, key, marker, bound):
        self.key, self.marker, self.bound = key, marker, bound
        super().__init__(
            f"evacuation_not_ready:{key.venue}:{key.market}:{key.symbol}"
            f":marker={marker}:drain_until={bound}")


class StaleAssignmentEpoch(ValueError):
    """Shard assignment refused whole: its epoch is not strictly
    newer than the stored assignment epoch."""

    def __init__(self, epoch, current_epoch):
        self.epoch, self.current_epoch = epoch, current_epoch
        super().__init__(
            f"stale_assignment_epoch:epoch={epoch}:current={current_epoch}")


@dataclass(frozen=True)
class LeaseGrant:
    key: CheckpointKey
    owner_id: str
    generation: int
    assignment_epoch: int
    shard_key: str


def scope_string(key: CheckpointKey) -> str:
    key = key.normalized()
    return f"{key.venue}:{key.market}:{key.symbol}"


def shard_key_for(key: CheckpointKey, *, hot_scopes=(),
                  virtual_shards: int = DEFAULT_VIRTUAL_SHARDS) -> str:
    """Stable virtual shard for a scope; a hot scope gets its own
    dedicated shard so it can be assigned/evacuated alone."""
    scope = scope_string(key)
    if scope in set(hot_scopes):
        return f"hot:{scope}"
    digest = hashlib.sha256(scope.encode()).digest()
    return f"shard:{int.from_bytes(digest[:8], 'big') % virtual_shards:03d}"


def moved_shards(old: dict, new: dict) -> list:
    """Shard keys whose worker changes between two assignment maps:
    exactly the shards a rebalance must evacuate and re-acquire.
    A shard present in ``old`` but absent from ``new`` (a hot scope
    removed, a shard count shrunk) is reported too: its old owner
    must still evacuate it, or it would keep evaluating a shard the
    current epoch no longer assigns to anyone."""
    return sorted(k for k in old.keys() | new.keys()
                  if old.get(k) != new.get(k))


class WorkerLeaseStore:
    """Lease/assignment reads and CAS writes on a caller session."""

    # -- database-clock expressions (worker clock is never read) --

    @staticmethod
    def _dialect(session: Session) -> str:
        return session.bind.dialect.name if session.bind is not None else ""

    def _expiry_expr(self, session: Session, ttl_seconds: int):
        if self._dialect(session) == "sqlite":
            return func.datetime("now", f"+{int(ttl_seconds)} seconds")
        return func.current_timestamp() + text(
            f"interval '{int(ttl_seconds)} seconds'")

    def _now_expr(self, session: Session):
        if self._dialect(session) == "sqlite":
            return func.datetime("now")
        return func.current_timestamp()

    def _expired(self, session: Session):
        if self._dialect(session) == "sqlite":
            return func.datetime(PathLease.expires_at) <= func.datetime("now")
        return PathLease.expires_at <= func.current_timestamp()

    def _unexpired(self, session: Session):
        if self._dialect(session) == "sqlite":
            return func.datetime(PathLease.expires_at) > func.datetime("now")
        return PathLease.expires_at > func.current_timestamp()

    @staticmethod
    def _scope_where(key: CheckpointKey):
        return (PathLease.venue == key.venue,
                PathLease.market == key.market,
                PathLease.symbol == key.symbol)

    def get(self, session: Session, key: CheckpointKey) -> PathLease | None:
        key = key.normalized()
        return session.execute(
            select(PathLease).where(*self._scope_where(key))
        ).scalar_one_or_none()

    # -- acquisition / renewal / evacuation --

    def acquire(self, session: Session, key: CheckpointKey, owner_id: str,
                *, ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS,
                assignment_epoch: int = 0, hot_scopes=()) -> LeaseGrant:
        """CAS-acquire a path lease; raise ``LeaseHeldError`` if a
        live owner holds it.  Succeeds only when the lease row is
        absent, expired by the database clock, or evacuated.  The
        winner raises the existing checkpoint generation in this
        same transaction and records it on the lease; a loser raises
        before touching the checkpoint, so it bumps nothing.  The
        caller commits; on refusal it rolls back."""
        if not owner_id or not str(owner_id).strip():
            raise ValueError("lease_owner_required")
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("lease_ttl_must_be_positive_int")
        key = key.normalized()
        owner_id = str(owner_id).strip()
        values = dict(
            owner_id=owner_id, state="active", drain_until_agg_id=None,
            assignment_epoch=int(assignment_epoch),
            expires_at=self._expiry_expr(session, ttl_seconds),
            acquired_at=self._now_expr(session),
            updated_at=self._now_expr(session))
        # Atomic CAS on an existing row: the WHERE is re-evaluated
        # against the newest committed row version, so of two racers
        # over an expired/evacuated lease exactly one updates.
        result = session.execute(
            update(PathLease)
            .where(*self._scope_where(key),
                   (PathLease.state == "evacuated")
                   | self._expired(session))
            .values(**values))
        if result.rowcount != 1 and not self._insert_first(
                session, key, values):
            session.expire_all()
            row = self.get(session, key)
            raise LeaseHeldError(
                key, None if row is None else row.owner_id,
                None if row is None else row.generation,
                None if row is None else row.state)
        # Lease won.  Raise the one fencing generation (checkpoint),
        # never a parallel token, and stamp it on the lease row.
        generation = EvaluationCheckpointStore().acquire(session, key)
        session.execute(
            update(PathLease)
            .where(*self._scope_where(key), PathLease.owner_id == owner_id)
            .values(generation=generation))
        session.flush()
        return LeaseGrant(key, owner_id, generation,
                          int(assignment_epoch),
                          shard_key_for(key, hot_scopes=hot_scopes))

    def _insert_first(self, session: Session, key: CheckpointKey,
                      values: dict) -> bool:
        """Insert the first lease row iff absent (generation stamped
        after the checkpoint raise, same transaction)."""
        row_values = dict(venue=key.venue, market=key.market,
                          symbol=key.symbol, generation=0, **values)
        dialect = self._dialect(session)
        if dialect in ("postgresql", "sqlite"):
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            stmt = (insert(PathLease).values(**row_values)
                    .on_conflict_do_nothing(
                        index_elements=["venue", "market", "symbol"])
                    .returning(PathLease.id))
            created = session.execute(stmt).scalar_one_or_none()
            session.flush()
            return created is not None
        try:
            with session.begin_nested():
                session.add(PathLease(**row_values))
                session.flush()
            return True
        except IntegrityError:
            return False

    def renew(self, session: Session, key: CheckpointKey, owner_id: str,
              generation: int,
              *, ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS) -> None:
        """CAS-renew by exact owner+generation before expiry, expiry
        rewritten from the database clock.  Any mismatch -- foreign
        owner, foreign generation, already expired, evacuating --
        raises ``LeaseRenewalFailed``: stop accepting new work."""
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("lease_ttl_must_be_positive_int")
        key = key.normalized()
        result = session.execute(
            update(PathLease)
            .where(*self._scope_where(key),
                   PathLease.owner_id == owner_id,
                   PathLease.generation == generation,
                   PathLease.state == "active",
                   self._unexpired(session))
            .values(expires_at=self._expiry_expr(session, ttl_seconds),
                    updated_at=self._now_expr(session)))
        if result.rowcount != 1:
            raise LeaseRenewalFailed(key, owner_id, generation)
        session.flush()

    def begin_evacuation(self, session: Session, key: CheckpointKey,
                         owner_id: str, generation: int,
                         *, drain_until_agg_id: int | None) -> None:
        """Rebalance step 1: the owner stops receiving work past
        ``drain_until_agg_id``.  It still holds the lease (no other
        acquisition can succeed) until it evacuates."""
        key = key.normalized()
        result = session.execute(
            update(PathLease)
            .where(*self._scope_where(key),
                   PathLease.owner_id == owner_id,
                   PathLease.generation == generation,
                   PathLease.state == "active")
            .values(state="evacuating",
                    drain_until_agg_id=drain_until_agg_id,
                    updated_at=self._now_expr(session)))
        if result.rowcount != 1:
            raise LeaseRenewalFailed(key, owner_id, generation)
        session.flush()

    def complete_evacuation(self, session: Session, key: CheckpointKey,
                            owner_id: str, generation: int) -> None:
        """Rebalance step 2: evacuate only once the checkpoint
        marker has durably reached the drain bound, so the next
        owner resumes strictly after it with a higher generation.
        Refused by name while the marker is short of the bound."""
        key = key.normalized()
        stmt = select(PathLease).where(*self._scope_where(key))
        if self._dialect(session) == "postgresql":
            stmt = stmt.with_for_update()
        row = session.execute(stmt).scalar_one_or_none()
        if row is None or row.owner_id != owner_id \
                or row.generation != generation \
                or row.state != "evacuating":
            raise LeaseRenewalFailed(key, owner_id, generation)
        bound = row.drain_until_agg_id
        if bound is not None:
            marker = EvaluationCheckpointStore().resume_after(session, key)
            if marker is None or marker < bound:
                raise EvacuationNotReady(key, marker, bound)
        result = session.execute(
            update(PathLease)
            .where(*self._scope_where(key),
                   PathLease.owner_id == owner_id,
                   PathLease.generation == generation,
                   PathLease.state == "evacuating")
            .values(state="evacuated",
                    expires_at=self._now_expr(session),
                    updated_at=self._now_expr(session)))
        if result.rowcount != 1:  # pragma: no cover - locked above
            raise LeaseRenewalFailed(key, owner_id, generation)
        session.flush()

    def release(self, session: Session, key: CheckpointKey,
                owner_id: str, generation: int) -> bool:
        """Voluntary release by the exact owner at its generation
        (worker retired, process stopping): the lease evacuates at
        once, so the next owner CAS-acquires immediately with a
        higher generation instead of waiting out the TTL, and this
        owner's later writes fence as stale.  A foreign owner or a
        stale generation releases nothing and returns ``False`` --
        the live lease stands.  Unlike evacuation there is no drain
        bound: the caller has already stopped accepting work for
        the path, and the next owner resumes after the durable
        checkpoint marker, never before it."""
        key = key.normalized()
        result = session.execute(
            update(PathLease)
            .where(*self._scope_where(key),
                   PathLease.owner_id == owner_id,
                   PathLease.generation == generation,
                   PathLease.state.in_(("active", "evacuating")))
            .values(state="evacuated", drain_until_agg_id=None,
                    expires_at=self._now_expr(session),
                    updated_at=self._now_expr(session)))
        session.flush()
        return result.rowcount == 1

    # -- fencing inside the write transaction --

    def verify_fencing(self, session: Session, key: CheckpointKey,
                       owner_id: str, generation) -> int:
        """Fence check inside the caller's result/checkpoint write
        transaction, before any result row is staged.  Locks the
        lease row (``FOR UPDATE`` on PostgreSQL), requires exact
        owner+generation, active state and unexpired by the database
        clock, then delegates to the checkpoint generation check
        under its row lock.  Lock order is always lease ->
        checkpoint, matching acquisition, so transfer serializes
        against this commit.  A stale owner raises
        ``StaleLeaseError`` and its whole transaction is rejected."""
        key = key.normalized()
        # One statement, not two: the lease row (locked FOR UPDATE
        # on PostgreSQL) and its database-clock liveness travel
        # together, so the tick path pays a single lease query
        # beside the checkpoint generation lock.
        stmt = select(
            PathLease, self._unexpired(session).label("lease_live")
        ).where(*self._scope_where(key))
        if self._dialect(session) == "postgresql":
            stmt = stmt.with_for_update()
        found = session.execute(stmt).first()
        row = None if found is None else found[0]
        live = found is not None and bool(found[1])
        if row is None or row.owner_id != owner_id \
                or type(generation) is not int \
                or row.generation != generation \
                or row.state != "active" or not live:
            raise StaleLeaseError(
                key, owner_id, generation,
                None if row is None else row.owner_id,
                None if row is None else row.generation,
                None if row is None else row.state)
        return EvaluationCheckpointStore().verify_generation(
            session, key, generation)

    # -- virtual shards and assignment epoch --

    def assign_shards(self, session: Session, worker_ids, *, epoch: int,
                      virtual_shards: int = DEFAULT_VIRTUAL_SHARDS,
                      hot_scopes=()) -> dict:
        """Write the audited shard->worker map at a strictly newer
        epoch, deterministically round-robin over sorted workers;
        each hot scope's dedicated shard is assigned the same way.
        A stale epoch is refused whole, never partially applied.
        Returns the new {shard_key: worker_id} map; compare with the
        previous map via ``moved_shards`` to drive evacuation."""
        workers = sorted({str(w).strip() for w in worker_ids if str(w).strip()})
        if not workers:
            raise ValueError("assignment_workers_required")
        if type(epoch) is not int or epoch <= 0:
            raise ValueError("assignment_epoch_must_be_positive_int")
        current = session.execute(
            select(func.max(ShardAssignment.epoch))).scalar_one_or_none()
        if current is not None and epoch <= current:
            raise StaleAssignmentEpoch(epoch, current)
        shard_keys = [f"shard:{i:03d}" for i in range(virtual_shards)]
        shard_keys += sorted(f"hot:{s}" for s in set(hot_scopes))
        mapping = {shard: workers[i % len(workers)]
                   for i, shard in enumerate(shard_keys)}
        for shard, worker in mapping.items():
            result = session.execute(
                update(ShardAssignment)
                .where(ShardAssignment.shard_key == shard,
                       ShardAssignment.epoch < epoch)
                .values(worker_id=worker, epoch=epoch,
                        updated_at=self._now_expr(session)))
            if result.rowcount == 1:
                continue
            try:
                with session.begin_nested():
                    session.add(ShardAssignment(
                        shard_key=shard, worker_id=worker, epoch=epoch))
                    session.flush()
            except IntegrityError:
                # A concurrent coordinator wrote this shard at an
                # epoch >= ours: refuse the whole assignment.
                raise StaleAssignmentEpoch(epoch, current)
        # Drop rows the new map no longer names (a hot scope removed,
        # a shard count changed): a stale row left behind would make
        # assignment_map/assigned_worker name a worker the current
        # epoch never assigned.  Only older-epoch rows are dropped,
        # so a concurrent newer coordinator's rows are never deleted.
        session.execute(
            delete(ShardAssignment)
            .where(ShardAssignment.shard_key.notin_(list(mapping)),
                   ShardAssignment.epoch < epoch))
        session.flush()
        return mapping

    def assignment_map(self, session: Session) -> dict:
        rows = session.execute(select(ShardAssignment)).scalars().all()
        return {row.shard_key: row.worker_id for row in rows}

    def assigned_worker(self, session: Session, key: CheckpointKey,
                        *, hot_scopes=()) -> str | None:
        shard = shard_key_for(key, hot_scopes=hot_scopes)
        row = session.execute(
            select(ShardAssignment).where(
                ShardAssignment.shard_key == shard)
        ).scalar_one_or_none()
        return None if row is None else row.worker_id
