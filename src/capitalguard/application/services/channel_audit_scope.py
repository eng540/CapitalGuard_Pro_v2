"""Scope and sample gates for the historical Telegram channel audit.

Receipt extraction and market replay remain Core responsibilities. This module
only validates the public source and reports the size of the actual cohort.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterable


PUBLIC_PREVIEW_SOURCE = "PUBLIC_CHANNEL_PREVIEW"
PUBLIC_PREVIEW_MODE = "CHANNEL_AUDIT_PUBLIC_SNAPSHOT"
PUBLIC_PREVIEW_POLICY = "PUBLIC_PREVIEW_SIMULATION_V1"
PUBLIC_PREVIEW_BATCH_STATUS = "AUDIT_SCOPE"
MAX_PUBLIC_POSTS = 60
MAX_PUBLIC_PAGES = 3
MIN_FULL_REPLAYS = 30
MIN_REPLAY_COVERAGE_PERCENT = 80

def channel_audit_enabled() -> bool:
    return os.getenv("CHANNEL_AUDIT_ENABLED", "0") == "1"


_PUBLIC_CHANNEL = re.compile(r"(?:https://)?t\.me/(?:s/)?([a-z][a-z0-9_]{3,31})/?", re.ASCII | re.IGNORECASE)
_RESERVED = frozenset({
    "addemoji", "addlist", "addstickers", "addtheme", "auth", "boost", "c", "confirmphone",
    "giftcode", "invoice", "iv", "joinchat", "login", "m", "nft", "proxy", "s", "setlanguage",
    "share", "socks", "stars", "web",
})


@dataclass(frozen=True)
class PublicChannelSource:
    handle: str

    @classmethod
    def from_input(cls, value: str) -> PublicChannelSource:
        raw = value.strip()
        match = _PUBLIC_CHANNEL.fullmatch(raw) if len(raw) <= 250 else None
        if not match or match[1].lower() in _RESERVED:
            raise ValueError("A Telegram public channel profile URL is required")
        return cls(match[1].lower())

    @property
    def canonical_url(self) -> str:
        return f"https://t.me/{self.handle}"


class AuditItemState(str, Enum):
    PENDING = "PENDING"
    EXCLUDED = "EXCLUDED"
    NON_AUDITABLE = "NON_AUDITABLE"
    FULL_REPLAY = "FULL_REPLAY"


@dataclass(frozen=True)
class AuditSample:
    observed: int
    excluded: int
    non_auditable: int
    fully_replayed: int
    pending: int
    scope_complete: bool

    @property
    def denominator(self) -> int:
        return self.observed - self.excluded

    @property
    def sufficient_for_sample_result(self) -> bool:
        # Use the raw fraction rather than a rounded display percentage.
        return (
            self.scope_complete
            and self.pending == 0
            and self.fully_replayed >= MIN_FULL_REPLAYS
            and 100 * self.fully_replayed >= MIN_REPLAY_COVERAGE_PERCENT * self.denominator
        )


def summarize_audit_sample(states: Iterable[AuditItemState], *, scope_complete: bool) -> AuditSample:
    counts = dict.fromkeys(AuditItemState, 0)
    for state in states:
        if not isinstance(state, AuditItemState):
            raise ValueError("Every observed post needs one recognized audit state")
        counts[state] += 1
    return AuditSample(
        observed=sum(counts.values()),
        excluded=counts[AuditItemState.EXCLUDED],
        non_auditable=counts[AuditItemState.NON_AUDITABLE],
        fully_replayed=counts[AuditItemState.FULL_REPLAY],
        pending=counts[AuditItemState.PENDING],
        scope_complete=scope_complete,
    )
