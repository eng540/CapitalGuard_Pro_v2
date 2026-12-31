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
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

# Worker roles are one codebase run as one process, several processes
# on one host, or many hosts.  A profile selects which roles a process
# runs; ownership/lease/fencing contracts are identical in every shape.
WORKER_ROLES = frozenset({
    "api", "feed", "evaluator", "recovery", "audit", "outbox",
})

# Optional infrastructure is reached only through these ports, so an
# event bus, coordination service or object store can be added when a
# measured need appears -- and is never forced on small environments.
EVENT_BUS_BACKENDS = frozenset({"none", "postgres", "nats", "redpanda", "kafka"})
COORDINATION_BACKENDS = frozenset({"postgres", "redis", "nats"})
OBJECT_STORE_BACKENDS = frozenset({"none", "filesystem", "s3"})


@runtime_checkable
class EventBusPort(Protocol):
    """At-least-once event transport; PostgreSQL stays decision truth."""

    async def publish(self, topic: str, payload: bytes) -> None: ...
    async def subscribe(self, topic: str, group: str): ...


@runtime_checkable
class CoordinationPort(Protocol):
    """Lease/fencing coordination; generation checks stay in the DB."""

    async def acquire(self, key: str, owner: str, ttl_seconds: float): ...
    async def renew(self, key: str, owner: str, generation: int) -> bool: ...
    async def release(self, key: str, owner: str, generation: int) -> bool: ...


@runtime_checkable
class ObjectStorePort(Protocol):
    """Evidence archive storage; manifest/fingerprint live in PostgreSQL."""

    async def put(self, key: str, data: bytes) -> str: ...
    async def get(self, key: str) -> bytes: ...


# Presets size the operating layer only.  Values are starting points an
# operator tunes from measured resource requirements; hosting tests
# determine required resources, never a capability ceiling.
DEPLOYMENT_PROFILES: dict[str, dict[str, object]] = {
    # One process, limited resources: every role embedded.
    "compact": {},
    # Several processes on one host: roles split, same contracts.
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
    # Multiple hosts: evaluators/recovery sharded by symbol ownership.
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
    # Distributed cloud: same logic, infrastructure added behind ports.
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
