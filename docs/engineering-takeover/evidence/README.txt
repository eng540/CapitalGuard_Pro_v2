Evidence bundle - CapitalGuard audit, main e4d89185. All run locally on synthetic data, no network.
xpath_live_vs_g6_test.py : place into tests/ of the repo at e4d89185 and run: pytest tests/_tmp_xpath_test.py -s (uses repo fixtures accepted_g5_draft/db_session). Live side = AlertService._evaluate_core_triggers with a fake lifecycle service (status transition emulated by the script); G6 side = HistoricalMarketReplayService.replay_g6 with a fake provider.
xpath_results.jsonl      : captured output of the 4 cases.
repro_auth_date.py       : run with PYTHONPATH=src, fake bot token; shows 3-year-old synthetic initData accepted.
module_census_ledger.csv : per-module LOC and importer counts (heuristic).
