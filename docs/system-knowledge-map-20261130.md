# CapitalGuard Pro v2: system knowledge map (verified from code)

Date: 2026-11-30. Code state: `deploy-clean` at commit 10fd5d33 (plus local v13, not deployed).
Legend: **[V]** read in code during this review. **[N]** not verified (stated from memory of earlier work or inferred). Paths are under `src/capitalguard/`.
No golden-trade data and no secrets are in this file.

## 0. Two separate products in one bot

| Flow | Entry | Creates a live recommendation? | Tracking |
|---|---|---|---|
| Live analyst flow | `/newrec`, `/rec`, `/editor` (`interfaces/telegram/conversation_handlers.py`) | Yes, after review card + channel picker [V] | Alert stream (Binance futures aggTrade) [V from /ready field], strategy engine `application/strategy/engine.py` [N: not read] |
| Historical flow ("recommendation received from a channel") | Any private forward (`direct_historical_forward_handler`, `interfaces/telegram/historical_forwarding_handler.py:831`) | **Never.** `LiveReviewService` has `creates_live_entity=False`; auto progression "never creates live trading state" (`historical_forwarding_service.py:708`) [V] | Replay on candles, informational |

## 1. Historical flow, step by step

### Stage 1: message in
- Handler: `direct_historical_forward_handler` (`historical_forwarding_handler.py:831`). Only private chats; filter `FORWARDED & ~COMMAND & PRIVATE` (registered at ~1440) [V].
- Origin: `_origin_details` / `_forwarded_input` (lines 73, 89) read source chat id, message id, title, timestamp. Without a verifiable `source_chat_id` nothing is staged; the user gets "unverified reading" text or a non-signal reply (lines ~920-935) [V].
- Albums: debounce via `_auto_job_name` + `run_once(_finalize_auto_batch_job, AUTO_DEBOUNCE_SECONDS)`; one summary card per batch (line 330 onward) [V].

### Stage 2: classification + extraction (text)
- Routing contract: `application/services/historical_ai_routing.py` [V]. Outcomes: `LOCAL_PARSED`, `AI_PARSED`, `LOCAL_KEPT`, `NON_SIGNAL`, `PROVIDER_FAILURE`.
- Local parser first (`HistoricalParserService`), AI service only when local is not PARSED. Mode `HISTORICAL_AI_ROUTING_MODE=AI_FIRST` makes AI lead and the local parser the fallback (default off) [V].
- AI call has a 25 s total deadline (`AI_TOTAL_DEADLINE_SECONDS`). Failure classes that count as provider failure: `validation_error, provider_rate_limited, provider_unavailable, llm_unexpected, image_service_not_configured, telegram_file_unavailable, ai_http_error, ai_unreachable, ai_unexpected` [V].
- Nothing is staged for NON_SIGNAL or PROVIDER_FAILURE; provider failures are deferred/retried (`historical_ai_retry.py`, sweeper every 30 s; it never calls the replay service) [V].
- Empty extraction is never saved (`_all_empty`, line 710) [V].

### Stage 3: classification + extraction (image)
- `route_image(ImageParsingService().parse_image_from_file_id)` (`application/services/image_parsing_service.py:63`). The bot posts **only** `{user_id, image_url}` to the ai-service; the caption never reaches the image reader (`ai_service/schemas.py:22-27`) [V]. Therefore image title and caption are independent reads.
- HTTP 429/5xx map to `provider_rate_limited` / `provider_unavailable`; `x-no-signal-routes` header carries how many routes read the image and found no signal [V].

