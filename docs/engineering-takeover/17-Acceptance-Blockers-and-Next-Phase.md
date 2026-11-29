# 17 - Priorities pointer, coverage pointer and next phase (v1.0, audit-only)

Scope statement: this is a bounded audit package, NOT a complete takeover. What was and was not examined is in doc 15 (per-file ledger) and in doc 18 section 6 (final coverage boundary). Severity labels come from doc 13. "Run" = reproduced locally on real service code with synthetic data. "Static" = read only. Product intent that nobody documented stays UNKNOWN (doc 14).

## A. Priorities
Single source: evidence/central_findings_registry.csv (tier column) and doc 18 section 1, rules in doc 19 section 6. This doc does not restate or re-rank findings. The earlier "Fix batch 1" list (F-32, F-44, F-41, F-03, F-15) contradicted doc 18 (F-44 belongs to the monitoring chain; F-15 needs decision D3 first) and is removed.

## B. Coverage boundary and not tested
The authoritative boundary is doc 18 section 6. Items that stay UNVERIFIED for lack of safe access: real Telegram session and initData flow, live Binance feed, Redis/REDIS_URL state, a full API+Bot+Watcher run on PostgreSQL, real-channel publication, production config and data, load and cost, compliance, dependency advisories. Product-intent items stay UNKNOWN (doc 14).

## C. Recommended next phase (needs separate authorization; this audit changed nothing)
Follow doc 12. In short: owner decisions (doc 14) first; then the groups in doc 12 phase order; every fix ships with its repro turned into a regression test (docs/engineering-takeover/repro/run_all.py is the acceptance checklist); a PostgreSQL CI job; a test bot and test channel acceptance run with explicit approval and credentials.

## D. Groups
Groups are the chain column of the registry (MON, NUM, ACC, OUT, PAR, HIST). No priority is implied by the order here; tiers decide.
