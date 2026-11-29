"""Visibility for exception sites that used to swallow errors silently (F-10 / B2).

Contract: calling this helper must NEVER change the caller's control flow.
It wraps everything it does so it cannot raise, and it never re-raises the
exception it is told about. The caller still swallows the exception exactly
as before; the only change is that the event is now visible in logs and
metrics.

Leak policy (reviewer follow-up): the exception's string is NEVER logged,
at any level. Exception text from httpx/redis/requests/telegram can embed
URLs, tokens, keys or user data, and regex sanitization cannot be proven
complete. Only type-only metadata is emitted: the site label, the logger
name, the level, and the exception's class name. The counter tracks volume
per site. No traceback is attached (it would re-render the raw string).
"""
from __future__ import annotations

import logging

from .metrics import SWALLOWED_EXCEPTIONS_TOTAL


def log_swallowed(
    logger: logging.Logger,
    site: str,
    exc: BaseException,
    *,
    level: int = logging.WARNING,
    note: str = "",
) -> None:
    """Record an exception that a caller intentionally does not propagate.

    level=WARNING for genuine error swallows; level=DEBUG for expected
    control-flow handlers (shutdown cancellation, per-item parse skips) so
    routine operation stays quiet while the counter still tracks volume.
    """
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
        # Observability must never alter the caller's control flow.
        pass