### Stage 4: staging and materialization
- `FrictionlessIngestionService.discover_source`, `start_or_reuse_auto_batch`, `stage_direct_message` create the channel, batch and receipt [V: calls read; internals N].
- Decision reading is stored on the receipt: `receipt.metadata_json["decision_reading"]`; semantic projection in `["semantic_projection"]` (`_materialize_historical_content`, line 126) [V].
- Semantic projection: `HistoricalSemanticMaterializationService._build_projection` (`historical_semantic_materialization_service.py`) [V]. Status values `SUCCESS | INCOMPLETE | CONFLICT | AMBIGUOUS`. Fields `ASSET, DIRECTION, ENTRY, STOP_LOSS, TARGET` are required; each field with more than one distinct value is a conflict.
- **Asset rule (policy):** when an image is the source and its asset is missing or unusable, a caption word never stands in (`asset_source_issue = IMAGE_ASSET_MISSING_OR_INVALID`). Exception added in v12: exact agreement of the image chart title (BASE/USDT-style) and the caption hashtags/cashtags (exactly one base) gives `BASEUSDT`, evidence `IMAGE_TITLE_CAPTION_AGREE` [V].
- **Market rule:** explicit image market, else caption words FUTURES/PERP or SPOT, else the receipt's default (the photo handler default is FUTURES for `DIRECT_AUTO`), else unspecified. With `HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED=true` an unspecified market no longer blocks; the replay uses a labelled assumed series (`_fetch_market`, `historical_market_replay_service.py:855`) [V].
- Entry range: stored entry is the first value; `entry_high` is display only and only when the range is sane (within 2x, consistent with stop) (`_entry_range_high`) [V]. Bug seen: some cards show only the first bound or a reversed range (open item).
- Image-printed market word (SPOT in the picture) is not read by `_market_value` (only `image_payload["market"]` and caption text) [V]. Open item.

### Stage 5: temporal decision
`application/services/temporal_decision_service.py` [V]:
| Mode | Condition | Reason codes |
|---|---|---|
| CONFLICT_REVIEW | timeline conflict | `TIMELINE_PARENT_CONFLICT, MANUAL_RECONCILIATION_REQUIRED` |
| DUPLICATE | duplicate flag | `SOURCE_REVISION_ALREADY_SEEN` |
| UNVERIFIED_TIME | no verified origin | `SOURCE_ORIGIN_UNVERIFIED, HISTORICAL_ONLY` |
| EDITED_AFTER_MARKET | edit after event time | `EDIT_AFTER_EVENT_TIME, NEW_REVISION_REQUIRED` |
| UPDATE_EVENT / CLOSED_EVENT | update or terminal event | `TIMELINE_UPDATE` / `TERMINAL_EVENT`, `APPEND_ONLY_TIMELINE` |
| HISTORICAL_RECONSTRUCTION | age >= 3600 s | `SOURCE_AGE_EXCEEDS_HISTORICAL_TRANSITION, REPLAY_REQUIRED` |
| LIVE_ELIGIBLE | age <= 180 s, payload complete, price valid | `FRESH_SOURCE_WITHIN_ENTRY_ENVELOPE, LIVE_REVIEW_REQUIRED` |
| LIVE_STALE | everything else | age/price reasons from `PriceValidityService` |
Both stale modes show the card label "توصية تاريخية". A live price is fetched only when the message is <= 180 s old and parsed with an asset (`direct_historical_forward_handler`, ~line 960) [V].

### Stage 6: replay gate and auto progression
- `HistoricalReplayGateService.assess` (`historical_replay_gate_service.py`) reason codes: `PARSER_NOT_COMPLETE`, `TIMELINE_RECONCILIATION_FAILED`, `HISTORICAL_OHLCV_MISSING`, `PARSER_COMPLETE`, `TIMELINE_CONSISTENT`, `HISTORICAL_OHLCV_AVAILABLE` [V].
- `HistoricalForwardingService.auto_progress_canonical_batch` (`historical_forwarding_service.py:699`) [V]. Per receipt:
  1. `DUPLICATE` receipts: refresh `_duplicate_resolution`, call `retry_g6` when a previous receipt exists, return `ALREADY_REGISTERED` item.
  2. `STAGED`: needs a revision, a draft (`NEW_RECOMMENDATION`), and `semantic_materialization.status == SUCCESS`. Block reasons (all `AUTO_PROGRESS_BLOCKED:`): `REVISION_NOT_FOUND, DRAFT_NOT_FOUND, SEMANTIC_REVIEW_REQUIRED, DRAFT_REVIEW_REQUIRED, CANDIDATE_PROVENANCE_INCOMPLETE, CANDIDATE_CONFLICT, CANDIDATE_REVIEW_REQUIRED, EVIDENCE_NOT_CREATED`. Unexpected errors become `PROGRESSION_FAILED` with `AUTO_PROGRESS_FAILED:<ExceptionType>`.
  3. A WARNING log "Semantic gate blocked receipt_id=... status=... missing=[...] conflicting=[...]" names the field names behind `SEMANTIC_REVIEW_REQUIRED` (names only, no values). **This is the first place to look for any card that never replays.**
  4. Success creates the signal via `HistoricalSignalMaterializationService.materialize`; draft accepted by system policy `HISTORICAL_AUTO_PROGRESS_V1`, `human_reviewer: false`, `live_activation: false`.

