# Historical Intake Usage

## Purpose

The existing Historical workspace accepts one message, multiple messages, or a batch through the current Web interface. The intake is historical and non-commercial: it does not create a live recommendation, `UserTrade`, order, publication, or copy-trading action.

## Supported input modes

| Mode | Input | Source confidence | Notes |
|---|---|---|---|
| `PASTE` | One or more text messages | `UNVERIFIED` | Separate multiple messages with a line containing `---`. |
| `UPLOAD` | `.txt`, `.json`, or `.csv` content | `UNVERIFIED` unless source IDs are present | JSON arrays are treated as multiple items. |
| `TELEGRAM_EXPORT` | Telegram export JSON with `messages` or `records` | `UNVERIFIED` (the channel and message IDs are typed by the user in the web payload, so they are stored but not trusted) | Channel and message IDs are kept for traceability. |
| Telegram Forward | Existing Telegram bot flow | Existing Telegram provenance | Uses the existing frictionless ingestion and auto-batch services. |

## Processing lifecycle

```text
Input 1..N
→ HistoricalImportBatch
→ HistoricalForwardReceipt per item
→ Canonical message/revision memory
→ Parser and semantic materialization
→ Preview with per-item status
→ Owner Review
→ Evidence Ingestion
→ G5 HistoricalSignal materialization
→ G6 Market Replay
→ Outcome Reconciliation
→ Item Report + Batch Report
```

The Web facade reuses `HistoricalImportBatch`, `HistoricalForwardReceipt`, `HistoricalMessageFoundationService`, `HistoricalSemanticMaterializationService`, and the existing evidence, replay, reconciliation, and read-model services. It does not create a parallel storage model or a second replay engine.

## Web API surface

All endpoints require the existing Core service key and a registered `actor_telegram_id`:

```text
POST /api/webapp/historical/intake
GET  /api/webapp/historical/intake?actor_telegram_id=<id>
GET  /api/webapp/historical/intake/<batch_id>?actor_telegram_id=<id>
GET  /api/webapp/historical/intake/<batch_id>/report?actor_telegram_id=<id>
```

The Web tRPC layer exposes the same operations to the current authenticated Historical page. The page displays item identity, order, source verification, missing fields, conflicts, batch counts, and the next action from Core.

## Batch semantics

A batch supports `1..N` items up to the current safety limit of 5,000 items. Each item retains an `item_key`, order, content hash, raw text, source metadata, and processing status. Duplicate content within a batch is rejected without creating another receipt. A partial batch is marked in metadata and remains resumable through the existing batch identity.

Unverified Web Paste/Upload content is stored with an explicit `WEB_UNVERIFIED` canonical source identity. It can be reviewed and evidence-ingested, but its lack of external source proof remains visible and is not silently converted into Telegram provenance.

## Safety boundaries

Historical processing never routes into the live recommendation or trading lifecycle. G5/G6 approval, market evidence, and owner review remain explicit. Ranking, Trust release, Trading, Copy Trading, and G8 are outside this intake surface.

## Stage D Web compatibility and rollout (proposed, not enabled)

The pre-key Core/Web revision has two repository callers: Historical (`/historical`) and SmartDropzone (`/app`, `/radar`, `/smart`). Both call `capitalguard.historicalIntake`, which uses one server-side Core adapter and one POST. These four paths are not four independent write routes. The documented Core POST also allows service-key callers; source inspection does not establish whether any out-of-repository client currently uses it. The GET routes, item corrections, replay commands, and Telegram paths do not call the Web create adapter.

1. **Core first, compatibility open.** After release approval, verify the exact serving Core actually honors the key. On an approved isolated fixture, two matching requests with the same authenticated actor and key must yield one batch and one command audit row; a different operation key must still allow an intentional repeat. A successful response from an older Core is not proof it honored the key.
2. **Update known callers.** Both maintained Web forms supply a stable key per operation; stale clients and independently managed callers need separate confirmation. Keep Core compatibility open while identifying keyless traffic using only approved, aggregate observations. Record neither request content nor keys or actor identifiers for this check. Do not infer that no legacy traffic exists from a repository search. Verify the covered callers, observation window, and authority to cut over before requiring the key.
3. **Enforce only after approval.** Reject keyless creation before any write. Do not generate a new key on behalf of an old caller or derive one from identical content: neither can distinguish a retry from two intended imports. If compatibility must be restored, reopen the keyless admission path while retaining keyed replay and existing audit rows. Do not roll a live service back to a revision that silently ignores keys while callers expect replay safety. Use the existing owned batch read after an uncertain older or keyless write; do not automatically submit again.

### Recovering after storage loss (design only)

The existing batch list and detail can recover a result when the user recognizes a committed batch. They do not automatically identify the result of an unresolved submit whose key is gone. A future pre-issued resume reference would be minted before any intake write, owned by the authenticated actor, kept out of URLs/logs, and located through an authenticated resume action. On first submit it would bind to the exact validated request and use the existing keyed write path. On repeat it would return the existing owned batch for the same request or refuse a different request. Do not store raw draft text as part of this design. Cross-session discovery needs approval for which pending metadata is retained, the expiry window, and what happens to unresolved or completed references at expiry; a lost reference alone is never permission to create a new batch. No new endpoint, storage, retention period, or automatic resend is proposed for this increment.
