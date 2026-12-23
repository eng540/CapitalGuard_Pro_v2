# Owner decisions register (CapitalGuard)

One row per decision the owner has already made. Check this file before asking or changing anything. A decided item is
never asked again. Every row names the test that fails if the behaviour regresses (`tests/<file>::<test>`), or `process`
for a rule about how we work that code cannot check. `tests/test_decisions_register_20261204.py` verifies that every
named test exists. Sources are owner message ids in the Telegram conversation.

Status: DONE (implemented + test), TODO (decided, implementation open, strict xfail test documents it), PROCESS.

<!-- REGISTER:BEGIN (machine-read: id | status | test) -->
| id | status | test |
|---|---|---|
| D01 | DONE | tests/test_plan_stage1_data_contract_20261222.py::test_absent_shares_equal_scenario_separate_outside_denominator |
| D02 | DONE | tests/test_equal_split_default_20261204.py::test_stated_shares_untouched |
| D03 | DONE | tests/test_cmp_entry_pending_20261204.py::test_numbered_entry_is_a_pending_order_at_that_price |
| D04 | DONE | tests/test_decisions_register_20261204.py::test_d04_unnumbered_cmp_is_an_immediate_entry_at_post_time_price |
| D05 | DONE | tests/test_decisions_register_20261204.py::test_d05_no_market_entry_comparison_line |
| D06 | DONE | tests/test_decisions_register_20261204.py::test_d06_single_truth_is_never_the_default |
| D07 | DONE | tests/test_decisions_register_20261204.py::test_d07_immediate_execution_is_off |
| D08 | DONE | tests/test_decisions_register_20261204.py::test_d08_local_rules_reader_path_is_removed |
| D09 | DONE | tests/test_receipt_retry_cycle_20261204.py |
| D10 | DONE | tests/test_provider_router.py |
| D11 | DONE | tests/test_share_validation_20261204.py::test_shares_over_100_refused |
| D12 | DONE | tests/test_golden_external_20261204.py |
| D13 | DONE | tests/test_closed_btc_shares_20261204.py::test_printed_shares_absent_from_ai_never_reach_the_projection |
| D14 | DONE | tests/test_multi_entry_icp_20261204.py::test_unweighted_second_leg_path_runs_return_unresolved |
| D15 | DONE | tests/test_stop_close_ai_first_20261204.py::test_ai_first_reading_carries_a_verified_stop_close_to_the_projection |
| D16 | DONE | tests/test_decisions_register_20261204.py::test_d16_stop_on_a_frame_means_candle_close_on_that_frame |
| D17 | DONE | tests/test_analyst_upgrade_flow_20261204.py |
| D18 | DONE | tests/test_measurement_candles_g6_20261204.py |
| D19 | DONE | tests/test_decisions_register_20261204.py::test_d19_declared_result_is_shown_separately_from_the_simulated_one |
| D20 | PROCESS | process |
| D21 | PROCESS | process |
| D22 | PROCESS | process |
| D23 | PROCESS | process |
| D24 | PROCESS | process |
| D25 | DONE | tests/test_closed_post_is_a_recommendation_20261204.py::test_complete_trade_closed_post_is_not_a_closed_event |
| D26 | DONE | tests/test_closed_post_is_a_recommendation_20261204.py::test_unstated_market_defaults_to_futures_and_is_named |
| D27 | DONE | tests/test_zone_edge_order_20261205.py::test_zone_is_one_order_at_first_touched_edge_short |
| D28 | DONE | tests/test_zone_edge_order_20261205.py::test_ai_service_keeps_the_reading_and_stamps_flags |
<!-- REGISTER:END -->

## Decisions

- D01 (59212842) Source states NO closing shares at all: equal split by number of targets (4 = 25%, 5 = 20%), single target 100%,
  labelled assumed. Only when none are stated. SUPERSEDED 2026-12-22 (eight decisions): the equal split is a separate labelled
  scenario outside the official result and denominator; official shares stay unknown (null) and official money is blocked.
- D02 (59212842) Shares that are stated but do not sum to 100 (e.g. 33% x3) stay unconfirmed; never forced.
- D03 (earlier + 59212842) A price written next to CMP ("Entry CMP 1842") is a pending order at that number, touch only.
- D04 (59463850) CMP / "current price" / at-market with NO number is an immediate entry: the entry price is the price of the
  candle at the post time (not read from an image), recorded and simulated at that price; the card labels the source of the
  entry price. Supersedes the earlier "no number = no simulation" proposal. STATUS TODO: not implemented yet.
- D05 (59212842) No "had it entered at market" comparison line on cards.
- D06 Never `HISTORICAL_AI_ROUTING_MODE=SINGLE_TRUTH`.
- D07 Immediate execution switch stays off (entry rule: strict touch).
- D08 The local rules parser decides nothing; the AI reading is the single record. 2026-12-05: the frozen reader, the local-first path and the local-authority switch are deleted (owner: one reading path, delete legacy); the guard pins their absence.
- D09 (59067864) AI reading failure never silent: retry sweeper cycles (120s .. 4h) then one explicit final notice.
- D10 (59067864) No single model dependency: multi-model router tries every configured model in a cycle with retries.
- D11 Closing shares that do not sum to 100 never produce a blended PnL (refused and flagged). SUPERSEDED in part
  2026-12-22 (stages 1-10): stated shares under 100% are a declared remainder and the path runs with the remainder
  named; over-100/conflicting shares still block official money.
