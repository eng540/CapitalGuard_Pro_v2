#!/usr/bin/env python3
"""Run every runnable repro script and check its output against the claim in doc 13.

Added in the doc 19 review: the original scripts only print. This runner turns each printed result into a
pass/fail check (substring expectations copied from the outputs the review observed on 2026-11-29).
A FAIL means the code or the claim changed, not that the script is broken.

Usage, from the repo root, Python 3.11+ with requirements.txt installed (pytest only for the 2 pytest repros):
    python docs/engineering-takeover/repro/run_all.py
Counts (doc 19 section 11): 45 checks = 41 repro scripts + evidence/repro_auth_date.py + 3 pytest files (2 in repro/, 1 in evidence/). repro/ has 48 scripts plus this runner; the 5 in SKIPPED are not run here.
Synthetic data only. No network. No production. Scripts that need extra setup are listed in SKIPPED.
"""
import os, subprocess, sys, shutil, tempfile, pathlib

ROOT = pathlib.Path(__file__).resolve().parents[3]
REPRO = ROOT / "docs/engineering-takeover/repro"
EVID = ROOT / "docs/engineering-takeover/evidence"
ENV = dict(os.environ, PYTHONPATH="src:ai_service", TELEGRAM_BOT_TOKEN="123:fake", ENV="test")

# script -> (finding ids, substrings that must all appear in stdout+stderr)
EXPECT = {
    "repro_f19.py": ("F-19 F-22", ["stored pnl_percentage -5.0000 | size-weighted 2.5", "stored pnl_percentage 20.0000 | size-weighted 15.0", "hub reads total_pnl_pct -> 0%"]),
    "repro_f29_router.py": ("F-29", ["provider_unavailable"]),
    "repro_f31.py": ("F-31", ["price=0 -> open_size_after=50 event=50.0 observed_return_pct=-100.0"]),
    "repro_f31_handler.py": ("F-31", ["Decimal('0')"]),
    "repro_f32_authz.py": ("F-32", ["update_sl by non-owner -> ACCEPTED"]),
    "repro_f32_handler_payload.py": ("F-32", ["SL now 100.05", "Access Denied", "SL now 95.00"]),
    "repro_f33_index.py": ("F-33", ["index right after (no rebuild called by this path): [('user_trade', Decimal('90.00000000')"]),
    "repro_f36_follower.py": ("F-36", ["after status=CLOSED close_price=110.00000000 pnl=0.0000 activated_at=None"]),
    "repro_f42_authz.py": ("F-32 (service-level ownership checks; file name keeps the retired F-42 draft label)", ["update_sl_for_user_async    by non-owner       -> ALLOWED", "close_recommendation_async  by non-owner       -> REJECTED: Access Denied"]),
    "repro_f44_shadow.py": ("F-44", ["shadow rec monitored? False"]),
    "repro_f49_spot_feed.py": ("F-49", ["tick key        : BTCUSDT:Futures", "receives ticks: False"]),
    "repro_f50_trailing_units.py": ("F-50", ["trailing_value=8 -> 55200.00", "trailing_value=50 -> 59950"]),
    "repro_f51_time_based.py": ("F-51", ["actions after crash: []"]),
    "repro_f52_normalize.py": ("F-52", ["BTC -> BTC", "ETH -> ETH", "SOL -> SOLUSDT"]),
    "repro_f53b_alert_close.py": ("F-54", ["user_id used to close REC 5: TRADER-TG-111"]),
    "repro_f55_entry_order_type.py": ("F-05 F-55", ["LONG STOP_MARKET entry 105 (buy above market) activates now? True", "LONG LIMIT entry 95  (buy below market) activates now? False"]),
    "repro_f56_stale_trigger_ref.py": ("F-56", ["streamer ref is still the live dict? False", "ETHUSDT dropped although it has an active trigger: True"]),
    "repro_f58_zero_volume.py": ("F-58", ["RAISED: HistoricalMarketProviderError"]),
    "repro_f59_parsing.py": ("F-59", ["buy_first ('BUY', 'LONG')"]),
    "repro_f60_card_percent.py": ("F-60", ["TP1: 160\n"]),
    "repro_f63_nested_session_scope.py": ("F-63", ["inner is outer: True"]),
    "repro_f65_dedup_window.py": ("F-65", ["2 s apart, same bucket? False"]),
    "repro_f66_event_relation.py": ("F-66", ["word 'disclosed'                   -> CLOSE"]),
    "repro_f67_history_pagination.py": ("F-67", ["pages=2 records=200"]),
    "repro_f69_timeline_reconcile.py": ("F-69", ["timeline raised: TypeError"]),
    "repro_f70b_card_notes_unescaped.py": ("F-70", ["<b>this level & <i>that"]),
    "repro_f71_recover_targets.py": ("F-71", ["strings: ['105@None', '110@0', '120@50.0']"]),
    "repro_f72_callback_truncate.py": ("F-72", ["arabic: chars 64 bytes 118"]),
    "repro_f75_circuit_breaker.py": ("core_engine CircuitBreaker (no F number)", ["CircuitBreakerOpenError"]),
    "repro_f75_rebuild_vs_incremental.py": ("F-75", ["full rebuild (user_trade): {'profit_stop_mode': 'NONE'"]),
    "repro_f76_cancelled_normalize.py": ("F-76", ["entity.status: RecommendationStatus.PENDING"]),
    "repro_f76b_cancelled_keyboard.py": ("F-76 addendum (was repro_f81_cancelled_keyboard.py)", ["buttons for CANCELLED: [['🔄 Refresh Status']]"]),
    "repro_f77_hist_label_boundary.py": ("F-77", ["'close' as price label: status=PARSED entry=65000 stop=64000 exit_price=65500"]),
    "repro_f78_analytics_missing_repo_method.py": ("F-78", ["repo has list_all_for_user: False"]),
    "repro_f79_duplicate_models.py": ("F-79", ["is already defined for this MetaData instance"]),
    "repro_f80_replayed_flag.py": ("F-80", ["'replayed': False"]),
    "repro_f82_lifecycle_status_tp_then_sl.py": ("F-82", ["['ACTIVATED', 'TP1', 'TP2', 'SL'] -> CLOSED_STOP"]),
    "repro_f83_open_recs_card.py": ("F-83", ["PnL: +100.00%"]),
    "repro_f24_targets_sum.py": ("F-24", ["close_percent sum: 160.0"]),
    "repro_f13_circular_import.py": ("F-13", ["circular import"]),
    "repro_f15_real_app.py": ("F-15 (real app object, synthetic row)", ["RESULT: F-15 reproduced"]),
}
EVIDENCE = {"repro_auth_date.py": ("F-03", ["3-year-old synthetic initData -> {'id': 111", "initData with NO auth_date -> {'id': 222}"])}
PYTEST = {  # copied into tests/ temporarily because they use repo fixtures
    REPRO / "test_f02b_chain.py": ("F-02 F-02b", ["REPUTATION winning 1 losing 0", "ACTIVATED', 'VERIFIED'"]),
    REPRO / "test_gap_repro.py": ("F-02b F-26", ["COVERAGE: CoverageStatus.GAPPED ratio 1.0", "ELIGIBLE_FOR_RANKING: True"]),
    EVID / "xpath_live_vs_g6_test.py": ("F-01", ["C_LONG_never_pulls_back_to_entry"]),
}
SKIPPED = {
    "pg_disposable_migrate.py": "F-06: needs pgserver; expected to FAIL at alembic upgrade (no pg_trgm). Run by hand.",
    "run_f41_on_disposable_pg.py": "F-16 F-41: separate runner with its own assertions (needs pgserver).",
    "repro_f41_outbox_pg.py": "F-16 F-41: needs a PostgreSQL DATABASE_URL, use run_f41_on_disposable_pg.py.",
    "fixture_mock_spa.py": "F-21 F-40: starts a local HTTP server for screenshots.",
    "repro_signal.py": "F-15: superseded by repro_f15_real_app.py (kept: it mounts only the router).",
}


