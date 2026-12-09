# Other creation callers and ContinuumHandoffGate (v4.1 line 214, M3 scope)

Status: document only. The Follow (WATCH) path is declared in `docs/FOLLOW_GATE_EXCEPTION_20261209.md` (#671). This file covers the other creation callers named in the v4.1 M3 scope paragraph. **It does not close line 214**: the exceptions below are declared with their reason and still need the reviewer's and the owner's acceptance.

## What #589 covers and what it does not
`tests/test_creation_hinge_callers_20261208.py` (#589) is a **count guard**: it lists the files that call `create_trade_from_forwarding_async` and fails on a new one. It does **not** prove that a caller passes the gate or has an exception. So #589 covers none of the rows below as a gate; each row is a declared exception, not a conformance claim.

The gate decides whether a replayed historical signal may become a LIVE personal entity (continuum_handoff_gate.py:49, nine reason codes). The rows below do not take a replayed signal: that is the reason in each.

Line numbers are those of main `9ee7dd5a48765b320a1f43aa930174cef1bea47c`. v4.1 gave `creation_service.py:818-829` for the analyst-recommendation trade; on this main the code is in `create_trade_from_recommendation` (creation_service.py:965, status choice :980-983, the row :1028).

| # | Caller | What it creates | Gate? | Reason / coverage |
|---|---|---|---|---|
| 1 | Legacy forward review, `forward_parsing_handler.py:660` (`create_trade_from_forwarding_async`, CONFIRM action; the WATCH action at :654 goes through the WATCH writer instead) | `PENDING_ACTIVATION` (:632), no tracking_kind, so a personal row | **Exception, declared** | Input is the owner's own just-forwarded text after a review card; there is no replayed signal and no replay evidence to verify (`replay_evidence_verified` has no analogue). The CONFIRM press is the explicit consent. Validation and the dedup ledger run inside the hinge (creation_service.py:~805-848). `audit_ready` and a gate protection policy have no analogue. |
| 2 | `/log`, `log_handler.py:219` | `WATCHLIST` (:224) with `tracking_kind` None. **[L] Because None counts as personal (`UserTrade.is_personal`, recommendation.py:168-170), this row is a personal-kind row in WATCHLIST status, not a WATCH item.** | **Exception, declared** | The owner types their own trade and confirms a draft (`log_confirmation_handler`, owner-authenticated by `require_active_user`); no replayed signal. It does not appear as a live position until activated. Same hinge validation and dedup. The WATCHLIST-with-personal-kind shape is a fact of main, not changed here. |
| 3 | Analyst recommendation trade, `creation_service.py:965` `create_trade_from_recommendation` (entry: the `track_` deep link, `commands.py:193`) | `PENDING_ACTIVATION` or `ACTIVATED` from the recommendation's own status (:980-983); `CLOSED` is refused | **Exception, declared** (v4.1 §M3 already says so) | It tracks a recommendation an analyst published, not a replayed history. The recommendation exists and has its own lifecycle, so replay evidence does not apply. Duplicate: refused if the user already tracks it (`find_user_trade_by_source_id`, :973). Consent: the user opens the deep link. v4.1 marks "does it stay an exception" as [U] for M3 review. |
| 4 | Continuum bridge, `web_command_service.py` (`assess_continuum_handoff` :540, `execute_continuum_handoff` :592, creation at :625) | `PENDING_ACTIVATION`, source `CONTINUUM_HANDOFF` | **Passes the gate** (no exception) | It is the gate. Pinned by `tests/test_gate_callers_20261209.py` (#671): only these two functions evaluate the gate, and the refusal return precedes the creation call. |

## Not covered by these exceptions
- The absence of an explicit personal/watch choice at rows 1 and 3 (v4.1 4د-1) stays a listed departure; nothing here adds it.
- No behaviour, schema, guard or CI change in this PR.

## Open question for the reviewer and the owner
Whether rows 1 to 3 stay exceptions or must gain a gate-like check is a decision for the owner (row 3 is already marked [U] in v4.1). Until that is answered, line 214 is not declared closed.
