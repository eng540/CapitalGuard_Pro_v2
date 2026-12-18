# Historical channel audit: first slice

In Historical, choose **public channel link** or **proven forward**. The public path accepts a `t.me` channel profile, reads only Telegram's public preview, and shows how far it got. A post URL, private channel URL or invitation does not start a public audit. The forward path selects a user's already-stored Telegram forward and shows only its own recorded simulation, if one exists; it never reads private channel history. Existing intake and delivery-audit controls are unchanged.

## Scope and counting

The first public sample is the newest visible posts, at most three pages and 60 posts. This is an initial read budget, not a platform or product ceiling. Pagination uses only the older cursor that matches the public preview page; redirects, media fetches, cookies and account sign-in aren't used. Dates and access time are shown. Edited-marked posts are not replayed, and a missing marker does not prove that a visible post was never edited or deleted. No results describe the full channel.

The unit is one observed post. Denominator = observed minus explicit exclusions. Reposts, exact duplicate text, identified claims of previous outcomes, and identifiable analysis without numbers can be excluded. Missing timestamps or text, unreconciled reads, insufficient OHLCV, incomplete windows and ambiguous/unavailable Core runs stay in the denominator as non-auditable. A public snapshot uses only a standalone text recommendation and its 24-hour horizon after the visible publish time; it does not follow later messages or invent unavailable prices. A sample outcome tally is shown only after the bounded read finishes, all observations are settled, and at least 20 full replays cover 80% of the denominator. Those requirements are display thresholds, not statistical significance. No grade, ranking, or channel promotion is produced.

## Existing engines and source labels

The public path stays `PUBLIC_CHANNEL_PREVIEW` with no ownership proof. Historical Web Intake stages the receipts into the existing actor-scoped historical batch. The configured AI-only historical reader and its source checks feed existing semantic materialization and G4/G5. The existing G6 replays the accepted historical slice. Missing/unavailable readings never trigger a fallback parser. The stored price-source name, data-as-of status and fetched timestamp travel as Core data; no venue name or fallback is invented by the Web app. Public snapshots never get forward provenance, canonical Telegram identity, publication, portfolio, or ranking effects.

## Enable, verify, and roll back

`CHANNEL_AUDIT_ENABLED=1` enables Core's dedicated endpoints. Default is off. The existing Historical read carries the same flag, so the Web doesn't mount the audit section or request audit endpoints while off. No second flag or discovery request is needed. Live use requires the existing no-new-cost historical reader, existing market-data service and PostgreSQL. Progress and settled item counts are saved as the job runs. An interrupted audit is not automatically resubmitted. Disabling the flag blocks requests and hides the section without deleting saved history. No schema migration is required. Roll back by disabling the flag and reverting the audit changes after active jobs stop. Never purge existing batches as part of the revert.

The test suite covers an isolated public profile snapshot through real intake, AI routing with a fixture response, G5 and real G6 with fixture candles, plus owner isolation, source failure, denominator arithmetic and lack of a verdict for small samples. In a real-channel smoke test, distinguish source acquisition and a recorded audit from real AI/market evidence; a provider outage or missing credential is not a successful replay.

## Pre-activation candidate: isolation and capacity

The audit's public-preview source remains available to its own bounded G6 path and saved results. Regular historical wallet reads, Portfolio Builder, reputation/quality/readiness and the normal completion worker exclude that source. Publishing remains on its separate recommendation/outbox records. The tests replay a private synthetic observation through the existing audit and compare downstream results against positive ordinary-history controls. No live channel or publication is touched.

The public-preview evidence key starts `public-preview:batch:` and binds to its own receipt and content hash. An ordinary evidence key starts `telegram:` or `content:`. Both ingestion orders are tested with the same post ID, URI, timestamp and content, with and without canonical channel coordinates. Ordinary evidence and statistics remain intact and the preview stays out of those reads. At the earlier receipt/revision layer, public previews lack canonical Telegram coordinates and use an actor/batch-local receipt identity instead of the original Telegram message identity.

The 20-minute processing budget still stops starting new analysis, but age alone never releases a job's slot. The advisory transaction lock covers the count and insert, and `QUEUED` is in the first insert, before the reservation can commit or schedule work. Only a stored `FINISHED`, `SOURCE_INCOMPLETE` or `INTERRUPTED` phase releases capacity. Missing and unknown phases count as occupied. These cases, including invisibility to an independent PostgreSQL transaction before commit, are tested.

### Pre-activation limit: stalled worker recovery

This limit does not block merging with the flag off. A worker that dies before persisting a terminal phase intentionally keeps its slot. The owner-scoped status returns `age_seconds` since reservation creation and sets `age_warning` on known active phases from twenty minutes onward. The UI shows that the job may still be running and is still reserved. Age is not time since last progress, evidence of a dead worker, or permission to release the reservation. The stored phase does not change and normal progress polling continues.

From the approved Core environment, verify the intended database and run `python -m capitalguard.interfaces.channel_audit_inventory` with operator access and the configured PostgreSQL URL, while the flag is off. The command uses a read-only transaction, needs no audit HTTP call, and returns a count and rows with batch ID, stored phase, category (`ACTIVE`, `MISSING`, or `UNKNOWN`), UTC creation time and age in seconds. It neither prints links or actors nor updates records. A successful empty inventory explicitly reports `count: 0`; an error is not an empty inventory. Save the output privately and re-run after any future approved reconciliation for before/after evidence.

Before enabling the flag, actually collect the inventory and provide and exercise an executable reconciliation path that confirms the worker stopped before releasing its slot. Neither reconciliation, automatic takeover nor flag activation is part of this slice.