def run(cmd):
    p = subprocess.run(cmd, cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


def check(name, ids, needles, rc, out, results):
    miss = [n for n in needles if n not in out]
    ok = rc == 0 and not miss
    results.append((name, ids, ok, miss, rc))
    print(("PASS " if ok else "FAIL ") + name + "  [" + ids + "]" + ("" if ok else f"  rc={rc} missing={miss}"))


def main():
    results = []
    for name, (ids, needles) in {**EXPECT}.items():
        rc, out = run([sys.executable, str(REPRO / name)])
        check(name, ids, needles, rc, out, results)
    for name, (ids, needles) in EVIDENCE.items():
        rc, out = run([sys.executable, str(EVID / name)])
        check(name, ids, needles, rc, out, results)
    if shutil.which("pytest") or subprocess.run([sys.executable, "-m", "pytest", "--version"], capture_output=True).returncode == 0:
        for src, (ids, needles) in PYTEST.items():
            dst = ROOT / "tests" / f"_tmp_{src.name}"
            shutil.copy(src, dst)
            try:
                rc, out = run([sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", str(dst)])
            finally:
                dst.unlink(missing_ok=True)
            check(src.name, ids, needles, rc, out, results)
    else:
        print("pytest not installed: skipped", [p.name for p in PYTEST])
    for k, v in SKIPPED.items():
        print("SKIP " + k + "  " + v)
    bad = [r for r in results if not r[2]]
    print(f"\n{len(results) - len(bad)}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
