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

## Stage D Web key contract and rollout (not deployed)

The pre-key Core/Web revision has two repository callers: Historical (`/historical`) and SmartDropzone (`/app`, `/radar`, `/smart`). Both call `capitalguard.historicalIntake`, which uses one server-side Core adapter and one POST. These four paths are not four independent write routes. The documented Core POST also allows service-key callers; source inspection does not establish whether any out-of-repository client currently uses it. The GET routes, item corrections, replay commands, and Telegram paths do not call the Web create adapter.

Both maintained forms already supply a stable UUID per operation. The Web mutation and Core create route reject missing/invalid keys before an intake write. Stale clients must reload or upgrade, check their recent batches before resubmitting any earlier unconfirmed request, and use the same operation key for retries. No key is generated for a legacy request and matching content does not create an implicit operation identity. The existing batch list and detail still work without a key.

No production cutover is established by this change. Release approval still requires knowing the served Core revision, both served Web clients, and any separate service callers; old Core may accept an operation without honoring a key. Verify keyed replay and keyless rejection with an approved isolated fixture before announcing cutover. If rolling back a release, retain a Core version that honors keys and preserve audit rows, instead of silently reverting to a version that ignores keys while clients still expect replay protection.

### Recovering after storage loss (design only)

The existing batch list and detail can recover a result when the user recognizes a committed batch. They do not automatically identify the result of an unresolved submit whose key is gone. A future pre-issued resume reference would be minted before any intake write, owned by the authenticated actor, kept out of URLs/logs, and located through an authenticated resume action. On first submit it would bind to the exact validated request and use the existing keyed write path. On repeat it would return the existing owned batch for the same request or refuse a different request. Do not store raw draft text as part of this design. Cross-session discovery needs approval for which pending metadata is retained, the expiry window, and what happens to unresolved or completed references at expiry; a lost reference alone is never permission to create a new batch. No new endpoint, storage, retention period, or automatic resend is proposed for this increment.

## Verified ingress boundaries

| Input | Current registered owner | Isolated contract |
|---|---|---|
| Ordinary private channel forward | Direct historical handler | One owned `AUTO` batch/receipt and temporal decision; replayed receiver message produces no second stored effect. |
| Private channel forward during `/historical_forward_start` or `/historical_forward_one` | Historical staging conversation | One owned `BATCH` or `SINGLE` receipt. No Direct write or legacy parser fallback. `SINGLE` ends staging; the ordinary handler recognizes an exact redelivery from the owned committed receipt before invoking the reader. A new receiver message is evaluated normally, even if the source and text match. |
| Authenticated Historical or SmartDropzone submit | Shared Web mutation and Core write route | Same actor, operation key and payload resolve to one batch; a missing key is refused before writing. |

A pending channel-linking conversation has precedence over historical intake for its matching forward. Input formats, page aliases, review and retry operations are not additional create routes in this table. This is the tested repository behavior, not a complete business inventory or a live delivery claim.