### Stage 7: replay and candles
- Interval by age (`_auto_replay_interval`, line 634): <=2 d 5m; <=10 d 15m; <=45 d 1h; <=180 d 4h; else 1d [V]. Window: signal decision time to now (`replay_end`).
- `HistoricalMarketReplayService.replay_g6` (`historical_market_replay_service.py:859`) [V]. Validation error strings: "Replay window is invalid or in the future", "G6 requires a matching G5 materialization", "Historical candle provider returned no evidence", plus candle validation errors. Market fallback: futures series first, then spot, labelled on the card.
- Symbol sent to Binance: `_provider_symbol` (BASE -> BASEUSDT; known quote kept; trailing-USD pairs not yet mapped) [V].
- Run identity: request fingerprint (signal, materialization, window, interval, limit, series). A stored run with status COMPLETED / COMPLETED_UNVERIFIABLE / REPLAY_PARTIAL is returned from cache, **except** (since v10a) a REPLAY_PARTIAL whose reason is `NO_EVIDENCE_REASON`, which is re-fetched [V].
- Run statuses: `RUNNING, COMPLETED, COMPLETED_UNVERIFIABLE, REPLAY_PARTIAL, FAILED` [V]. Termination reasons seen: `LIFECYCLE_UNVERIFIABLE`, `DATA_TRUNCATED_WHILE_ACTIVE`.
- Hit logic (`_candle_target_hit`, `_candle_stop_hit`, line 322): LONG target if `high >= level`, stop if `low <= stop`; SHORT mirrored. **Wick touch, not close.** A stop stated as "close 4h below" (SHELL) is therefore not modelled [V].
- Ambiguity: a candle touching the stop and a target, or the activation candle touching either, records an `AMBIGUOUS` event and the run ends `COMPLETED_UNVERIFIABLE` [V].
- Event types: `ACTIVATED, TP1..TPn, SL, CLOSE, AMBIGUOUS` [V].
- Replay decision authority (`historical_replay_decision_service.py`): actions `REUSE | REPROCESS`; reasons `NO_PREVIOUS_REPLAY, LEGACY_STILL_ACTIVE, FAILED, REPLAY_PARTIAL, STALE_ENGINE_VERSION, STALE_POLICY_VERSION, INVALID_COVERAGE, CURRENT_REPLAY_VALID` [V].
- No fees, no slippage; stated on the card (v10 work, not deployed).

### Stage 8: card
- Builder: `interfaces/telegram/presentation_adapter.py` `build_single_result_card` / `build_batch_summary`; timeline `financial_timeline.py` [V].
- Replay status -> text map (~line 400): `ALREADY_REGISTERED, BLOCKED, REVIEW_REQUIRED, REPLAY_PENDING, FAILED, REPLAY_FAILED, PROGRESSION_FAILED, PROVIDER_UNAVAILABLE, PARTIAL_WINDOW, PARTIAL`. **`REPLAY_PARTIAL` had no entry, so it fell to the generic "لم تكتمل بعد"** (fixed locally in v13, not deployed) [V].
- No asset: card says "لا محاكاة: الأصل غير مؤكد" (v12, deployed) [V].
- Review-needed line and conflicting-values line ("توجد قيم متعارضة") come from the semantic status [V].

