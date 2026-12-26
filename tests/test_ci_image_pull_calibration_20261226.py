"""CI image-pull calibration (2026-12-26): pulls retry across mirrors.

Six CI jobs fell at image pull alone in one day (PostgreSQL service
"Initialize containers", Fresh PostgreSQL migration, Core image boot
exit 125) with every test green, because each pull had one source and
one attempt and GitHub service containers cannot retry at all. These
tests pin the replacement contract with a stub `docker`: the shared
helper tries mirrors in order, retries rounds, tags the canonical
name, and fails named when every mirror fails; ci.yml carries no
unretryable `services:` image pull; both image-boot scripts pull
through the helper. No test or assertion is weakened anywhere.
"""

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "ci_pull_image.sh"

STUB = """#!/usr/bin/env bash
echo "$@" >> "$STUB_LOG"
case "$1" in
  image) exit "${STUB_INSPECT_EXIT:-1}" ;;
  pull)
    case " ${STUB_FAIL_SOURCES:-} " in
      *" $2 "*) exit 1 ;;
    esac
    if [[ -n ${STUB_FAIL_FIRST_PULL:-} && ! -e "$STUB_LOG.once" ]]; then
      touch "$STUB_LOG.once"
      exit 1
    fi
    exit 0 ;;
  tag) exit 0 ;;
esac
exit 0
"""


def run_helper(tmp_path, args, env_extra=None):
    stub = tmp_path / "docker"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "docker.log"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "STUB_LOG": str(log),
        "CG_CI_PULL_SLEEP": "0",
    }
    env.update(env_extra or {})
    proc = subprocess.run(
        ["bash", str(HELPER), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return proc, calls


def test_first_mirror_success_tags_canonical(tmp_path):
    proc, calls = run_helper(tmp_path, ["postgres:16"])
    assert proc.returncode == 0, proc.stderr
    assert "pull mirror.gcr.io/library/postgres:16" in calls
    assert "tag mirror.gcr.io/library/postgres:16 postgres:16" in calls
    assert "condition=ci-pull-image" in proc.stdout


def test_falls_through_to_next_mirror(tmp_path):
    proc, calls = run_helper(
        tmp_path, ["postgres:16"],
        {"STUB_FAIL_SOURCES": "mirror.gcr.io/library/postgres:16"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "pull public.ecr.aws/docker/library/postgres:16" in calls
    assert "tag public.ecr.aws/docker/library/postgres:16 postgres:16" in calls


def test_retries_a_round_before_giving_up(tmp_path):
    proc, calls = run_helper(
        tmp_path, ["redis:7-alpine"], {"STUB_FAIL_FIRST_PULL": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    pulls = [c for c in calls if c.startswith("pull ")]
    assert len(pulls) >= 2


def test_extra_tag_name_for_dockerfile_base(tmp_path):
    proc, calls = run_helper(
        tmp_path,
        ["python:3.11.9-slim-bookworm",
         "mirror.gcr.io/library/python:3.11.9-slim-bookworm"],
    )
    assert proc.returncode == 0, proc.stderr
    assert ("tag mirror.gcr.io/library/python:3.11.9-slim-bookworm "
            "mirror.gcr.io/library/python:3.11.9-slim-bookworm") in calls


def test_all_mirrors_failing_is_a_named_failure(tmp_path):
    proc, calls = run_helper(
        tmp_path, ["postgres:16"],
        {"STUB_FAIL_SOURCES": (
            "mirror.gcr.io/library/postgres:16 "
            "public.ecr.aws/docker/library/postgres:16 "
            "docker.io/library/postgres:16"),
         "CG_CI_PULL_ROUNDS": "2"},
    )
    assert proc.returncode == 1
    assert "FAIL condition=ci-pull-image" in proc.stderr
    pulls = [c for c in calls if c.startswith("pull ")]
    assert len(pulls) == 6  # three mirrors, two rounds, no silent give-up


def test_local_image_skips_pull(tmp_path):
    proc, calls = run_helper(
        tmp_path, ["postgres:16"], {"STUB_INSPECT_EXIT": "0"},
    )
    assert proc.returncode == 0, proc.stderr
    assert not [c for c in calls if c.startswith("pull ")]


def test_bad_image_name_rejected(tmp_path):
    proc, _ = run_helper(tmp_path, ["--privileged"])
    assert proc.returncode == 2
    assert "condition=ci-pull-image-name" in proc.stderr


def test_ci_yml_has_no_unretryable_service_pull():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "\n    services:" not in ci
    # Both PostgreSQL jobs start the same pinned image explicitly.
    assert ci.count("bash scripts/ci_pull_image.sh postgres:16") == 2
    assert ci.count("postgres:16") >= 4


def test_image_boot_scripts_pull_through_helper():
    core = (ROOT / "scripts" / "verify_core_release_image_boot.sh").read_text()
    ai = (ROOT / "scripts" / "verify_ai_service_image_boot.sh").read_text()
    assert "ci_pull_image.sh python:3.11.9-slim-bookworm" in core
    assert 'ci_pull_image.sh "postgres:$pg_major"' in core
    assert "ci_pull_image.sh redis:7-alpine" in core
    assert "ci_pull_image.sh python:3.11.9-slim-bookworm" in ai
    # No bare single-mirror pull remains in either gate.
    assert "docker pull mirror.gcr.io" not in core
    assert "public.ecr.aws/docker/library/postgres" not in core
    assert "public.ecr.aws/docker/library/redis" not in core
