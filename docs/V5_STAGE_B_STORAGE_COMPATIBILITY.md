# Stage B storage: schema-compatible fallback (V5-01)

## Release gate

The baseline from #687 starts with `alembic upgrade head`. That image does not recognize the added Stage B revision. Once a database has that revision, returning to the unmodified #687 image can fail before the application starts. No automatic rollback to that image is claimed or permitted by this change.

## Fallback without changing stored data

- Keep a reviewed compatibility image built from the storage-only head, with the baseline runtime behavior and the migration graph that knows the Stage B revision. The storage-only PR maps the four columns as deferred ORM attributes for schema parity. It changes no startup command, business behavior, or legacy write path. An ordinary recommendation query does not load the new fields. Record the exact source SHA and immutable image digest before a live rollout is considered. Build and rehearse the image without pointing it at the existing service.
- The candidate runs the normal upgrade command. With the Stage B revision present it must be a no-op; it must neither downgrade nor stamp, skip migrations, clear fields, or silently backfill. Keep the legacy behavior and preserve all acceptance values.
- Before a future writer exists, prove that the fallback image actually starts on a disposable restored snapshot equivalent to the released schema, exposes the expected build and readiness, and can safely serve existing records. A later schema change needs its own compatibility proof. Once any v5-native records exist, a binary that can mutate them without the cohort fence is not an approved fallback; separately prove writer exclusion across startup, restart, restore, and rollback. Keeping the revision fixes graph compatibility, not writer safety.
- Release remains blocked until the reviewed image, runtime proof, destination scope and authorizations are available. No Railway rollback, live downgrade or new endpoint is proposed. If the rehearsal cannot prove startup and compatible behavior, do not migrate the live database.

## Isolated PostgreSQL proof in this PR

The test migrates a synthetic database and records exact rows including populated native fields. It reconstructs the old Alembic graph and runs the same migration command as the entrypoint, which rejects the unknown revision without changing those rows. The candidate graph then accepts `upgrade head` and leaves the version and rows unchanged. This is database-bootstrap evidence, not an image-level startup or live safety test.

The new revision sets a PostgreSQL transaction-local two-second DDL lock timeout. A busy table causes the migration to fail closed rather than waiting indefinitely. The isolated contention test holds a table lock, checks PostgreSQL `55P03`, verifies the prior revision and rows are intact, then succeeds after lock release. This is a lock-wait bound, not an uptime or retry guarantee.
