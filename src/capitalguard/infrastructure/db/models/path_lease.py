"""Worker lease / fencing ownership rows (architecture audit 4.5).

``path_leases`` is the liveness half of path ownership: one row per
(venue, market, symbol) scope naming the current owner worker, the
checkpoint generation it owns, the assignment epoch under which it
acquired, and a lease expiry judged only by the database clock.  The
safety half stays where it already lives -- the monotonic generation
on ``evaluation_checkpoints`` -- and this table never mints a parallel
token: acquiring a lease is what authorizes raising that generation,
and the generation recorded here is exactly the checkpoint's.

``shard_assignments`` is the audited virtual-shard -> worker map:
fixed virtual shards (hash of the scope) plus a dedicated shard per
hot symbol, stamped with a monotonically increasing assignment epoch
so a stale coordinator can never overwrite a newer assignment.

No lifecycle or financial rule lives here; this is ownership
bookkeeping only.  ``alert_service`` wiring is a later step, after
the bot-slowness owner releases that file.
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Column, DateTime, Integer, String, UniqueConstraint)

from .base import Base


class PathLease(Base):
    __tablename__ = "path_leases"
    __table_args__ = (
        UniqueConstraint(
            "venue", "market", "symbol", name="uq_path_lease_scope"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False)
    # Worker identity that currently owns the path.  Never cleared on
    # expiry/evacuation: the last owner stays named for audit until a
    # CAS acquisition by a new owner replaces it.
    owner_id = Column(String(128), nullable=False)
    # The evaluation-checkpoint generation this owner acquired.  It
    # rises only when ownership changes hands (or a new incarnation
    # re-acquires after expiry/evacuation), never on renewal.
    generation = Column(BigInteger, nullable=False)
    # Assignment epoch (shard map version) under which the owner
    # acquired; a lease from an older epoch is visible as such.
    assignment_epoch = Column(BigInteger, nullable=False, default=0,
                              server_default="0")
    # active | evacuating | evacuated.  Acquisition CAS succeeds only
    # when the row is absent, expired (database clock), or evacuated;
    # an evacuating owner still holds the path until it commits its
    # checkpoint at the drain bound and evacuates.
    state = Column(String(16), nullable=False, default="active",
                   server_default="active")
    # Rebalance drain bound: the old owner stops receiving work past
    # this agg_id and evacuates only once the checkpoint marker has
    # durably reached it.
    drain_until_agg_id = Column(BigInteger, nullable=True)
    # Lease expiry, always written and judged with the database
    # clock (CURRENT_TIMESTAMP), never a worker's local clock.
    expires_at = Column(DateTime(timezone=True), nullable=False)
    acquired_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc))


class ShardAssignment(Base):
    __tablename__ = "shard_assignments"

    # "shard:042" for a virtual shard, "hot:binance:Futures:BTCUSDT"
    # for a hot symbol's dedicated shard.
    shard_key = Column(String(96), primary_key=True)
    worker_id = Column(String(128), nullable=False)
    # Monotonic assignment epoch; writes at an epoch that is not
    # strictly newer than the stored one are refused whole.
    epoch = Column(BigInteger, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc))
