#!/usr/bin/env python3
"""Fail-closed release-evidence check (stage 4.4).

Every verification surface (Core /ready, /health, /api/v1/status, Web /health,
ai-service /health|/live|/ready) must declare the same build fingerprint.
A payload that is missing the fingerprint, declares it missing/invalid, or
declares a different commit is NOT evidence for the expected release, however
green its status field looks. This checker never treats "ok" alone as proof.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

# One payload per verification surface is mandatory: evidence for Core alone
# proves nothing about the Web or ai-service release actually serving.
REQUIRED_SURFACES = frozenset(
    {"core-ready", "core-health", "core-status", "web-health", "ai-health"}
)


def declared_build_identity(raw: str | None) -> dict[str, str | None]:
    """Single contract shared by every service: validated commit or named state.

    The raw value is never echoed back when invalid, so an injected/garbled
    environment value cannot masquerade as a fingerprint in a public payload.
    """
    if raw is None or raw == "":
        return {"build_commit": None, "build_commit_state": "missing"}
    value = raw.strip().lower()
    if not _COMMIT_RE.fullmatch(value):
        return {"build_commit": None, "build_commit_state": "invalid"}
    return {"build_commit": value, "build_commit_state": "declared"}


def _unwrap(payload: object) -> dict:
    # FastAPI 503s wrap the body in {"detail": {...}}; evidence is inside.
    if isinstance(payload, dict) and isinstance(payload.get("detail"), dict):
        return payload["detail"]
    return payload if isinstance(payload, dict) else {}


def verify_payloads(payloads: dict[str, object], expected_commit: str) -> list[str]:
    """Return a list of failures; empty means every surface proves the release."""
    expected = (expected_commit or "").strip().lower()
    if not _COMMIT_RE.fullmatch(expected):
        return [f"expected commit is not a 40-hex fingerprint: {expected_commit!r}"]
    if not payloads:
        return ["no verification payloads supplied"]
    failures: list[str] = []
    for surface in sorted(REQUIRED_SURFACES - set(payloads)):
        failures.append(f"{surface}: required surface payload missing")
    for surface, payload in sorted(payloads.items()):
        body = _unwrap(payload)
        commit = body.get("build_commit")
        state = body.get("build_commit_state")
        if state != "declared" or not isinstance(commit, str):
            failures.append(
                f"{surface}: fingerprint not declared (state={state!r}, build_commit={commit!r})"
            )
        elif commit.lower() != expected:
            failures.append(f"{surface}: build_commit {commit} != expected {expected}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument(
        "payload",
        nargs="+",
        help="surface=path-to-json for every required surface: "
        "core-ready core-health core-status web-health ai-health",
    )
    args = parser.parse_args(argv)
    payloads: dict[str, object] = {}
    for item in args.payload:
        surface, sep, path = item.partition("=")
        if not sep:
            parser.error(f"payload must be surface=path, got {item!r}")
        payloads[surface] = json.loads(Path(path).read_text(encoding="utf-8"))
    failures = verify_payloads(payloads, args.expected_commit)
    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1
    print(
        f"PASS release evidence: {len(payloads)} surface(s) declare "
        f"build_commit={args.expected_commit.strip().lower()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
