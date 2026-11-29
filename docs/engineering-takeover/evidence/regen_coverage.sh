#!/usr/bin/env bash
# Regenerates evidence/module_coverage_levels.csv from a clean run. From the repo root, Python 3.11+, requirements.txt and `coverage` installed:
#   bash docs/engineering-takeover/evidence/regen_coverage.sh [PYTHON]   (default python3)
# Runs the 41 repro scripts, evidence/repro_auth_date.py and the 3 pytest files that run_all.py runs, under coverage (src only), then derives levels.
# It does NOT include run_f41_on_disposable_pg.py, pg_disposable_migrate.py, fixture_mock_spa.py or repro_signal.py.
set -u
PY=${1:-python3}
D=docs/engineering-takeover
export TELEGRAM_BOT_TOKEN=123:fake ENV=test PYTHONPATH=src:ai_service
TMP=$(mktemp -d); export COVERAGE_FILE=$TMP/.c
C="$PY -m coverage run -p --source=src"
for f in $($PY -c "
import importlib.util
s=importlib.util.spec_from_file_location('r','$D/repro/run_all.py');m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
print(' '.join(m.EXPECT))"); do $C $D/repro/$f >/dev/null 2>&1; done
$C $D/evidence/repro_auth_date.py >/dev/null 2>&1
for f in $D/repro/test_f02b_chain.py $D/repro/test_gap_repro.py $D/evidence/xpath_live_vs_g6_test.py; do
  cp $f tests/_tmp_$(basename $f); $C -m pytest -q -s -p no:cacheprovider tests/_tmp_$(basename $f) >/dev/null 2>&1; rm -f tests/_tmp_$(basename $f)
done
$PY -m coverage combine -q; $PY -m coverage json -q -o $TMP/all.json
$PY $D/evidence/coverage_ledger.py --cov $TMP/all.json
