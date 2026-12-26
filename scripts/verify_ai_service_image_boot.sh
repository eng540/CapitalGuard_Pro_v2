#!/usr/bin/env bash
set -euo pipefail

# Run the deployment Dockerfile with its actual command, as its bundled unprivileged user.
# Startup must not need any credentials or contact a real provider.
image="capitalguard-ai-service-smoke:${GITHUB_RUN_ID:-local}"
container="capitalguard-ai-service-smoke-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}"
trap 'docker rm -f "$container"' EXIT
# The ai-service Dockerfile bases on mirror.gcr.io alone; pre-pull the
# same base through the retrying multi-mirror helper and tag it under
# the Dockerfile's own name so the build itself pulls nothing and a
# single mirror's rate-limit cannot fail the gate unnamed.
bash scripts/ci_pull_image.sh python:3.11.9-slim-bookworm \
  mirror.gcr.io/library/python:3.11.9-slim-bookworm
docker build -f ai_service/Dockerfile -t "$image" ai_service
docker run -d --name "$container" --network none -e AI_ROUTER_ENABLED=0 "$image"
for _ in {1..35}; do
    if docker exec "$container" curl -fsS http://127.0.0.1:8001/health; then
        break
    fi
    sleep 1
done
docker exec "$container" curl -fsS http://127.0.0.1:8001/health | grep -F '"status":"ok"'
docker exec "$container" curl -fsS http://127.0.0.1:8001/live | grep -F '"service":"ai-parsing"'
docker exec "$container" curl -fsS http://127.0.0.1:8001/ready | grep -F '"router_enabled":false'