### Stage 9: duplicates
- Identity strictly by source chat id + message id (`_duplicate_resolution`, `historical_forwarding_service.py:256`) [V]. Same text from a different message is a new observation.
- The duplicate card is rebuilt from stored data: the canonical signal if a signal exists, else (v11b, deployed) the same user's first receipt projection. Before v11b a first message that never became a signal produced an empty duplicate card [V].
- A re-forward re-runs `retry_g6` for the previous receipt; for runs that ended "no evidence" it now re-fetches (v10a) [V].

### Stage 10: audit tooling
- `/golden_replay_audit` (admin only, read only): `application/services/golden_replay_audit.py`, `interfaces/telegram/admin_commands.py`. Data from private env `GOLDEN_AUDIT_DATA_JSON` (sealed) or path. Verdicts `MATCH, MISMATCH, AMBIGUOUS, NOT_COMPARABLE, NO_DATA, FETCH_FAILED` [V].
- Window start for a card = posted time minus card duration; end = posted + 15 min. A MISMATCH is a finding to examine, not proof.

## 2. Roles and permissions
- `require_active_user`: user exists and `is_active` (`interfaces/telegram/auth.py:49`) [V].
- `require_analyst_user`: `user_type == ANALYST`; required to create live recommendations (`method_chosen` in `conversation_handlers.py`) [V]. Granted with admin `/makeanalyst` [V command exists; flow N].
- Admin: commands filtered by `ADMIN_USERNAMES` (`admin_filter`); `_is_admin` compares chat id to `TELEGRAM_ADMIN_CHAT_ID` (`admin_commands.py:242`) [V]. The golden audit uses the admin filter.
- Historical forwarding needs no analyst role (any active private user) [V: decorator list; N: full registration].
- Role requests (user asks to become analyst): design exists on branch `wip-role-requests`, not in production.

## 3. Live recommendation flow (for the gap study)
- Creation methods: Interactive builder (`/newrec`: asset, side, market, order type, prices, review, notes, channels), Quick `/rec SYMBOL SIDE ENTRY SL TP...` (always Futures + LIMIT), Editor `/editor` key:value (asset, side, entry, sl, tps, market, notes) [V `parsers.py:128-205`]. A Visual Creator web app button exists [V keyboards; N behaviour].
- Recommendation fields (`infrastructure/db/models/recommendation.py`) [V]: asset, side, entry, stop_loss, targets (JSON), status, order_type, exit_strategy (default CLOSE_AT_FINAL_TP), market, notes, open_size_percent, profit_stop_mode / price / trailing_value / active, break_even_after_profit_pct, break_even_buffer, timestamps. **Not present: leverage, margin type, risk %, position size, expiry, timeframe, per-target close %, scheduled publish.** (A `leverage` text extraction exists on the historical side only: `leverage_text.py`.)
- Management buttons [V keyboards]: refresh price, partial close, full close, risk/exit management (profit stop, trailing, break-even), edit data.
- Tracking: LIMIT becomes active when price reaches entry; targets and stop via the alert stream (`/ready` shows `alert_stream`) [V field; N engine internals].