- D12 Golden external cases (MITO, 2Z, LSK, BTC shorts) match through the one measure() engine.
- D13 (59409985 live) Printed shares travel with the reading into the replay; a quote on the title line is not an unread number.
  SUPERSEDED in part 2026-12-22 19:52: shares the AI reading did not carry are never filled locally; they stay null and flagged.
- D14 A plan with more than one entry leg is never simulated on its first leg alone; the card names the reason.
  SUPERSEDED in part 2026-12-22 (stages 1-10): an unweighted second leg runs the price path with the return
  unresolved and official money blocked, never simulated on the first leg alone as a complete result.
- D15 A close-conditioned stop ("daily close below", "H4 close above") exits at the actual candle close, never on a touch.
- D16 (answer to the owner's "already decided" 59468579) A stop stated "on a frame" (e.g. "stop on daily timeframe") means a
  candle close beyond the stop on that frame. Labelled on the card. STATUS TODO.
- D17 (59105691) Real Arabic analyst-upgrade flow, no payments, no cost.
- D18 MFE/MAE come from the replay candles; never "unavailable" with FULL coverage.
- D19 Source-declared result and simulated result are shown as two separate numbers, never merged.
- D20 (59036989) The repo stays PUBLIC; treat it as exposed; no secrets in it.
- D21 (59067864) NO Railway upgrade: work inside the free/trial credit. No new costs, no real money.
- D22 (58630940) Never touch or re-read old stored receipts/data to fix them; the goal is the system working from now on.
- D23 Deploy only a SHA with green CI on that exact SHA; no force-push; no Railway rollback; no public TCP proxy; additive-only migrations.
- D24 Reports to the owner: Arabic, counts only, decisions first, each conclusion marked code/test/live-proven or unproven.

## Undecided (the only open items)

- Entry expiry for pending orders (owner: leave as is).
- D25 (60060219) "TRADE CLOSED" is not a status, tag or closed recommendation: it is an analyst update on a recommendation that
  already published its entry, stop and targets. A post with that data is an ordinary recommendation (simulated from the post
  time, strict entry); the closure is an event from the update text, shown as the source's claim.
- D26 (60063782) FUTURES stays the default market when none is stated; the card names the market used. SPOT is not the default.
- D27 (62228736, 2026-12-05; current, revisable) A stated entry zone is ONE order: it fills at the first edge the price
  touches and the financial result is computed from that edge price only. Multi-entry plans stay single-entry for now (G2
  deferred). Supersedes the independent-levels treatment (57319353) for ranged entries in the live overlay; entry_levels.py
  stays only to render OLD stored records. Implemented as entry_zones.zone_edge_order + compute_overlay(model="EDGE_ORDER").
- D28 (63130801, 2026-12-05) The model reasons; the system never guesses or injects. (a) The stop-timeframe regex injection
  is removed from both places (historical_ai_first_adapter._verified_stop_close, historical_signal_materialization_service
  image path): a stop the model did not read stays unread and is flagged (UNREAD stop_close_frame / provenance
  stop_close_frame_unread). (b) The ai-service consistency check never voids the model's reading: it stamps named
  review_flags and the reading travels on for the bot gate to name. (c) Unstated target percentages stay unstated (equal
  split by target count per D01/59212842, labelled); a single target is 100%; never a forced "last target 100%".

D29 (owner 63547638, 2026-12-05): "no pending order stays pending" = YES. A pending order not filled within 7 days of the post time
expires: status "انتهت الصلاحية", no trade, no events, no P/L. The duration was not stated by the owner; 7 days was proposed by main and
not objected to. One constant: `entry_zones.ENTRY_EXPIRY` (shared by the replay engine, the daily/minute adaptive path and the zone model).
Guard tests: tests/test_entry_expiry_d29_20261205.py.

## CapitalGuard v5 decisions, approved 2026-12-13

Append-only addition. These entries do not replace the earlier decisions. Approval covers design and review preparation, not merge, live deployment, or activation.

| ID | Approved rule | Delivery status |
|---|---|---|
| V5-01 | Store the explicitly accepted native recommendation type, written-price policy, acceptance revision, and original eligibility in added fields for new recommendations. Creation events are audit records, not a second source of truth. No legacy backfill or reinterpretation; never infer BREAKOUT from STOP_MARKET or a missing type. | Storage migration in review; no writer or activation. |
| V5-02 | Aggregate evidence may establish ordering only when its own facts suffice. Require ordered individual executions when their order changes an effect. Without proof, hold without moving the checkpoint or writing an effect. | Approved design; per-market provenance, coverage and native caller remain open. |
| V5-03 | Q-9: pending-only scans require measured capacity. Initial limits: at most one worker, every 60 minutes, up to 25 items and 60 seconds per round, no more than one attempt per item per round and three in 24 hours; no overlap or immediate retry on provider throttling. Without evidence for these bounds, retry on new evidence or authorized request only. | No scheduler or scan activation. |
| V5-04 | When ordered reconstruction proves a target then an ordinary stop, retain the target effect on its original share and apply the written stop to the remaining share exactly once. If order is unproved, hold without a new effect; no silent rewrite of historical results. | No live writer or reprice. |
| V5-05 | Q-10/Q-11: collect only minimal descriptive mismatch metadata and measure differences before relaxing descriptive-only blocking. Identity, market, instrument, and insufficient-evidence blockers remain. | No block relaxation or new live logging. |
