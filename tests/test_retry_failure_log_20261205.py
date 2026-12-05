"""A failed AI retry attempt logs one counts-only line (job, attempt, status, class, no_signal_routes), never text."""
import inspect
from capitalguard.interfaces.telegram import historical_ai_retry as hr


def test_failed_attempt_log_line_has_counts_only():
    src = inspect.getsource(hr.retry_job_callback)
    line = src[src.index('log.warning("AI retry attempt failed'):]
    line = line[:line.index(")\n") + 1]
    for k in ("job=", "attempt=", "status=", "error_code=", "no_signal_routes=", "verdict_sent="):
        assert k in line
    assert "update" not in line.replace("update_", "") and "payload" not in line and "text" not in line