## 4. Gap table (code side; live-experience column to be filled from the executor run)
| Need | Why an analyst needs it | Exists today (verified) | Proposed addition | Priority |
|---|---|---|---|---|
| Leverage | Futures calls always state it; risk and PnL% depend on it | No field in `Recommendation`; only historical text extraction | Optional integer field, 1-125, validated against asset max; shown on card; PnL shown unleveraged and leveraged | High |
| Margin type (isolated/cross) | Sets liquidation risk | None | Enum field on futures recs | Medium |
| Risk % / position size | Analysts size by risk | None (`open_size_percent` only) | Risk % input -> computed size given entry/stop; display only | Medium |
| Per-target close % | "30/30/40" splits are standard; measured P/L needs them | Targets are prices only; `open_size_percent` global | Per-target percent, must total 100 | High |
| Entry range / DCA | Real posts use ranges | Single entry only | Range with low/high, fill rule stated | High |
| Move SL to entry / trailing | Standard management | Profit-stop / trailing / break-even fields exist | Verify UI exposure at creation, not only after | Medium |
| Expiry / cancel if not filled | LIMIT orders hang forever | None found | Expiry time or "cancel if TP1 reached before entry" | High |
| Timeframe / thesis | Context for followers | `notes` only | Optional timeframe + short rationale fields | Low |
| Edit/cancel after publish | Mistakes happen | Edit and close menus exist; propagation to published posts [N] | Verify and show edit history on the channel post | Medium |
| Scheduling | Publish at a chosen time | None found | Scheduled publish | Low |
| Multi-channel | Same call to several channels | Channel picker exists (`AWAITING_CHANNELS`) | Verify multi-select | Medium |
| Templates | Repeat formats | None found | Saved templates | Low |
The "what the live run found" column and the experience log are pending the executor run (not yet done).

## 5. Diagnosis table: symptom -> possible cause -> where to check
| Symptom | Possible cause | Where to check |
|---|---|---|
| Card asset "—", entry/targets present | Image asset unusable and rule blocks caption word | Log "image asset reading: present=... length=... title_caption_agree=..." (v12); projection `asset_source_issue` |
| "توجد قيم متعارضة" | Two charts/posts in one image give different values for a field | `conflicting_fields` in the projection; log "Semantic gate blocked ... conflicting=[...]" |
| No replay at all | Semantic status not SUCCESS, or draft/candidate state | Log "Semantic gate blocked receipt_id=..."; item reason `AUTO_PROGRESS_BLOCKED:*` |
| Generic "لم تكتمل بعد" | Replay status REPLAY_PARTIAL had no text (fixed in v13) | `replay_status` in the card item |
| Replay partial, 0 events | Provider returned no candles (before v10a cached forever) | Log "replay empty fetch: asset market interval start end" |
| Replay partial with events | Trade active when data ended, or gapped coverage | Run `termination_reason = DATA_TRUNCATED_WHILE_ACTIVE`, `coverage_status` |
| Market "غير محدد" although image says SPOT | Image-printed market word not read | `_market_value` (reads image payload and caption only) |
| Duplicate card empty | First reading never became a signal | `_duplicate_resolution` (fixed in v11b for same user) |
| Hard "invalid symbol" | Bare asset sent to Binance | `_provider_symbol` (fixed in v8) |
| Audit MISMATCH | Estimated start, wick-vs-close stop, candle granularity, moved stops, source card quirks | Reason codes per mismatch (to be added to the audit command) |
| Stop stated "close below" not honoured | Engine uses wick touch | `_candle_stop_hit` |
| Fixture replays differ from the real market | Synthetic prices that the real market never reached | Check entry reached: first candle vs entry |
| Creation command refused | User is not an analyst | `require_analyst_user`; admin `/makeanalyst` |

## 6. Not verified (open)
- Internals of `FrictionlessIngestionService` staging, `HistoricalCanonicalMessage` creation, and `application/strategy/engine.py` (live tracking).
- Whether spot recommendations are tracked live (the alert stream is the futures stream).
- Publication to channels and edit propagation.
- Web app (Visual Creator) behaviour and the API router permissions.
- Per-step timings and Binance rate-limit behaviour under load (replay study PDF covers this; not re-verified here).

## 7. Gap table, detailed (location / how it exists / presentation / behavior / experience)
Rules for every row: proposed only, nothing built. "Today" = verified in code in section 3. Experience = taps for the analyst in the live creation flow.

