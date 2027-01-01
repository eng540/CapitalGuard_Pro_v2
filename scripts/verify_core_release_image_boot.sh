#!/usr/bin/env bash
# Only ephemeral CI containers, no published ports or real credentials.
# Every condition names itself on failure: a silent exit 1 once hid which
# post-boot assertion failed (PG15 boot check, PR #1056), so no bare `test`
# may decide this script's result.
set -euo pipefail
head=$(git rev-parse HEAD)
tag=cg-core-release-proof:$head
name=cg-release-proof-$$
net=$name-net
pg=$name-pg
redis=$name-redis
app=$name-app
base=20261213b_add_stage_b_progress
pg_major=${CG_BOOT_POSTGRES_MAJOR:-16}
case "$pg_major" in 15|16|18) ;; *) echo "FAIL condition=postgres-major-supported value=$pg_major" >&2; exit 2 ;; esac
# The expected Alembic head is derived from the migration chain in this
# checkout, never pinned: a workflow pin went stale three migrations behind
# the real head and failed this check on a healthy boot. A stale
# CG_BOOT_EXPECTED_ALEMBIC_HEAD pin is reported and ignored, not obeyed.
pinned_revision=${CG_BOOT_EXPECTED_ALEMBIC_HEAD:-}
expected_revision=$(python3 - <<'PY'
import pathlib
import re
import sys

revisions = {}
downs = set()
for path in pathlib.Path("alembic/versions").glob("*.py"):
    text = path.read_text(encoding="utf-8")
    rev = re.search(r"^revision\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
    if not rev:
        continue
    revisions[rev.group(1)] = path.name
    for down in re.findall(r"^down_revision\s*=\s*(.+)$", text, re.M):
        downs.update(re.findall(r"['\"]([^'\"]+)['\"]", down))
heads = sorted(set(revisions) - downs)
if len(heads) != 1:
    sys.exit(f"FAIL condition=single-alembic-head heads={heads}")
print(heads[0])
PY
)
echo "expected alembic head: $expected_revision"
if [[ -n "$pinned_revision" && "$pinned_revision" != auto && "$pinned_revision" != "$expected_revision" ]]; then
  echo "note condition=stale-alembic-pin-ignored pinned=[$pinned_revision] derived=[$expected_revision]"
fi
fail() {
  echo "FAIL condition=$1 expected=[$2] actual=[$3]" >&2
  # Annotation survives even when the job log itself is not readable
  # (public logs answered 403 once and hid which condition failed).
  echo "::error::core-image-boot condition=$1 expected=[$2] actual=[$3]"
  exit 1
}
check_eq() { # name expected actual
  if [[ "$2" != "$3" ]]; then fail "$1" "$2" "$3"; fi
  echo "ok condition=$1"
}
image_log() { docker logs "$app" --tail 80 || true; }
cleanup() { docker rm -f "$app" "$pg" "$redis" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; }
trap cleanup EXIT
check_eq clean-worktree "" "$(git status --porcelain)"
# Docker Hub anonymous pulls are rate-limited (429/auth) on shared
# runners, and each unauthenticated mirror is too: a single-source
# pre-pull still fell repeatedly on 2026-12-26 (image boot exit 125,
# unnamed). Pre-pull the base image through the shared retrying
# multi-mirror helper and tag it under the Dockerfile's own name, so
# the production Dockerfile is unchanged and the build pulls nothing.
# The helper tries Docker Hub last with retries, which strictly
# covers the old fall-back-to-build-pull path; if every mirror fails
# the condition is named here instead of surfacing as a bare build
# or docker-run exit code.
bash scripts/ci_pull_image.sh python:3.11.9-slim-bookworm \
  || fail base-image-pull "python:3.11.9-slim-bookworm from any mirror" "all mirrors failed"
docker build --label "org.opencontainers.image.revision=$head" -t "$tag" -f Dockerfile .
check_eq image-revision-label "$head" \
  "$(docker image inspect "$tag" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')"
if [[ ${CG_BOOT_VERIFY_BACKUP_CLIENTS:-0} == 1 ]]; then
  docker run --rm --network none --entrypoint sh "$tag" -ec '
    for major in 15 16 17 18; do
      for tool in pg_dump psql; do
        "/usr/lib/postgresql/$major/bin/$tool" --version | grep -E "^$tool \(PostgreSQL\) ${major}\." \
          || { echo "FAIL condition=backup-client-$tool-$major" >&2; exit 1; }
        echo "ok condition=backup-client-$tool-$major"
      done
    done'
fi
docker network create --internal "$net" >/dev/null
check_eq internal-network true "$(docker network inspect "$net" --format '{{.Internal}}')"
# No alternate/default external network is attached and no port is published.
# Same retrying multi-mirror pull for the two fixture images: a bare
# `docker run` pull from one mirror is what produced the unnamed
# exit 125 falls.
bash scripts/ci_pull_image.sh "postgres:$pg_major" \
  || fail postgres-image-pull "postgres:$pg_major from any mirror" "all mirrors failed"
bash scripts/ci_pull_image.sh redis:7-alpine \
  || fail redis-image-pull "redis:7-alpine from any mirror" "all mirrors failed"
docker run -d --name "$pg" --network "$net" --network-alias db -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=cg_image_boot "postgres:$pg_major" >/dev/null
docker run -d --name "$redis" --network "$net" --network-alias redis redis:7-alpine >/dev/null
pg_ready=""
for _ in $(seq 1 30); do
  if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres -d cg_image_boot >/dev/null 2>&1; then pg_ready=1; break; fi
  sleep 1
done
check_eq postgres-ready 1 "$pg_ready"
psql() { docker exec -i "$pg" psql -h 127.0.0.1 -U postgres -d cg_image_boot -X -v ON_ERROR_STOP=1 "$@"; }
db=postgresql+psycopg://postgres@db/cg_image_boot
docker run --rm --network "$net" -e DATABASE_URL="$db" --entrypoint sh "$tag" -ec \
  "PYTHONPATH=/app/src alembic upgrade $base" \
  || fail base-migration "$base" "alembic upgrade failed"
echo "ok condition=base-migration"
psql <<'SQL'
INSERT INTO users (id, telegram_user_id, user_type, is_active) VALUES (1, 982301, 'ANALYST', true);
INSERT INTO recommendations (id,analyst_id,asset,side,entry,stop_loss,targets,status,order_type,exit_strategy)
VALUES (1,1,'BTCUSDT','LONG',100,95,'[]','PENDING','STOP_MARKET','CLOSE_AT_FINAL_TP'),
       (2,1,'ETHUSDT','SHORT',100,105,'[]','PENDING','LIMIT','CLOSE_AT_FINAL_TP');
UPDATE recommendations SET native_order_kind='BREAKOUT', native_price_policy='WRITTEN_FIXED',
 native_acceptance_revision='fixture', native_eligible_at='2026-12-13T10:00:00Z',
 native_entry_progress='{"fixture":"preserve me"}', is_shadow=true WHERE id=2;
SQL
snapshot() {
  # All three columns added to recommendations after the base revision
  # (entry_plan_terms, trailing_restart_checkpoint, valid_until) are
  # excluded on both sides, so the comparison covers every base column
  # and proves seeded rows survive the boot migration unchanged; the
  # post-base-columns-null check below proves the three added columns
  # themselves stay NULL on the seeded rows.
  psql -Atc "SELECT to_jsonb(r) - 'entry_plan_terms' - 'trailing_restart_checkpoint' - 'valid_until' FROM recommendations AS r ORDER BY id"
}
before=$(snapshot)
# Mount the test adapter outside /app; it is not part of the tagged image.
docker run -d --name "$app" --network "$net" \
  --mount "type=bind,source=$PWD/scripts/core_image_boot_stub.py,target=/ci-stub/sitecustomize.py,readonly" \
  -e PYTHONPATH=/ci-stub:/app/src -e DATABASE_URL="$db" -e REDIS_URL=redis://redis:6379/0 \
  -e TELEGRAM_BOT_TOKEN=123456:ci_fixture_token \
  -e JWT_SECRET=ci-fixture-jwt-secret-at-least-32-chars \
  -e API_KEY=ci-fixture-api-key \
  -e BILLING_ENABLED=false -e COPY_TRADING_ENABLED=false -e AUTO_TRADE_ENABLED=false -e TRADE_LIVE_ENABLED=false \
  -e NATIVE_SPOT_SOURCE_PROBE_ENABLED=false -e RAILWAY_GIT_COMMIT_SHA="$head" \
  -e ALERT_DIAG_KEY=ci-boot-diagnostics-key-0123456789abcdef "$tag" >/dev/null
check_eq single-network 1 "$(docker inspect "$app" --format '{{len .NetworkSettings.Networks}}')"
probe() {
  docker exec "$app" python -c 'import sys,json,urllib.request
out=[json.load(urllib.request.urlopen(f"http://127.0.0.1:8000/{p}", timeout=2)) for p in ("health","ready")]
assert all(x["status"]=="ok" for x in out), out
# Public /ready is a summary only (stage 4.3): build identity, no checks.
assert out[1]["build_commit"]==sys.argv[1] and "checks" not in out[1], out[1]
# Full detail via the guarded internal path, loopback inside the CI container.
req=urllib.request.Request("http://127.0.0.1:8000/internal/ready", headers={"Authorization":"Bearer ci-boot-diagnostics-key-0123456789abcdef"})
detail=json.load(urllib.request.urlopen(req, timeout=2))
assert detail["checks"]["alert_service_thread"], detail
assert not any(k.startswith("native_spot_") for k in detail["checks"]), detail["checks"]
' "$head"
}
ready=""
for _ in $(seq 1 85); do
  if probe >"${RUNNER_TEMP:-/tmp}/cg-image-readiness-$$.log" 2>&1; then ready=1; break; fi
  sleep 2
done
if [[ -z "$ready" ]]; then
  echo "FAIL condition=health-ready-probe expected=[health+ready ok, build $head] actual=[see probe log and image log]" >&2
  echo "::error::core-image-boot condition=health-ready-probe app_running=$(docker inspect "$app" --format '{{.State.Running}}' 2>/dev/null || echo unknown) app_exit=$(docker inspect "$app" --format '{{.State.ExitCode}}' 2>/dev/null || echo unknown)"
  docker logs "$app" --tail 15 2>/dev/null | sed 's/%/%25/g' | while IFS= read -r line; do echo "::error::core-image-boot-log $line"; done || true
  cat "${RUNNER_TEMP:-/tmp}/cg-image-readiness-$$.log" >&2 || true
  image_log >&2
  exit 1
fi
echo "ok condition=health-ready-probe"
docker exec "$app" sh -c 'test -f /tmp/cg-telegram-stub-getMe && test -f /tmp/cg-telegram-stub-setMyCommands && test ! -e /tmp/cg-unexpected-telegram' \
  || fail telegram-stub-calls "getMe+setMyCommands only" "stub markers missing or unexpected call"
echo "ok condition=telegram-stub-calls"
check_eq seeded-rows-preserved "$before" "$(snapshot)"
check_eq alembic-version "$expected_revision" "$(psql -Atc 'SELECT version_num FROM alembic_version')"
check_eq backup-schedule-row 1 \
  "$(psql -Atc 'SELECT count(*) FROM backup_schedule WHERE id=1 AND due_epoch=0 AND last_notice_kind IS NULL AND lease_token IS NULL AND lease_until IS NULL AND delivered_epoch IS NULL')"
check_eq post-base-columns-null 2 \
  "$(psql -Atc 'SELECT count(*) FROM recommendations WHERE entry_plan_terms IS NULL AND trailing_restart_checkpoint IS NULL AND valid_until IS NULL')"
check_eq native-spot-probe-gate-row 1 \
  "$(psql -Atc 'SELECT count(*) FROM native_spot_probe_gate WHERE id=1 AND claim IS NULL AND not_before IS NULL AND claim_expires_at IS NULL')"
printf 'Exact Dockerfile image %s: entrypoint, migrated PG%s rows and %s, /health, /ready; internal Docker network; Telegram stub only.\n' "$head" "$pg_major" "$expected_revision"
