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
import re

from .metrics import SWALLOWED_EXCEPTIONS_TOTAL

_SQLSTATE_RE = re.compile(r"^[0-9A-Z]{5}$")


def sqlstate_of(exc: BaseException) -> str | None:
    """The PostgreSQL SQLSTATE of a database failure, or None.

    Incident 2027-01-01: boot resume failed with a bare
    ``OperationalError`` type name and the schema gate wrapped every
    read failure as "unreadable", so the logs could not distinguish
    statement timeout (57014) from lock wait (55P03) from a pooler
    connection failure (08xxx) -- the layer stayed unprovable.  The
    five-character SQLSTATE names that layer without carrying any
    exception text, host, or credential, so it is safe under the
    type-only leak policy above.  Walks the SQLAlchemy ``orig``
    wrapper and the cause/context chain; anything that is not a
    well-formed SQLSTATE is reported as absent, never guessed.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attr in ("pgcode", "sqlstate"):
            code = getattr(current, attr, None)
            if isinstance(code, str) and _SQLSTATE_RE.match(code):
                return code
        orig = getattr(current, "orig", None)
        if isinstance(orig, BaseException) and id(orig) not in seen:
            current = orig
            continue
        current = current.__cause__ or current.__context__
    return None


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