| Feature | Location (screen/command) | How it exists / is entered | Presentation (analyst + channel card) | Behavior (rules, states, errors) | Experience (steps) |
|---|---|---|---|---|---|
| Leverage | /newrec after "market" step (futures only); /rec and /editor get an optional `Lev:` token/key | Integer 1-125, step button row (3/5/10/20/Custom). Today: none | Card line "Leverage: 10x"; review card shows liquidation distance % | Reject <1 or above the symbol max; hidden for Spot; stored on the Recommendation; PnL shown unleveraged and leveraged, both labelled | +1 tap in the builder, 0 extra in /rec (token) |
| Margin type | Same step as leverage | Isolated / Cross toggle, default Isolated | Card line next to leverage | Futures only; no effect on engine PnL, display only until liquidation is modelled | +1 tap |
| Risk % / position size | New optional step before review | Input: risk % of account and account size (saved per analyst) | Review card: "Risk 1% = size X at entry/stop" | Pure arithmetic from entry, stop, leverage; not shown on channel unless the analyst opts in; error if stop equals entry | +1-2 taps first time, 0 after (saved) |
| Per-target close % | Targets step: after each TP price a percent prompt | Percent per TP, default equal split; must total 100 | Card: "TP1 3.2 (30%)" | Validation total=100; engine uses it for realized PnL; partial-close button prefilled with it | +1 tap per target (or "equal split" 1 tap) |
| Entry range / DCA | Entry step: "single / range / DCA" | Low and high; DCA = list with weights | Card: "Entry 0.0235-0.0239"; today the historical card shows the first bound only (open bug) | Fill rule must be explicit: touch high = start, average fill; LONG low<high; stop outside the range; engine records average entry | +1 tap + 1 price |
| Expiry / cancel if not filled | Order-type step (LIMIT only) | Presets: 1h/4h/24h/none, or "cancel if TP1 hit first" | Card: "Valid until 14:00 UTC"; status EXPIRED | Auto-close unfilled orders; notify the channel; error if expiry in the past | +1 tap |
| Move SL to entry / trailing | Management menu exists; also expose at creation as "after TP1: SL to entry" | Choice button at targets step | Card: "After TP1: SL to entry" | Existing break-even / profit-stop fields; verify they trigger on spot (not verified) | +1 tap |
| Timeframe / thesis | Notes step | Short fields: timeframe, one-line rationale | Card: "TF 4h. Reason: ..." | Optional, length limited, no effect on engine | 0 if skipped |
| Edit / cancel after publish | Recommendation management panel | Edit data, close; today propagation to the published channel post is not verified | Edited post marked "edited" with history line | Edit locked after TP1; every edit logged; cancel only before entry fill | 2 taps |
| Scheduling | Channel picker step | "Publish now / at time" | Card shows nothing until sent; analyst sees "scheduled" list | Time in the analyst's timezone, store UTC; cancel scheduled item | +1 tap |
| Multi-channel | Channel picker | Multi-select exists (`AWAITING_CHANNELS`); confirm checkboxes | Confirmation lists channels | Per-channel failure shown, others still sent (not verified) | 1 tap per channel |
| Templates | /newrec first step | "Use template" picks saved defaults (market, leverage, split, notes) | Prefilled review card | Per analyst; edits never change a template unless "save" | -3 to -6 taps per call |

## 8. Required inputs per feature (field, validation, effect)
| Feature | Field(s) | Validation | Effect on risk / PnL / display |
|---|---|---|---|
| Leverage | `leverage:int` | 1 <= x <= symbol max; futures only | Leveraged PnL% = PnL% x leverage; liquidation price displayed; no effect on historical replay unless stated by the source |
| Margin type | `margin_mode:enum` | ISOLATED or CROSS | Display only until liquidation modelling exists |
| Risk % | `risk_pct:decimal`, account size | 0 < x <= 10 | Computed position size; PnL in account currency on the review card |
| Close splits | `target_close_pct[]` | sums to 100, same length as targets | Realized PnL = sum(split x target PnL); needed so measured replay P/L is not invented |
| Entry range | `entry_low`, `entry_high`, `fill_rule` | low < high, stop on the loss side of both | Average entry used in PnL and R multiple |
| Expiry | `valid_until` or `cancel_on` | future, UTC | Unfilled order closes without PnL |
| Timeframe / thesis | `timeframe`, `rationale` | length <= 200 | None |
| Schedule | `publish_at` | future, <= 30 days | None |

