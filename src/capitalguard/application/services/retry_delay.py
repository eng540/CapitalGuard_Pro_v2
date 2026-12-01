"""Sanitize service Retry-After without retaining provider text."""
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


def retry_seconds(value):
    if value is None:
        return None
    try:
        number=float(value)
    except (TypeError,ValueError):
        try:
            number=(parsedate_to_datetime(str(value))-datetime.now(timezone.utc)).total_seconds()
        except (ValueError,TypeError,OverflowError):
            return None
    return max(0.0,number) if math.isfinite(number) else None
