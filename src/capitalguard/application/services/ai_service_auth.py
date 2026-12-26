"""Shared-secret header for Core -> ai-service calls.

Embedded mode (loopback inside the Core container) may run without the
secret. An independent ai worker is reachable over a network, so its
endpoints must not be open: when AI_SERVICE_SHARED_SECRET is set on both
sides, Core sends it and ai-service requires it. The value is read from
the environment at call time and is never logged.
"""
from __future__ import annotations

import os

AI_SERVICE_AUTH_HEADER = "X-AI-Service-Key"


def ai_service_headers() -> dict[str, str]:
    secret = (os.getenv("AI_SERVICE_SHARED_SECRET") or "").strip()
    if not secret:
        return {}
    return {AI_SERVICE_AUTH_HEADER: secret}
