#!/usr/bin/env bash
# Pull one official docker/library image for CI with retries across
# mirrors, then tag it under the canonical name (and an optional extra
# name a Dockerfile expects).
#
# Why: on 2026-12-26 at least six CI jobs fell at image pull alone
# (PostgreSQL service "Initialize containers", Fresh PostgreSQL
# migration, Core image boot exit 125) with every test green. Each pull
# had exactly one source and one attempt: Docker Hub anonymous pulls
# are rate-limited on shared runners, and the ECR Public / Google
# mirrors that replaced it are unauthenticated too, so a single mirror
# is still a single point of failure. The same docker/library image is
# served by all three registries below; the tag is pinned by the
# caller, so trying the next mirror changes availability, never which
# image version the job proves itself against.
#
# Usage: ci_pull_image.sh <image:tag> [extra-tag-name]
#   ci_pull_image.sh postgres:16
#   ci_pull_image.sh python:3.11.9-slim-bookworm mirror.gcr.io/library/python:3.11.9-slim-bookworm
set -euo pipefail

image=${1:-}
extra_tag=${2:-}
if [[ ! $image =~ ^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "FAIL condition=ci-pull-image-name value=[$image]" >&2
  exit 2
fi

# Already present (runner cache or an earlier step): nothing to pull.
if docker image inspect "$image" >/dev/null 2>&1; then
  if [[ -n $extra_tag ]]; then docker tag "$image" "$extra_tag"; fi
  echo "ok condition=ci-pull-image image=$image source=local"
  exit 0
fi

sources=${CG_CI_PULL_SOURCES:-"mirror.gcr.io/library public.ecr.aws/docker/library docker.io/library"}
rounds=${CG_CI_PULL_ROUNDS:-3}
sleep_base=${CG_CI_PULL_SLEEP:-10}

round=1
while (( round <= rounds )); do
  for source in $sources; do
    candidate="$source/$image"
    if docker pull "$candidate" >/dev/null 2>&1; then
      docker tag "$candidate" "$image"
      if [[ -n $extra_tag ]]; then docker tag "$candidate" "$extra_tag"; fi
      echo "ok condition=ci-pull-image image=$image source=$source round=$round"
      exit 0
    fi
    echo "note condition=ci-pull-image-retry image=$image source=$source round=$round" >&2
  done
  if (( round < rounds )); then
    sleep $(( sleep_base * round ))
  fi
  round=$(( round + 1 ))
done

echo "FAIL condition=ci-pull-image image=$image sources=[$sources] rounds=$rounds" >&2
echo "::error::ci-pull-image image=$image every mirror failed after $rounds rounds"
exit 1
