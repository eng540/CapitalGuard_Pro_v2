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
