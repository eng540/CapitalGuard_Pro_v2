#!/usr/bin/env bash
# Only ephemeral CI containers, no published ports or real credentials.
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
expected_revision=${CG_BOOT_EXPECTED_ALEMBIC_HEAD:-20261214d_spot_claim_expiry}
case "$pg_major" in 15|16|18) ;; *) exit 2 ;; esac
image_log() { docker logs "$app" --tail 80 || true; }
cleanup() { docker rm -f "$app" "$pg" "$redis"; docker network rm "$net"; }
trap cleanup EXIT
test -z "$(git status --porcelain)"
docker build --label "org.opencontainers.image.revision=$head" -t "$tag" -f Dockerfile .
test "$(docker image inspect "$tag" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')" = "$head"
if [[ ${CG_BOOT_VERIFY_BACKUP_CLIENTS:-0} == 1 ]]; then
  docker run --rm --network none --entrypoint sh "$tag" -ec '
    for major in 15 18; do
      for tool in pg_dump psql; do
        "/usr/lib/postgresql/$major/bin/$tool" --version | grep -E "^$tool \(PostgreSQL\) ${major}\."
      done
    done'
fi
docker network create --internal "$net"
test "$(docker network inspect "$net" --format '{{.Internal}}')" = true
# No alternate/default external network is attached and no port is published.
docker run -d --name "$pg" --network "$net" --network-alias db -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=cg_image_boot "postgres:$pg_major"
docker run -d --name "$redis" --network "$net" --network-alias redis redis:7-alpine
for _ in $(seq 1 30); do
  if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres -d cg_image_boot; then break; fi
  sleep 1
done
docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres -d cg_image_boot
psql() { docker exec -i "$pg" psql -h 127.0.0.1 -U postgres -d cg_image_boot -X -v ON_ERROR_STOP=1 "$@"; }
db=postgresql+psycopg://postgres@db/cg_image_boot
docker run --rm --network "$net" -e DATABASE_URL="$db" --entrypoint alembic "$tag" upgrade "$base"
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
  if [[ "$expected_revision" == '20261215d_rec_entry_plan' ]]; then
    psql -Atc "SELECT to_jsonb(r) - 'entry_plan_terms' FROM recommendations AS r ORDER BY id"
  elif [[ "$expected_revision" == '20261220_backup_schedule' ]]; then
    psql -Atc "SELECT to_jsonb(r) - 'entry_plan_terms' - 'trailing_restart_checkpoint' FROM recommendations AS r ORDER BY id"
  else
    psql -Atc 'SELECT to_jsonb(r) FROM recommendations AS r ORDER BY id'
  fi
}
before=$(snapshot)
# Mount the test adapter outside /app; it is not part of the tagged image.
docker run -d --name "$app" --network "$net" \
  --mount "type=bind,source=$PWD/scripts/core_image_boot_stub.py,target=/ci-stub/sitecustomize.py,readonly" \
  -e PYTHONPATH=/ci-stub:/app/src -e DATABASE_URL="$db" -e REDIS_URL=redis://redis:6379/0 \
  -e TELEGRAM_BOT_TOKEN=123456:ci_fixture_token -e TELEGRAM_WEBHOOK_URL= \
  -e JWT_SECRET=ci-only-no-credentials-synthetic-boot-proof \
  -e BILLING_ENABLED=false -e COPY_TRADING_ENABLED=false -e AUTO_TRADE_ENABLED=false -e TRADE_LIVE_ENABLED=false \
  -e NATIVE_SPOT_SOURCE_PROBE_ENABLED=false -e RAILWAY_GIT_COMMIT_SHA="$head" "$tag"
test "$(docker inspect "$app" --format '{{len .NetworkSettings.Networks}}')" = 1
probe() {
  docker exec "$app" python -c 'import sys,json,urllib.request
out=[json.load(urllib.request.urlopen(f"http://127.0.0.1:8000/{p}", timeout=2)) for p in ("health","ready")]
assert all(x["status"]=="ok" for x in out)
assert out[1]["build_commit"]==sys.argv[1] and out[1]["checks"]["alert_service_thread"]
assert not any(k.startswith("native_spot_") for k in out[1]["checks"])
' "$head"
}
for _ in $(seq 1 85); do if probe >"${RUNNER_TEMP:-/tmp}/cg-image-readiness-$$.log" 2>&1; then break; fi; sleep 2; done
probe || { image_log; exit 1; }
docker exec "$app" sh -c 'test -f /tmp/cg-telegram-stub-getMe && test -f /tmp/cg-telegram-stub-setMyCommands && test ! -e /tmp/cg-unexpected-telegram'
test "$before" = "$(snapshot)"
if [[ "$expected_revision" == '20261215d_rec_entry_plan' ]]; then
  test "$(psql -Atc "SELECT count(*) FROM recommendations AS r WHERE id IN (1,2) AND entry_plan_terms IS NULL AND (to_jsonb(r)->'entry_plan_terms') = 'null'::jsonb")" = 2
fi
test "$(psql -Atc 'SELECT version_num FROM alembic_version')" = "$expected_revision"
if [[ "$expected_revision" == '20261220_backup_schedule' ]]; then
  test "$(psql -Atc 'SELECT count(*) FROM backup_schedule WHERE id=1 AND due_epoch=0 AND last_notice_kind IS NULL AND lease_token IS NULL AND lease_until IS NULL AND delivered_epoch IS NULL')" = 1
  test "$(psql -Atc 'SELECT count(*) FROM recommendations WHERE entry_plan_terms IS NULL AND trailing_restart_checkpoint IS NULL')" = 2
fi
test "$(psql -Atc 'SELECT count(*) FROM native_spot_probe_gate WHERE id=1 AND claim IS NULL AND not_before IS NULL AND claim_expires_at IS NULL')" = 1
printf 'Exact Dockerfile image %s: entrypoint, migrated PG%s rows and %s, /health, /ready; internal Docker network; Telegram stub only.\n' "$head" "$pg_major" "$expected_revision"
