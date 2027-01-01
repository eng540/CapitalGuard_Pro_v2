"""Adaptive deployment profiles (owner direction 2026-12-31 21:24 Aden).

CapitalGuard is designed for its final requirements, independent of any
host.  A deployment profile only sizes the operating layer -- queues,
lanes, threads, pools, worker roles and optional infrastructure
backends -- for the environment at hand.  Upgrading a profile never
changes evaluation, lifecycle or recovery logic, and no profile is an
architectural ceiling: explicit settings always override preset values,
and larger environments raise them by configuration alone.

Constraint taxonomy, kept distinct everywhere:
- hosting constraints: CPU/RAM/disk of the chosen environment; solved
  by expanding the environment, never by shrinking the system;
- external-provider constraints: venue weight/retention, Telegram
  limits; binding in every profile;
- financial constraints: what the owner chooses to spend;
- operational constraints: backpressure, idempotency, fencing and
  proof rules; correct at every scale.

DECLARED-ONLY BOUNDARY (read this before citing scale/distributed):
the ``scale`` and ``distributed`` presets, ``WORKER_ROLES``, the
backend names below and the ``*Port`` protocols are declarations of
the intended deployment shape and interfaces.  They are NOT runtime
activation and this module ships NO adapters:

- selecting ``scale``/``distributed`` only applies the preset's
  numeric sizing values to existing settings (effective only where a
  setting already has a consumer) and records the declared backend
  names; it does not connect to NATS/Redpanda/Kafka/Redis/S3, start
  extra processes/hosts, or shard anything;
- ``WORKER_ROLES`` is parsed and validated only; no startup path
  reads it to start or suppress a role, so every process still runs
  exactly what it ran before this declaration existed;
- ``EVENT_BUS_BACKEND`` / ``COORDINATION_BACKEND`` /
  ``OBJECT_STORE_BACKEND`` are validated names only; no code selects
  an implementation from them (existing PostgreSQL coordination is
  unaffected and is not chosen by ``COORDINATION_BACKEND``);
- the ``*Port`` protocols declare interfaces for a future adapter;
  nothing in this codebase implements or instantiates them.

Runtime adapters, role-gated startup and multi-host operation each
require their own implementation and live acceptance before they may
be described as operating.  See docs/DEPLOYMENT_PROFILES.md.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

# Declared worker-role vocabulary for the intended one-codebase shape
# (one process, several processes on one host, or many hosts, with
# identical ownership/lease/fencing contracts).  DECLARED ONLY: no
# startup path consumes this set to start or suppress a role yet.
WORKER_ROLES = frozenset({
    "api", "feed", "evaluator", "recovery", "audit", "outbox",
})

# Declared backend-name vocabulary.  Optional infrastructure, when a
# measured need appears, is to be reached only through the ports
# below and never forced on small environments.  DECLARED ONLY: these
# names validate configuration; no adapter is selected or connected.
EVENT_BUS_BACKENDS = frozenset({"none", "postgres", "nats", "redpanda", "kafka"})
COORDINATION_BACKENDS = frozenset({"postgres", "redis", "nats"})
OBJECT_STORE_BACKENDS = frozenset({"none", "filesystem", "s3"})

# Machine-readable form of the declared-only boundary above, so tests
# and reviewers cannot mistake a declaration for runtime operation.
# Flip an entry only in the same change that ships and live-verifies
# the corresponding adapter/wiring.
DECLARED_ONLY_PROFILES = frozenset({"scale", "distributed"})
RUNTIME_ACTIVATION: dict[str, bool] = {
    "worker_role_gated_startup": False,
    "event_bus_adapter": False,
    "coordination_adapter_selection": False,
    "object_store_adapter": False,
    "multi_host_sharding": False,
}


@runtime_checkable
class EventBusPort(Protocol):
    """Declared interface only -- no adapter implements this yet.

    Intended contract: at-least-once event transport; PostgreSQL
    stays decision truth.
    """

    async def publish(self, topic: str, payload: bytes) -> None: ...
    async def subscribe(self, topic: str, group: str): ...


@runtime_checkable
class CoordinationPort(Protocol):
    """Declared interface only -- no adapter implements this yet.

    Intended contract: lease/fencing coordination; generation
    checks stay in the DB.
    """

    async def acquire(self, key: str, owner: str, ttl_seconds: float): ...
    async def renew(self, key: str, owner: str, generation: int) -> bool: ...
    async def release(self, key: str, owner: str, generation: int) -> bool: ...


@runtime_checkable
class ObjectStorePort(Protocol):
    """Declared interface only -- no adapter implements this yet.

    Intended contract: evidence archive storage;
    manifest/fingerprint live in PostgreSQL.
    """

    async def put(self, key: str, data: bytes) -> str: ...
    async def get(self, key: str) -> bytes: ...


# Presets size the operating layer only.  Values are starting points an
# operator tunes from measured resource requirements; hosting tests
# determine required resources, never a capability ceiling.  For
# scale/distributed the numeric values are sizing declarations applied
# to existing settings, while their backend entries are declared names
# only -- selecting the preset activates no adapter or extra host
# (see DECLARED-ONLY BOUNDARY in the module docstring).
DEPLOYMENT_PROFILES: dict[str, dict[str, object]] = {
    # One process, limited resources: every role embedded.
    "compact": {},
    # Declared shape: several processes on one host, roles split,
    # same contracts.  Numeric sizing only; no role gating yet.
    "standard": {
        "ROUTER_QUEUE_SIZE": 20_000,
        "SYMBOL_QUEUE_SIZE": 5_000,
        "DISPATCH_PARKED_MAX_PER_KEY": 100_000,
        "RESOURCE_LANE_RECOVERY_CAP": 8,
        "RESOURCE_LANE_SIMULATION_CAP": 4,
        "RESOURCE_LANE_AUDIT_CAP": 8,
        "CORE_IO_THREAD_WORKERS": 32,
        "ALERT_DB_THREAD_WORKERS": 32,
        "DB_POOL_SIZE": 20,
        "DB_MAX_OVERFLOW": 40,
        "EVENT_LOG_SHADOW_MAX_QUEUE": 200_000,
        "PATH_PARTITIONS_MAX_QUEUE_PER_PATH": 10_000,
        "PATH_PARTITIONS_MAX_TOTAL_BYTES": 512 * 1024 * 1024,
    },
    # DECLARED ONLY: intended multiple-host shape (evaluators/recovery
    # sharded by symbol ownership).  No sharding/adapter runs today.
    "scale": {
        "ROUTER_QUEUE_SIZE": 200_000,
        "SYMBOL_QUEUE_SIZE": 50_000,
        "DISPATCH_PARKED_MAX_PER_KEY": 1_000_000,
        "RESOURCE_LANE_RECOVERY_CAP": 64,
        "RESOURCE_LANE_SIMULATION_CAP": 16,
        "RESOURCE_LANE_AUDIT_CAP": 32,
        "CORE_IO_THREAD_WORKERS": 128,
        "ALERT_DB_THREAD_WORKERS": 128,
        "DB_POOL_SIZE": 100,
        "DB_MAX_OVERFLOW": 200,
        "EVENT_LOG_SHADOW_MAX_QUEUE": 2_000_000,
        "EVENT_LOG_SHADOW_BATCH_SIZE": 5_000,
        "EVENT_LOG_SHADOW_MAX_QUEUE_BYTES": 512 * 1024 * 1024,
        "EVENT_LOG_SHADOW_MAX_TOTAL_BYTES": 64 * 1024**3,
        "PATH_PARTITIONS_MAX_QUEUE_PER_PATH": 100_000,
        "PATH_PARTITIONS_MAX_BYTES_PER_PATH": 256 * 1024 * 1024,
        "PATH_PARTITIONS_MAX_TOTAL_BYTES": 16 * 1024**3,
        "EVENT_BUS_BACKEND": "nats",
        "OBJECT_STORE_BACKEND": "s3",
    },
    # DECLARED ONLY: intended distributed-cloud shape (same logic,
    # infrastructure behind ports).  No adapter/host is added today.
    "distributed": {
        "ROUTER_QUEUE_SIZE": 1_000_000,
        "SYMBOL_QUEUE_SIZE": 200_000,
        "DISPATCH_PARKED_MAX_PER_KEY": 5_000_000,
        "RESOURCE_LANE_RECOVERY_CAP": 256,
        "RESOURCE_LANE_SIMULATION_CAP": 64,
        "RESOURCE_LANE_AUDIT_CAP": 128,
        "CORE_IO_THREAD_WORKERS": 256,
        "ALERT_DB_THREAD_WORKERS": 256,
        "DB_POOL_SIZE": 200,
        "DB_MAX_OVERFLOW": 400,
        "EVENT_LOG_SHADOW_MAX_QUEUE": 10_000_000,
        "EVENT_LOG_SHADOW_BATCH_SIZE": 20_000,
        "EVENT_LOG_SHADOW_MAX_QUEUE_BYTES": 2 * 1024**3,
        "EVENT_LOG_SHADOW_MAX_TOTAL_BYTES": 1024**4,
        "PATH_PARTITIONS_MAX_QUEUE_PER_PATH": 500_000,
        "PATH_PARTITIONS_MAX_BYTES_PER_PATH": 1024**3,
        "PATH_PARTITIONS_MAX_TOTAL_BYTES": 64 * 1024**3,
        "EVENT_BUS_BACKEND": "nats",
        "COORDINATION_BACKEND": "postgres",
        "OBJECT_STORE_BACKEND": "s3",
    },
}
# Legacy name for the current small deployment.
DEPLOYMENT_PROFILES["current"] = DEPLOYMENT_PROFILES["compact"]


def profile_preset(name: str) -> dict[str, object]:
    try:
        return dict(DEPLOYMENT_PROFILES[name.strip().lower()])
    except KeyError:
        raise ValueError(
            f"unknown DEPLOYMENT_PROFILE {name!r}; expected one of "
            f"{sorted(DEPLOYMENT_PROFILES)}") from None


def parse_worker_roles(raw: str) -> frozenset[str]:
    roles = frozenset(r.strip().lower() for r in raw.split(",") if r.strip())
    unknown = roles - WORKER_ROLES
    if unknown or not roles:
        raise ValueError(
            f"WORKER_ROLES must be a non-empty subset of "
            f"{sorted(WORKER_ROLES)}; got {sorted(roles)}")
    return roles
