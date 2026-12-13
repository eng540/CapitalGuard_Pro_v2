# Stage B storage: schema-compatible fallback (V5-01)

## Release gate

The baseline from #687 starts with `alembic upgrade head`. That image does not recognize the added Stage B revision. Once a database has that revision, returning to the unmodified #687 image can fail before the application starts. No automatic rollback to that image is claimed or permitted by this change.

## Fallback without changing stored data

- Keep a reviewed compatibility image built from the baseline runtime with the full integrated migration graph. #715 alone lacks the progress revision and cannot be that image. Stage B columns are deferred ORM attributes for schema parity; ordinary recommendation queries do not load them. Record the exact source SHA and immutable image digest before a live rollout is considered. Build and rehearse the image without pointing it at the existing service.
- The candidate runs the normal upgrade command. With the Stage B revision present it must be a no-op; it must neither downgrade nor stamp, skip migrations, clear fields, or silently backfill. Keep the legacy behavior and preserve all acceptance values.
- Before a future writer exists, prove that the fallback image actually starts on a disposable restored snapshot equivalent to the released schema, exposes the expected build and readiness, and can safely serve existing records. A later schema change needs its own compatibility proof. Once any v5-native records exist, a binary that can mutate them without the cohort fence is not an approved fallback; separately prove writer exclusion across startup, restart, restore, and rollback. Keeping the revision fixes graph compatibility, not writer safety.
- Release remains blocked until the reviewed image, runtime proof, destination scope and authorizations are available. No Railway rollback, live downgrade or new endpoint is proposed. If the rehearsal cannot prove startup and compatible behavior, do not migrate the live database.

## Isolated PostgreSQL proof in this PR

The test migrates a synthetic database and records exact rows including populated native fields. It reconstructs the old Alembic graph and runs the same migration command as the entrypoint, which rejects the unknown revision without changing those rows. The candidate graph then accepts `upgrade head` and leaves the version and rows unchanged. This is database-bootstrap evidence, not an image-level startup or live safety test.

The new revision sets a PostgreSQL transaction-local two-second DDL lock timeout. A busy table causes the migration to fail closed rather than waiting indefinitely. The isolated contention test holds a table lock, checks PostgreSQL `55P03`, verifies the prior revision and rows are intact, then succeeds after lock release. This is a lock-wait bound, not an uptime or retry guarantee.

## Integrated candidate status on #689

- **V5-01:** The actual creation service stages explicit BREAKOUT acceptance with revision, eligibility timestamp and written-price policy in the Recommendation transaction. It does not create a separate Shadow evaluator or lane. The existing no-effect handoff latch also holds native acceptance until the same follow-up indexes and announces the symbol. Channel delivery is independent, and the lifecycle writer rechecks the latch under lock. Ordinary acceptance of BREAKOUT is blocked in default wiring; no provider is registered.
- **V5-02:** The original alert evaluator sends an explicitly marked Recommendation to the native branch, never to the legacy OHLC or profit-stop path. The existing LifecycleService locks and reloads the row, checks recommendation identity/revision, time and market, verifies the original interval and first point, then stages the status, entry event, and consumed checkpoint in the caller's transaction. No separate writer, no live provider and no requested change to the prior migration release hold.
- `tests/test_pg_stage_b_native_evaluator.py` proves real creation and evaluator integration for LONG/SHORT touch and crossing, HOLD on incomplete/wrong identity/no owner, rejection when acceptance is disabled, and atomic rollback and concurrent retry. Test-only sources cannot establish provider completeness or authority over the horizon. The acceptance-time check does not turn the clock into a venue boundary.
- Not ready to release: the authoritative per-market recovery adapter, persistent boundary/horizon ownership, old-binary writer exclusion, native LIMIT stop ordering, active native target/stop treatment, and the authorized existing handoff are still required. The currently connected BREAKOUT path provides entry only in tests; it must not be enabled before those gates. No release image or provider was approved by this diff.

**Single migration route:** `20261213_add_stage_b_acceptance` is carried by this integrated #689 candidate. #715 retains the comparison and review history only and stays held; do not merge or apply it separately. The migration still runs automatically at startup even when native acceptance is disabled. Promotion requires separate boot, recovery, writer compatibility and affected-service proof.

The integrated route also carries `20261213b_add_stage_b_progress`. The existing lifecycle writer stages entry status, the activation event, and a durable checkpoint at the consumed observation in one transaction. It retains the exact original bracket, series and asserted horizon in that checkpoint; a verified later point does not become consumed before the target/stop path exists. Restart consumption, authority of the supplied horizon before this first effect, sub-millisecond policy, and mixed-version writer fencing remain open. Compatible images must recognize both revisions, and populated progress cannot be dropped by the migration downgrade.
