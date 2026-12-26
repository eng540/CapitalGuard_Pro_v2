"""Shared-secret guard for the independent ai worker (stdlib only).

No secret configured -> embedded loopback mode, requests pass (the
process binds 127.0.0.1 inside the Core container, unreachable outside).
Secret configured -> /ai/* and /ready require the header, compared in
constant time. /health and /live stay open for host healthchecks and
carry no data. AI_SERVICE_REQUIRE_AUTH=1 (standalone adapter) refuses
to boot without a secret of at least 32 characters, so a public worker
can never come up unauthenticated by accident.
"""
from __future__ import annotations

import hmac
import os

AUTH_HEADER = "x-ai-service-key"
_PROTECTED_PREFIXES = ("/ai/",)
_PROTECTED_PATHS = frozenset({"/ready"})


def configured_secret() -> str:
    return (os.getenv("AI_SERVICE_SHARED_SECRET") or "").strip()


def assert_boot_auth_policy() -> None:
    if (os.getenv("AI_SERVICE_REQUIRE_AUTH") or "").strip() in ("1", "true", "yes"):
        if len(configured_secret()) < 32:
            raise RuntimeError(
                "AI_SERVICE_REQUIRE_AUTH is set but AI_SERVICE_SHARED_SECRET "
                "is missing or shorter than 32 characters; refusing to boot "
                "an unauthenticated public ai worker."
            )


def request_authorized(path: str, headers) -> bool:
    secret = configured_secret()
    if not secret:
        return True
    if path not in _PROTECTED_PATHS and not path.startswith(_PROTECTED_PREFIXES):
        return True
    presented = ""
    for key, value in dict(headers).items():
        if str(key).lower() == AUTH_HEADER:
            presented = str(value).strip()
            break
    return bool(presented) and hmac.compare_digest(presented, secret)
