"""The posting time a message states about itself ("Posted 2026-10-20 13:00 UTC").

Owner rule: Telegram's original message time (forward metadata) is ALWAYS the simulation start. This stated time is used
only when no Telegram original time exists (manual / plain-text entry), and the card labels it.

It is a claim by the text, so it is trusted only when it is explicit
(label + full date + time + UTC/GMT/Z), not in the future, not later than the forward timestamp and at most 90 days before it. Two different claims in one text are ignored. Anything else
returns None and the forward timestamp stays the start. Never rejects, never raises.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

_CLAIM = re.compile(
    r"(?:posted(?:\s+at|\s+on)?|post\s*time|signal\s*time|published|نُشر|نشر)\s*[:\-]?\s*"
    r"(\d{4})-(\d{2})-(\d{2})[ T]+(\d{2}):(\d{2})(?::\d{2})?\s*(?:UTC|GMT|Z)\b",
    re.IGNORECASE,
)

MAX_LOOKBACK = timedelta(days=90)  # bounds the candle history a stated time can ask for
SOURCE_TEXT = "TEXT_POSTED"
SOURCE_FORWARD = "FORWARD"


def claimed_post_time(raw_text: Optional[str], forward_time: Optional[datetime], now: Optional[datetime] = None) -> Optional[datetime]:
    if not raw_text:
        return None
    found = list(_CLAIM.finditer(raw_text))
    if not found:
        return None
    try:
        claims = {datetime(*(int(g) for g in m.groups()), tzinfo=timezone.utc) for m in found}
    except ValueError:
        return None
    if len(claims) != 1:
        return None  # more than one distinct claim: the text is ambiguous, the forward time stays
    claimed = next(iter(claims))
    year = claimed.year
    current = now or datetime.now(timezone.utc)
    forward = current if forward_time is None else (forward_time if forward_time.tzinfo else forward_time.replace(tzinfo=timezone.utc))
    if year < 2017 or claimed > current or claimed > forward or forward - claimed > MAX_LOOKBACK:
        return None
    return claimed
