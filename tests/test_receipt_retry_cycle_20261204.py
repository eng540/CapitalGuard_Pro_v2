from datetime import datetime, timezone, timedelta
from capitalguard.interfaces.telegram import historical_receipt_retry as rr

def _meta(n, last_ago, now):
    return {"ai_read_failure": {"class": "provider_unavailable"},
            "ai_retry": {"n": n, "last_at": (now - timedelta(seconds=last_ago)).isoformat()}}

def test_retries_continue_past_three_and_stop_at_cap():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    created = now - timedelta(hours=3)
    assert len(rr.DELAYS_SECONDS) >= 6
    for n in range(len(rr.DELAYS_SECONDS)):
        assert rr.is_due(_meta(n, rr.DELAYS_SECONDS[n] + 1, now), created, now)
        assert not rr.is_due(_meta(n, rr.DELAYS_SECONDS[n] - 5, now), created, now)
    assert not rr.is_due(_meta(len(rr.DELAYS_SECONDS), 99999, now), created, now)

def test_final_notice_text_is_explicit():
    assert "غير متاحة" in rr.FOLLOWUP_FAIL_AR and "محفوظة" in rr.FOLLOWUP_FAIL_AR
