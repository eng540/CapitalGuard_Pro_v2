# CapitalGuard R4 Operational Runbook

## Purpose and release scope

This runbook governs the paired Railway services: **Core** owns financial, lifecycle, historical-evidence, and publication data; **Web** owns sessions, preferences, and presentation-only state. The production system currently operates as a controlled, non-commercial release. `BILLING_ENABLED=false` remains mandatory, and there is no Copy Trading or automatic execution path.

## Health and service ownership

Read the active production hostnames from the intended Railway project's Core and Web service settings. Do not use historical hostnames, the duplicate Railway project, or the Web hostname to check Core readiness.

| Service | Health endpoint | Expected response | Owner data boundary |
|---|---|---|---|
| Core | Active Core hostname, `/ready` | HTTP 200, `status=ok`, `runtime_status=ready`, and the intended full `build_commit`. | Recommendations, trades, lifecycle, historical evidence, outbox, owner commands. |
| Web | Active Web hostname, `/health` | HTTP 200, `status=ok`, `service=capitalguard-web`. Confirm the Web commit separately in its deployment record; `/health` does not identify it. | Telegram sessions, Web preferences, saved comparisons, Web audit events. |

The Web Admin page must show **Ready** before an owner treats an empty Owner Review queue as a real empty queue. An `Error` state must not be replaced with preview records.

## Operational objectives

| Signal | Initial operating target | Breach response |
|---|---|---|
| Core and Web health | Both healthy in scheduled manual checks and after each deployment. | Stop operational changes; inspect Railway deploy logs and roll back the affected service if the previous revision is known-good. |
| Core read path | No unresolved `401`, `403`, or `5xx` from the server-to-server adapter during owner verification. | Recheck `API_KEY` in Core, `CAPITALGUARD_CORE_API_KEY` in Web, and `CAPITALGUARD_OWNER_TELEGRAM_ID`; never place these in `VITE_` variables. |
| Publication outbox | No sustained `PENDING`, `PROCESSING`, `RETRY`, or `FAILED` backlog. | Review the operations feed, delivery error, channel configuration, and retry policy before manual retry. |
| Historical integrity | No historical record becomes a live recommendation, `UserTrade`, or publication delivery. | Treat as severity 1; suspend ingestion, preserve audit evidence, and investigate before any restart. |
| Owner commands | Every review or evidence action has an idempotency key and a Core audit record. | Do not repeat manually until the existing command audit record has been checked. |

## Severity and response

| Severity | Examples | First action | Recovery evidence |
|---|---|---|---|
| S1 | Live/historical boundary violation, credential disclosure, unintended trade execution. | Disable impacted command path, rotate the affected secret, preserve logs and audit IDs. | Owner incident record, corrected deployment, regression test. |
| S2 | Core unavailable, migration failure, sustained publication failure. | Halt deployments, inspect logs, roll back to last known-good revision. | Health response restored and affected queue reconciled. |
| S3 | Empty Admin feed, stale UI, non-critical channel retry. | Confirm Ready/Error state, inspect safe server log code, correct configuration or deploy. | UI and event-feed verification screenshot. |

## Deployment and rollback

Before production deployment, CI, build, and migration checks must be green. Deploy `main` only. After deployment, confirm `db:migrate`/Alembic output, both health endpoints, Telegram Mini App login, and the Admin Ready state. If a release fails, use Railway deployment history to redeploy the last known-good revision; do not edit historical Alembic migrations to resolve a production issue.

