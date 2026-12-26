"""Last unexpected handler failure, readable by the owner without log access.

Hosted free-tier logs may be paywalled, so a generic "unexpected error"
reply alone leaves the failure undiagnosable. This registry keeps only
type-only metadata — exception class, deepest frame (file basename, line,
function) and time. The exception message is never stored: it can carry a
bot token, a database URL or user content. In-memory only; a restart
clears it, which the owner line declares by absence.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_LAST: Optional[Dict[str, Any]] = None


def record_handler_failure(exc: BaseException) -> None:
    """Remember one failure's type and location. Never raises."""
    global _LAST
    try:
        frame = None
        tb = getattr(exc, "__traceback__", None)
        while tb is not None:
            frame = tb
            tb = tb.tb_next
        location = None
        if frame is not None:
            code = frame.tb_frame.f_code
            location = f"{os.path.basename(code.co_filename)}:{frame.tb_lineno} {code.co_name}"
        entry = {
            "error_type": type(exc).__name__,
            "location": location,
            "at": datetime.now(timezone.utc),
        }
        with _LOCK:
            _LAST = entry
    except Exception as record_exc:
        # Observability must never alter the caller's control flow, but the
        # failure to record is itself declared (type only, never message).
        log.warning("handler failure record failed: %s", type(record_exc).__name__)


def last_handler_failure() -> Optional[Dict[str, Any]]:
    with _LOCK:
        return dict(_LAST) if _LAST else None


def last_handler_failure_line() -> str:
    """One Arabic owner line for /ops_status; honest when nothing recorded."""
    last = last_handler_failure()
    if not last:
        return "آخر خطأ غير متوقع: لا شيء مسجل منذ إقلاع العملية."
    # Asia/Aden is UTC+3 year-round; a fixed offset avoids a tzdata dependency.
    stamp = last["at"].astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d %H:%M:%S")
    # Bounded: this line is appended to /ops_status, whose whole face
    # must stay under Telegram's 4096 limit.
    error_type = str(last["error_type"])[:60]
    raw_location = str(last.get("location") or "")[:120]
    location = f" عند {raw_location}" if raw_location else ""
    return f"آخر خطأ غير متوقع: {error_type}{location} — {stamp} بتوقيت عدن."
