# 17 - Priorities pointer, coverage pointer and next phase (v1.0, audit-only)

Scope statement: this is a bounded audit package, NOT a complete takeover. What was and was not examined is in doc 15 (per-file ledger) and in doc 18 section 6 (final coverage boundary). Severity labels come from doc 13. "Run" = reproduced locally on real service code with synthetic data. "Static" = read only. Product intent that nobody documented stays UNKNOWN (doc 14).

## A. Priorities
Priorities are defined once, in doc 18 (final synthesis): section 1 lists the release blockers (items 1-9) and the conditional blockers (only if the feature is enabled); sections 2-4 tier everything else (confirmed active-path defects, latent/dead-code, static or suspected). Severity, evidence class and repro for each finding are in doc 13. This doc does not restate or re-rank them.

## B. Coverage boundary and not tested
The authoritative boundary is doc 18 section 6. Items that stay UNVERIFIED for lack of safe access: real Telegram session and initData flow, live Binance feed, Redis/REDIS_URL state, a full API+Bot+Watcher run on PostgreSQL, real-channel publication, production config and data, load and cost, compliance, dependency advisories. Product-intent items stay UNKNOWN (doc 14).

## C. Recommended next phase (needs separate authorization; this audit changed nothing)
1. Owner decisions (doc 14): metric definitions, entry rule, order types. No code before these.
2. Fix batch 1 (small, testable, each with its repro as a regression test): F-32 `_assert_owner`; F-44 flip in the creation transaction; F-41 atomic claim + lease; F-03 auth_date check; F-15 auth on read routes.
3. Verification environment: add a PostgreSQL job that runs the pytest suite (parametrize conftest), add the differential live/replay test and the outbox race test.
4. Real-environment acceptance with a TEST bot and TEST channel (explicit approval and credentials needed): create/publish/update/close, outbox delivery, restart during background task.
5. Then re-run this audit's repro set as the acceptance checklist.

## D. Suggested fix batches by theme (grouping only; no priority implied, see doc 18 for tiers)
- Access and auth: F-15, F-03, F-04, F-32, F-43, F-42, F-47, F-74, F-46.
- Monitoring chain (test with a fake feed: two markets, new symbol after a rebuild, restart): F-49, F-56, F-44, F-33, F-75, F-11, F-57, F-54.
- Entry and order semantics (after owner decisions in doc 14): F-01, F-55, F-05, F-51, F-50, F-64.
- Numbers and metrics (after the metric decision): F-19, F-22, F-24, F-31, F-36, F-82, F-83.
- Outbox and persistence: F-41, F-16, F-63, F-73, F-79.
- Parsing and validation: F-59, F-62, F-66, F-77, F-71, F-72, F-65, F-58, F-60.
- Historical and replay: F-02, F-02b, F-26, F-67, F-68, F-69, F-45, F-61.
- Presentation and logging: F-48, F-70, F-76 (incl. keyboards), F-80, F-81.
- Cleanup of unwired or stale code: F-38, F-07, F-12, F-78, F-25, F-37, F-13.