**Version/schema compatibility gate (official rollback):** redeploying a previous release does not pass the schema-downgrade gate, so redeploy only through `bash scripts/redeploy_previous_release.sh <target-release-sha> --project-id <id> --environment <name> --service <name>` (requires the Railway CLI authenticated for that destination, as in `railway-manual-deploy.yml`). There is no operator-supplied redeploy command: the procedure itself owns the switch. The operator names no public URL and supplies no database URL: before any check or switch the procedure resolves that one destination identity against the target service itself through the official Railway CLI (`railway variable list` and `railway domain list` for that exact project/environment/service), binds the service's own `DATABASE_URL` and its own public domain into one verified destination, runs the compatibility check on that database (over any ambient `DATABASE_URL`), reads `/ready` at that domain, deploys to that same service, and re-proves the destination immediately before switching. A database or readiness point belonging to another service, an unresolved reference, or an unverifiable/drifted destination is a declared refusal (exit 2) with zero switching, before the deploy mechanism is called. It pins the target to its full immutable SHA, derives its alembic head from that release's own tree, runs the compatibility check against that head, materializes exactly that commit in a clean detached worktree and verifies its HEAD equals the pinned identity, reads the active build identity from `/ready` `build_commit`, If the destination already serves the pinned identity it reports «الهدف مفعّل بالفعل» and switches nothing -- a no-op is never announced as a switch. Otherwise it snapshots the destination's deployment ids (`railway deployment list` for the same project/environment/service) immediately before switching, switches exactly once through the official Railway CLI mechanism (`railway up --detach --json` -- the one path that returns the deployment id, as a single JSON result object carrying `deploymentId` once the build is queued; attached `--json` alone ends with a bare status object carrying no id) from the verified checkout, retains the deployment id returned by that call itself, polls that id inside the same pinned destination together with `/ready`, and proves the switch only when that returned id -- absent from the pre-switch snapshot, so neither stale nor foreign -- reaches `SUCCESS` in the same destination's deployment list together with the active `build_commit` equalling the pinned identity; a new deployment merely appearing in the list proves nothing about whose request created it, a matching SHA alone proves nothing, and a switch call that succeeds but returns no deployment id, or that times out after submission has begun (losing the response does not prove the request never arrived), is submitted-but-unproven (exit 3), never success: the deployment may already have been submitted, it is reported as exactly that, and it is never automatically resubmitted. Any mismatch or unknown identity before the switch is a declared refusal (exit 2) with zero switching; a switch whose resulting identity is not proven to match exits 3 and is never reported as success; never redeploy a previous release outside this procedure. A declared refusal means a live owner restriction would land on a pre-controls target or the schema is newer than the target: open every surface from the owner panel (a recorded decision), downgrade the schema, re-run the check, and only then redeploy — or stay on the compatible version. The entrypoint also refuses declared before migrations when the schema revision is unknown to the binary being activated, and application startup refuses to serve an incompatible pair. Never bypass a refusal by editing `alembic_version` by hand.

## Backup and restore drill

Before any export, the owner approves the destination, encryption and key custody, retention, and a **separate, empty, non-production restore target**. Never restore over either production database. An empty backup inventory, unverified destination, or untested restore does not pass this gate.

1. For each service, record the source, capture time, and intended RPO/RTO.
2. Confirm a current encrypted Core backup and a separate encrypted Web backup in the approved destination. Do not export production data to an unapproved destination.
3. Restore each into its own isolated target with production integrations and outbound jobs disabled. Check target identity before restoring.
4. Verify Core Alembic and Web Drizzle schema/migration status on the restore targets.
5. Verify masked row integrity and the Core/Web data boundary. Check auth configuration without using production credentials in the restore targets.
6. Record artifact age, time to verified recovery, masked checksum or row-count evidence, operator, and issues. Record which backups are retained and when the drill targets are eligible for cleanup.

### Historical masked evidence

The owner completed a separate Core and Web logical restore drill on **21 August 2026**. Both restores, schema checks, and masked table-integrity checks passed; observed recovery took about **45 seconds**, from a snapshot less than **five minutes** old. The temporary targets were removed, and production health stayed `ok`. See [`RESTORE_DRILL_EVIDENCE_20260821.md`](./RESTORE_DRILL_EVIDENCE_20260821.md). These were measurements for that drill, not current recovery guarantees. A later synthetic-data drill verifies the mechanism only; it is not evidence of encrypted production backups or current production recovery.

## Secret rotation evidence

The owner completed a masked rotation of the Core API service key, Web JWT secret, and Web PostgreSQL credentials on **22 August 2026**. The revoked credential received HTTP `401`, the current credential received HTTP `200`, and both Core and Web health endpoints remained `ok`. No secret values, database URLs, or identifiers are recorded. See [`SECRET_ROTATION_EVIDENCE_20260822.md`](./SECRET_ROTATION_EVIDENCE_20260822.md).

## R4/R5 evidence checklist

| Evidence | Status required before R5 commercial review |
|---|---|
| Core and Web health verification after the current release | Complete for the current operational slice. |
| Telegram-first session and owner RBAC verification | Complete for the current operational slice. |
| Owner Review/Evidence audit and empty/error state verification | Complete for the current operational slice. |
| Operations-feed route and protected unauthenticated probe | Complete for the current operational slice. |
| Core and Web PostgreSQL backup-and-restore drill | Open for current production: verify separately retained encrypted artifacts and timed, isolated restores for both databases. The August drill remains historical evidence. |
| Defined observation window with no unresolved S1/S2 incident | Pending elapsed-time evidence. |
| Formal commercial, legal, privacy, support, and pricing approval | Pending separate product decision. |

Until every pending row is evidenced and approved, R5 is **HOLD**. A technical `PASS` in the release-gate service is not commercial authorization.

## Current operational decision

Keep the production backup-and-restore gate open until both databases meet the evidence requirements above. Do not use healthy services, an earlier drill, or a successful synthetic mechanism test as proof that current production data is recoverable. Feature development, Telegram authentication, read-only Core views, historical review, and Owner Review remain non-commercial.
