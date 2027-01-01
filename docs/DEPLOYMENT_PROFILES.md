# Deployment profiles — declared shape vs. runtime operation

Owner direction 2026-12-31 (hosting-separation ruling): CapitalGuard is
designed complete and host-agnostic; a deployment profile only sizes the
operating layer for the environment at hand. Hosting limits are solved by
expanding the environment, never by shrinking the system. Venue-official
limits (e.g. Binance weight/retention) and operational rules
(backpressure, idempotency, fencing, proof) bind in every profile.

## What operates today

- `DEPLOYMENT_PROFILE` presets (`compact`/`current`, `standard`,
  `scale`, `distributed`) apply numeric sizing values (queue sizes, lane
  caps, thread workers, DB pool, shadow/partition bounds) to existing
  settings. A value takes effect only where that setting already has a
  consumer. Explicit settings always override preset values.
- Profile/backend/role names are validated; unknown values fail fast.
- Defaults preserve the current small deployment exactly.

## Declared only — NOT runtime operation

The following are declarations of the intended shape and interfaces.
None of them is wired, and selecting them changes no runtime behaviour
beyond the numeric sizing above:

| Declaration | Meaning today | Not yet true |
|---|---|---|
| `scale` / `distributed` presets | Numeric sizing + declared backend names | No multi-host sharding, no extra processes/hosts started |
| `WORKER_ROLES` | Validated role vocabulary (`api,feed,evaluator,recovery,audit,outbox`) | No startup path starts/suppresses a role from it |
| `EVENT_BUS_BACKEND` (`none/postgres/nats/redpanda/kafka`) | Validated name | No event-bus adapter exists or connects |
| `COORDINATION_BACKEND` (`postgres/redis/nats`) | Validated name | No adapter selection; existing PostgreSQL coordination is not chosen by this setting |
| `OBJECT_STORE_BACKEND` (`none/filesystem/s3`) | Validated name | No object-store adapter exists or connects |
| `EventBusPort` / `CoordinationPort` / `ObjectStorePort` | Interface protocols in `infrastructure/deployment_profile.py` | Nothing implements or instantiates them |

The machine-readable form of this boundary is
`DECLARED_ONLY_PROFILES` and `RUNTIME_ACTIVATION` in
`src/capitalguard/infrastructure/deployment_profile.py`; every
`RUNTIME_ACTIVATION` entry is `False`. An entry may flip only in the
same change that ships the corresponding adapter/wiring and
live-verifies it. Until then, do not describe scale/distributed,
worker-role splitting, or any backend as operating, and do not claim
adapters exist.

## Upgrade path (when measured need appears)

Same code and contracts, larger environment: raise numeric settings by
configuration first; add role-gated startup, then adapters behind the
declared ports (broker only past a measured threshold), each with its
own implementation and live acceptance. Upgrading a profile must never
change evaluation, lifecycle or recovery logic.
