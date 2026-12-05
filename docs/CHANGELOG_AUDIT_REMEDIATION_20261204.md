# Audit remediation change log (2026-12-04)

Branch fix/audit-remediation-20261204, deployed to production via develop. Owner approvals: Telegram 57446793, 57448293, 57451320, 57510034, 58186369 (deploy without backup: Railway free plan cannot create backups; migration is additive).

| Item | Change | Evidence |
|---|---|---|
| P0-1 | Replay interval always 1m (daily finds days, 1m resolves the event) | tests/test_interval_by_resolution_20261204.py, tests/test_event_timing_frozen_market_20261204.py |
| P0-2 | No events after a terminal event; closed day is not replayed again | tests/test_after_close_cut_20261204.py |
| P0-3 | stop_close carried end to end in AI_FIRST, verified against the post | tests/test_stop_close_ai_first_20261204.py |
| P1-1 | Independent entry levels, weights UNSPECIFIED unless stated, no blended result | tests/test_entry_levels_independent_20261204.py |
| P0-4 | UserTrade weighted price return from recorded exits, separate last-exit column, pnl_basis (NULL = legacy) | tests/test_position_returns_20261204.py, tests/test_pg_trade_scenarios.py |

Migration 20261204_add_user_trade_weighted_pnl: two nullable columns on user_trades. Downgrade drops them.

## Addendum 2026-12-04 (later)
- Migration 20261205 `source_declared_results`: additive, with downgrade, applied in production without a backup (owner statement 58186369 that all data are tests, plus production authorization 57451320). **UNUSED**: the source-vs-simulation comparison already exists in the measurement card (claim vs measurement, stated result in `closed_result`), so nothing writes to this table. Kept empty, not dropped.
- `result_views.py`, `trade_indicators.py`: pure helpers, currently not wired (MFE/MAE and coverage already exist in the measurement card).
- Measurement card: labelled margin return line (stated leverage x price return, before fees and funding) when the post stated a valid leverage. No new column; leverage is read from the parsed candidate.
- `/ready`: `duplicate_trade_events_7d` (informational). History card: PnL label for legacy / partial-data trades. Notifications: simulated / source-reported wording.
- Not done: PG-only tests in CI (patch prepared; token lacks `workflow` scope), P1-2 identity (needs production rows), per-trader coverage and MFE/MAE in the aggregate report.
