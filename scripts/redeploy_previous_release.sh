#!/usr/bin/env bash
# Official rollback redeploy. The procedure itself owns the switch:
# the operator names only the target release SHA and the Railway
# destination identity (project/environment/service) -- there is no
# operator-supplied redeploy command, public URL, or database URL.
# The destination's database and readiness point are resolved from
# that service itself through the official Railway CLI and bound into
# one verified destination identity before the compatibility check,
# the readiness reads, or the deploy; any mismatch or unverifiable
# destination is a declared refusal with zero switching (exit 2).
# The target is pinned to its full immutable SHA, its alembic head is
# derived from that release's own tree, compatibility is checked
# against that head on the destination service's own database, the
# switch runs through the official Railway CLI mechanism from a
# verified checkout of the pinned commit exactly once, and the active
# build identity is verified before and after. If the target already
# serves, it reports «الهدف مفعّل بالفعل» and switches nothing;
# otherwise the switch call itself must return the deployment id it
# created -- only railway up --detach --json returns it (attached
# --json ends with a bare status object carrying no id) -- and success
# is bound to THAT id reaching SUCCESS inside the same destination
# together with /ready, never to a new deployment merely appearing in
# the list and never to a matching SHA alone. A switch call that
# succeeds but returns no id is submitted-but-unproven: the deployment
# may already have been submitted, it exits 3, and it is never
# automatically resubmitted. See
# rollback_redeploy.py for the full contract.
# Usage: bash scripts/redeploy_previous_release.sh <target-release-sha> \
#          --project-id <id> --environment <name> --service <name>
set -euo pipefail
PY="${PYTHON:-.venv/bin/python}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
cd "$REPO_ROOT"
PYTHONPATH="$REPO_ROOT/src" exec "$PY" \
  -m capitalguard.application.services.rollback_redeploy "$@"
