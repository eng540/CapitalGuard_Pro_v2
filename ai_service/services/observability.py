"""Visibility for exception sites that used to swallow errors silently (F-10 / B2).

Same contract and leak policy as the core service helper: never raises,
never changes control flow, and NEVER logs the exception's string (type-only
metadata: site, logger name, level, exception class name; no traceback).
Kept separate because ai_service is its own deployable with its own
requirements.
"""
from __future__ import annotations

import logging

from prometheus_client import Counter

SWALLOWED_EXCEPTIONS_TOTAL = Counter(
    "ai_swallowed_exceptions_total",
    "Exceptions caught at sites that previously swallowed them silently (F-10)",
    ["module", "site"],
)


def log_swallowed(
    logger: logging.Logger,
    site: str,
    exc: BaseException,
    *,
    level: int = logging.WARNING,
    note: str = "",
) -> None:
    try:
        SWALLOWED_EXCEPTIONS_TOTAL.labels(module=logger.name, site=site).inc()
        suffix = f" ({note})" if note else ""
        logger.log(
            level,
            "swallowed exception at %s%s: %s",
            site,
            suffix,
            type(exc).__name__,
        )
    except Exception:
        pass
