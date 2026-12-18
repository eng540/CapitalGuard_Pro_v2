# Historical channel audit: first slice

In Historical, choose **public channel link** or **proven forward**. The public path accepts a `t.me` channel profile, reads only Telegram's public preview, and shows how far it got. A post URL, private channel URL or invitation does not start a public audit. The forward path selects a user's already-stored Telegram forward and shows only its own recorded simulation, if one exists; it never reads private channel history. Existing intake and delivery-audit controls are unchanged.

## Scope and counting

The first public sample is the newest visible posts, at most three pages and 60 posts. This is an initial read budget, not a platform or product ceiling. Pagination uses only the older cursor that matches the public preview page; redirects, media fetches, cookies and account sign-in aren't used. Dates and access time are shown. Edited-marked posts are not replayed, and a missing marker does not prove that a visible post was never edited or deleted. No results describe the full channel.

The unit is one observed post. Denominator = observed minus explicit exclusions. Reposts, exact duplicate text, identified claims of previous outcomes, and identifiable analysis without numbers can be excluded. Missing timestamps or text, unreconciled reads, insufficient OHLCV, incomplete windows and ambiguous/unavailable Core runs stay in the denominator as non-auditable. A public snapshot uses only a standalone text recommendation and its 24-hour horizon after the visible publish time; it does not follow later messages or invent unavailable prices. A sample outcome tally is shown only after the bounded read finishes, all observations are settled, and at least 20 full replays cover 80% of the denominator. Those requirements are display thresholds, not statistical significance. No grade, ranking, or channel promotion is produced.

## Existing engines and source labels

The public path stays `PUBLIC_CHANNEL_PREVIEW` with no ownership proof. Historical Web Intake stages the receipts into the existing actor-scoped historical batch. The configured AI-only historical reader and its source checks feed existing semantic materialization and G4/G5. The existing G6 replays the accepted historical slice. Missing/unavailable readings never trigger a fallback parser. The stored price-source name, data-as-of status and fetched timestamp travel as Core data; no venue name or fallback is invented by the Web app. Public snapshots never get forward provenance, canonical Telegram identity, publication, portfolio, or ranking effects.

## Enable, verify, and roll back

`CHANNEL_AUDIT_ENABLED=1` enables Core's dedicated endpoints. Default is off. The existing Historical read carries the same flag, so the Web doesn't mount the audit section or request audit endpoints while off. No second flag or discovery request is needed. Live use requires the existing no-new-cost historical reader, existing market-data service and PostgreSQL. Progress and settled item counts are saved as the job runs. An interrupted audit is not automatically resubmitted. Disabling the flag blocks requests and hides the section without deleting saved history. No schema migration is required. Roll back by disabling the flag and reverting the audit changes after active jobs stop. Never purge existing batches as part of the revert.

Pending before any flag activation (not part of this merge):

- Verify by targeted research and tests that ranking, wallet, publishing and statistics surfaces never pick up public-preview signals.
- Fix aged-but-still-running job accounting. Add a progress heartbeat or count active work independently of age so an active audit cannot disappear from the two-job limit after 20 minutes. Prove the cap under overlapping starts before turning on the flag.

The test suite covers an isolated public profile snapshot through real intake, AI routing with a fixture response, G5 and real G6 with fixture candles, plus owner isolation, source failure, denominator arithmetic and lack of a verdict for small samples. In a real-channel smoke test, distinguish source acquisition and a recorded audit from real AI/market evidence; a provider outage or missing credential is not a successful replay.
