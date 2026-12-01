#!/usr/bin/env bash
# Ordered pre-deploy gate for the forwarded-signal pipeline. Each layer's tests run in pipeline order and the script
# stops at the first failing layer (non-zero exit). Usage: bash scripts/predeploy_check.sh   (PYTHON=... to pick the interpreter)
set -euo pipefail
PY="${PYTHON:-.venv/bin/python}"
run() { local title="$1"; echo "== $title"; shift; local out rc=0; out=$(PYTHONPATH=src "$PY" -m pytest -q -p no:cacheprovider "$@" 2>&1) || rc=$?; echo "$out" | tail -2; if [ "$rc" -ne 0 ]; then echo "GATE FAILED at layer: $title (exit $rc)"; exit "$rc"; fi; }
run "1 staging / intake"            tests/test_historical_forwarding_handler.py tests/test_historical_forwarding_service.py tests/test_historical_evidence_ingestion_service.py
run "2 rules reading (parser)"      tests/test_historical_parser_service.py
run "3 AI routing and SHADOW record" tests/test_historical_ai_routing.py tests/test_historical_ai_routing_record.py tests/test_historical_ai_routing_ai_first.py tests/test_historical_ai_shadow.py
run "4 semantic gate / single truth" tests/test_historical_single_truth_20261130.py tests/test_historical_ai_first_adapter_20261201.py tests/test_historical_handler_single_truth_20261201.py tests/test_historical_semantic_materialization_service.py
run "5 auto-progress and replay"    tests/test_historical_forwarding_auto_progression.py tests/test_historical_replay_gate_service.py tests/test_historical_market_replay_service.py tests/test_historical_reconstruction_e2e.py
run "6 card and review wording"     tests/test_duplicate_card_keeps_stored_data_20261130.py tests/test_ai_unavailable_reason_20261201.py
run "7 finalize timeout and deferred AI re-read" tests/test_finalize_offloop_timeout_20261201.py tests/test_historical_receipt_retry_20261201.py
run "8 /ready contract"             tests/test_api.py tests/test_ready_stuck_receipts_20261201.py tests/test_alert_diagnostics.py
run "9 full suite" tests
cat <<'LIST'
Manual steps after the suite is green (in this order):
 a. executor agent idle (no in-memory /extracteval running)
 b. independent review of the diff accepted
 c. report the plan; no new cost, no flag changes
 d. enable auto-deploy temporarily, push the reviewed commit to develop, disable auto-deploy, confirm "disabled"
 e. /ready 200, alert tick age ~0, 0 degraded, stuck count as expected
 f. one forward in CG Test Lab only, with no trade buttons; check card and receipt (counts only)
 g. change-log entry; release browser leases
LIST
