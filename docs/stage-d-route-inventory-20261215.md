# Stage D intake route inventory (#726, head f69f625)

Every historical-intake route, its entry point, service path, storage writes and
precedence rules, on the exact draft head. This map supports the owner's route
approval; it is not itself an approval.

## Telegram intake (private chat, owner-bound)

| Route | Entry point | Service path | Durable writes |
| --- | --- | --- | --- |
| Ordinary Direct forward (AUTO) | `direct_historical_forward_handler`, MessageHandler FORWARDED & private, group 0 (`historical_forwarding_handler.py:1265`, registered :2829) | `FrictionlessIngestionService.stage_owned_direct_intake` | One batch + receipt + revision + temporal decision, atomic (`frictionless_ingestion_service.py:366`) |
| Explicit BATCH | `/historical_forward_start <channel_code>` → ConversationHandler STAGING (`historical_forwarding_handler.py:2800-2828`) | `HistoricalForwardingService.start_batch` + `stage_message` per forward | Batch, one receipt + revision per message, insert-savepoint reattach on retry |
| Explicit SINGLE | `/historical_forward_one <channel_code>` → same conversation, single message | same as BATCH | same |
| Post-SINGLE Direct replay | ordinary Direct handler, before the AI reader | exact committed same-owner receiver receipt recognition (f69) | none new on exact replay; changed content rejected; fresh receiver takes ordinary path |
| Preview decisions | CallbackQueryHandler `PREVIEW_ACTION_PREFIX` (:2840) | preview commit/discard | per existing preview flow |
| Supporting commands | `/historical_channels`, `/historical_forward_status`, `/historical_forward_review`, `/historical_forward_ingest` (:2836-2839) | read / ingest | per command |
| Sweepers | AI retry sweeper; receipt retry sweeper dark unless `HISTORICAL_AI_RECEIPT_RETRY_ENABLED=1` (:2801-2803) | retry queued AI reads | none when dark |

## Web intake (authenticated, owner-scoped)

| Route | Entry point | Service path | Durable writes |
| --- | --- | --- | --- |
| Create import | `POST /api/webapp/historical/intake` (`webapp.py:933`) | `HistoricalWebIntakeService.create_batch_once` (:227) - operation key required; keyless rejected with reload/upgrade guidance, zero writes | `web_command_audit` row + batch + receipts + revisions in one transaction |
| List / detail / report | GET `/historical/intake`, `/{batch_id}`, `/{batch_id}/report` (:959,:1018,:976) | `get_batch`, `batch_report` | none; also expose committed Telegram Direct intake to the same account |
| Correction | POST `/historical/intake/{batch_id}/items/{item_id}/correction` (:993) | `correct_item` (:571), idempotency key | correction through the G1-G5 chain; originals immutable |
| Owner review / retry | `/owner/review-batches*`, `ingest-evidence`, `replay-binance`, `materialize`, `continuum-handoff/*`, `g6-replay`, `historical-receipts/{id}/replay-retry` (:1035-1243) | review, evidence, replay | per route; review/retry only, not new intake |

## Frontend forms (one mutation, one POST each)

- `Historical.tsx` at `/historical`; `SmartDropzone.tsx` at `/app`, `/radar`, `/smart` (aliases, `App.tsx:26-38`).
- Both generate an operation UUID (`crypto.randomUUID`) and send it with the intake POST. Same-tab reload may reuse the latest unconfirmed key after manual re-entry of matching input (fingerprint + UUID only, never raw input, nothing auto-sent).

## Shared storage and identity model

- Tables: `historical_import_batches`, `historical_forward_receipts`, `historical_message_revisions`, `temporal_forward_decisions`, `web_command_audit`. No schema change in #726.
- Owner-bound: every route keys on the authenticated/owner identity; Web provenance stays unverified, Telegram origin stays verified; Web source metadata retained on the receipt.
- Precedence: durable receiver key beats re-arriving source reference; opaque receiver slot beats a valid source retry; a stored intake decision wins over source reuse.

## Characterized limits (evidence, not open proofs)

- Concurrent uncommitted duplicate processing is not exactly-once by design; the committed-receipt guards engage after commit.
- Post-commit acknowledgement is not a delivery guarantee; ambiguous-send policy unchanged (owner decision pending).
- Process exit between commit and Telegram reply: intake recoverable via owned Web reads only; no Telegram-only durable recovery or finalizer restart (test `test_direct_telegram_batch_is_recoverable_from_owned_web_reads_without_a_reply`). A reply-finalization outbox would be a notification change needing owner approval.
- Legacy rows (written by 140e2d0) verified compatible on disposable PG: re-forward reattaches, legacy Web batch readable and correctable, keyed resubmit creates a distinct batch by design.

## Decisions still with the owner

1. Approve this route inventory as the business route map.
2. Ambiguous-send / Telegram reply-finalization policy.
3. Cutover: verify serving Core enforces keys and served clients send them (checklist separate).
