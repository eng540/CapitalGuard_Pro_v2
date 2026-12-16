# Core → Web Read Model Contract

## Purpose

`CapitalGuard Core` remains the sole financial source of truth. `CapitalGuard Web` may request a transient, server-to-server **read model**; it must not persist or reconstruct recommendations, trades, PnL, or historical evidence in Web PostgreSQL.

## Endpoint

`GET /api/webapp/read-models/trader/{telegram_id}`

| Requirement | Contract |
|---|---|
| Caller | CapitalGuard Web server only |
| Authentication | `Authorization: Bearer <Core API_KEY>` |
| Browser access | Forbidden; Web never exposes the key with a `VITE_` prefix |
| Identity binding | Web derives `telegram_id` from its signed Telegram-first session; it does not accept a client-selected ID |
| Response | Open positions, live-price snapshot, activated-portfolio performance, lifecycle funnel, response timestamp, and schema version |
| Writes | None |
| Web persistence | None for financial payloads; Web may store only preferences, sessions, and audit metadata |

## Failure semantics

| Status | Meaning | Web behavior |
|---|---|---|
| `401` | Service credential absent | Treat as configuration failure; do not retry from browser. |
| `403` | Service credential rejected | Treat as security event; stop data display and rotate server credential. |
| `404` | Telegram identity has no Core user | Display a deliberate empty/onboarding state. |
| `503` | Core dependency unavailable | Display cached-free degraded state and retry using server query policy. |

## Scope boundary

This contract deliberately excludes Owner Review commands, Evidence ingestion mutations, billing, Copy Trading, and historical record writes. Those require independently gated command APIs with role checks, idempotency keys, and audit events.

## Private paper event proof

The existing recommendation detail URL supports an explicit server-only projection:

`GET /api/webapp/read-models/trader/{telegram_id}/recommendations/{public_ref}?paper_proof=true`

- The trusted server still supplies the Core bearer credential and binds the actor to its trusted identity context. Never forward an actor ID selected by a browser. The default URL continues to return only a personal `UserTrade`, with the same contract as before. No public discovery route returns paper records.
- The proof projection requires the configured paper analyst ID, an active analyst account, and an exact `REC-…` reference matching a non-shadow, written-price BTCUSDT Spot paper BREAKOUT owned by that analyst. A foreign, inactive, non-paper, missing or malformed reference returns the same `404`.
- The uncached response contains committed ledger milestones in event timestamp / ledger order, UTC event timestamps, allowlisted numeric sequence, venue time, prices and close shares when stored, and the existing audit proof projection. It does not return keys, raw event metadata, revisions, or internal row IDs. An unavailable audit proof does not turn a market tick into an event. `FINAL_CLOSE` is the close milestone; only a recorded `reason: SL_HIT` identifies a stop. The venue timestamp and ledger timestamp are different clocks.
- Both projections fail closed if Core `API_KEY` is unset (`503`), the request lacks the bearer credential (`401`), or its credential does not match (`403`). The `503` message `Core service API key is not configured` is emitted before any DB read; it is not a missing case or a ledger failure. This code does not provision credentials. To use the route in production, a separately authorized operator must configure the matching server-only values in Core (`API_KEY`) and in the trusted Web server (`CAPITALGUARD_CORE_API_KEY`). Never log, paste, or expose the values to the browser. Validate using the existing server integration, not an unauthenticated request.
