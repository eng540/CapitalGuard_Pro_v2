# Declared exception: the Follow (WATCH) path does not go through ContinuumHandoffGate

Status: declared exception under v4.1 line 214 («كل مُستدعٍ يمر بالبوابة وباختيار شخصي/مراقبة، أو يُصرَّح باستثنائه صراحة في نص الـPR وفي الوثيقة مع سببه»). It is not a conformance claim for lines 114/255.

## Why the gate does not apply
`ContinuumHandoffGate` (application/services/continuum_handoff_gate.py:49) decides whether a replayed signal may become a LIVE personal entity (PENDING_ACTIVATION from `WebCommandService.execute_continuum_handoff`). A Follow item is created by `create_watch_from_candidate` (creation_service.py:761) with constants `_WATCH_STATUS = "WATCHLIST"` and `_WATCH_KIND = "WATCH"` (:115-116); any other status with kind WATCH is refused (:797). It is tracked outside the portfolio, never activated by Follow, never in a personal list. A conversion to a personal item is a separate step (`LifecycleService.convert_watch_to_personal_async`), which has NO caller in src today and which this PR leaves untouched. The gate is required there (see the guard).

## How the nine refusal reasons are covered on the WATCH path
| Gate reason | Where the WATCH path covers it |
|---|---|
| PARSE_INCOMPLETE | `from_reading` refuses SIDE/ASSET/TARGETS/MARKET/ENTRY_PENDING/number errors (domain/signal_candidate.py:72-111, :56-68) before any row exists |
| SOURCE_NOT_TRUSTED | The source is the owner's own import batch: `batch.requested_by_user_id != db_user.id` refuses (historical_forwarding_handler.py:1845) |
| REPLAY_EVIDENCE_UNVERIFIED | NO ANALOGUE. Follow does not require verified replay evidence. It adopts the card's run end as the marker, fills the gap with the same evaluator, and writes a WATCH_REPLAY_PARTIAL event when the gap could not be checked |
| LIFECYCLE_NOT_ACTIVE | No live entity: the row is WATCHLIST/WATCH by constants (creation_service.py:115-116, :797) |
| LIVE_ENTITY_ALREADY_EXISTS | Dedup ledger (creation_service.py, `dedup_service.check_and_record` and the `duplicate` result) plus one row per batch: the batch is locked (`with_for_update`, historical_forwarding_handler.py:1843) and `watch_result` / `watch_deferred` answer a second press (:1849-1854) |
| PROTECTION_POLICY_INVALID_OR_MISSING | No ProtectionPolicy object is built (no analogue as a policy). The stop is mandatory in the candidate (`stop_loss: Decimal`, signal_candidate.py:35) and Follow places no order |
| EXPLICIT_CONSENT_REQUIRED | The owner's own button press on their batch card (`_watch_press`, owner-only), and for an assumed market a second explicit market confirm (item 1b) |
| IDEMPOTENCY_KEY_REQUIRED | The locked batch row and its `watch_result` / `watch_deferred` record are the key: a second or concurrent press creates no second row |
| AUDIT_CONTEXT_NOT_READY | NO ANALOGUE. Follow writes its own keyed UserTradeEvent rows (FORWARDED, WATCH_*), not a gate audit record |

`replay_evidence_verified` and `audit_ready` have no analogue on the WATCH path. That is part of the declaration.

## What stays outside the exception
The absence of an explicit personal/watch choice in «متابعة» (v4.1 4د-1) is NOT covered by this exception and stays listed as a departure. No watch/personal choice is added here.

## What the guard pins (tests/test_gate_callers_20261209.py)
- The only callers of `ContinuumHandoffGate` are `assess_continuum_handoff` (web_command_service.py:540) and `execute_continuum_handoff` (:592).
- In `execute_continuum_handoff` the gate decision and the `if not decision.approved` return come before the creation hinge call.
- `convert_watch_to_personal_async` has no caller today. A future caller must sit in a function that also evaluates the gate, else the test fails.
- `tracking_kind = "PERSONAL"` is assigned only in that conversion function.
