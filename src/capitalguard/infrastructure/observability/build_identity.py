"""Declared build fingerprint for every verification surface (stage 4.4).

One contract: a validated 40-hex commit, or build_commit=None with a named
state (missing/invalid). The raw environment value is never echoed when
invalid, so a garbled/injected value cannot masquerade as a fingerprint in
a public payload, and "status ok" alone is never release evidence.
"""
from __future__ import annotations

import os
import re

_BUILD_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def declared_build_identity() -> dict[str, str | None]:
    raw = os.environ.get("RAILWAY_GIT_COMMIT_SHA")
    if raw is None or raw == "":
        return {"build_commit": None, "build_commit_state": "missing"}
    value = raw.strip().lower()
    if not _BUILD_COMMIT_RE.fullmatch(value):
        return {"build_commit": None, "build_commit_state": "invalid"}
    return {"build_commit": value, "build_commit_state": "declared"}