## 9. Live-run findings (executor, 8 paper recommendations R-000009..R-000016, private test channel)
Rule used below: a feature is "available" only with code evidence AND a live observation; "not available" only after a code search and a live attempt. Rows marked (code only) still wait for the live attempt.

CORRECTION. Sections 4 and 7 were written from the /rec, /editor and pin screens only. They marked several features missing that exist in the trade panel (opened from /open) and in the web app (/new). This section replaces those rows.

| Feature | Status | Where (code) | Live evidence | Presentation and experience |
|---|---|---|---|---|
| Create via /rec, /editor, builder | Available | commands.py, conversation_handlers.py | Live: 8 recs created | /rec with inline args re-shows usage (no "send it as next message" note). Builder: 4 steps, stale session swallows a typed asset ("لم أفهم") with no expiry notice. |
| Spot / Futures | Available | builder "Change Market", `Market:` line in /editor | Live: ADA SPOT tracked | The confirm card and the pin never show the market, so it cannot be verified after creation. |
| Order type LIMIT / MARKET / STOP_MARKET | Available | `order_type` column, builder buttons, web app | Live: SOL and DOGE MARKET | Clear. |
| Per-target close % | Available | `targets[].close_percent`, `60000@50` in the editor, percent bar in the web app | Live: confirm card shows "TPn (100%)" | Shown, but not editable from the confirm card. |
| Partial close of an open trade | Available | panel buttons Close 25% / 50% / custom % | Live: button seen on the trade detail | Works from /open, not from the pin. |
| Full close (market or price) | Available | panel | Live: button seen | |
| Move SL to breakeven, fixed profit stop, trailing stop | Available | "إدارة المخاطرة/الخروج", `profit_stop_*`, `break_even_*` | Live: menu seen. Trailing prompt says only "Enter Trailing Step: Reply here"; "0.5%" gave "Invalid number" | UX gap: accepted format is not stated. |
| Edit entry / SL / targets / notes after publish | Available | panel "تعديل البيانات" | Live: Edit Data button seen | The pin shows PENDING and offers no edit; edits live in /open. |
| Cancel before publish | Available | "Cancel Creation" | Live | After publish only Close exists. |
| Leverage | Partly | web app slider (create_trade.html) stored as note "Lev: Nx"; card shows it only if present | Live: pending the /new attempt | No leverage field in /rec, /editor or the builder; no column; display only. |
| Publish to channels | Available | Publish Now / Select Channels | Live | "Publish Now" does not say which channels. |
| Per-rec event history /events | Bug, fixed in v18 (deployed a8a3a5a9) | commands.py | Live: both displayed IDs rejected before the fix | Accepts R-000013, OWNER/R-000013, REC-..., T-/TRD-... and the internal number. |
| /help completeness | Gap | commands.py help text | Live: /help lists /start /portfolio /export /newrec /channels only | /rec /editor /open /events and admin commands are undocumented. |
| Admin audit command | Bug, fix ready (v19, in review) | admin_commands.py | Live: the bot was silent for ~4 minutes during the run | Audit now runs in the background. |
| Entry range / DCA on a recommendation | Not available | one `entry` column; the range exists only on forwarded historical cards | Live attempt pending | Display only on forwarded cards. |
| Expiry / time frame of a recommendation | Not available | no column; "expiry" exists only for chat sessions | Live attempt pending | |
| Risk % and position size | Not available to the user | RiskService / AutoTradeService exist, nothing calls them from a bot screen or web page | Live attempt pending | |
| Margin mode | Not available | no field anywhere | Live attempt pending | |

## 10. Open items for this map
Live attempts still owed for: leverage in /new, the four "not available" rows, and the live outcomes of the 8 recs as their levels trigger (XRP entry already triggered). Section 8 stays as the input specification for the missing features; the per-feature designs follow in a separate document.
