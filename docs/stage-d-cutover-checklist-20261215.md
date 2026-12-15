# Stage D cutover checklist (#726)

Ordered verification for taking the keyed-intake contract live. Nothing here is
an authorization; each step names its evidence.

## 0. Pre-merge
- [ ] Rebase the draft (f69f625 + docs 90429ab8) onto current main (14a06506 at writing); resolve; fresh hosted CI green on the exact rebased head.
- [ ] Owner approval of the route inventory (docs/stage-d-route-inventory-20261215.md).
- [ ] Owner decisions recorded: ambiguous-send / Telegram reply-finalization policy; acceptance that keyless legacy callers are rejected by design.

## 1. Deploy order (two services deploy from main)
- Core image (Dockerfile) contains no frontend build; the Web app is a separate Railway service with root `frontend` and its own Postgres (frontend/POSTGRESQL_WEB_SERVICE_SETUP.md).
- Web-first: new forms send keys, old Core ignores them - short unprotected window, no user-visible failures.
- Core-first: keyless cached clients are rejected with upgrade guidance - visible, intentional, zero-write failures until Web lands.
- [ ] Owner picks the order; both services must land before verification.

## 2. Post-deploy verification (single authorized checks, test environment)
- [ ] Core serving revision: GET /ready build_commit == merge commit SHA (never assumed).
- [ ] Key enforcement: one keyless POST /api/webapp/historical/intake -> rejected with reload/upgrade guidance; owned list endpoint counts unchanged before/after (zero writes).
- [ ] Keyed round-trip: owner creates one test intake from each maintained form; batch appears once; same-key resubmit returns the same batch (no new row).
- [ ] Telegram: one ordinary Direct forward in the test chat -> exactly one receipt; re-forward reattaches (counts unchanged); explicit BATCH and SINGLE unchanged.
- [ ] Legacy data: one pre-upgrade batch report and one correction succeed (rehearsed on disposable PG 2026-12-15).

## 3. Rollback
- [ ] Revert the merge commit (auto-deploys the revert) or Railway redeploy of the previous revision. #726 has no migrations: no data reversal. Rows written under enforcement remain readable by old code (keys live in web_command_audit, which old code ignores). Web service rolls back via its own Railway deployment history.

## 4. Caveats
- A second Railway project (92c72f2c) receives main deploys via an integration of unknown owner; confirm the serving SHA on the service actually in use.
- Cached browser tabs running pre-#726 Web code will be rejected until reloaded (by design; guidance tells the user to reload).
- Server-side recovery after client storage loss is design only; no retention change in this stage.
