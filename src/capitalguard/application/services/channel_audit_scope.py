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
# Single declared sample window for every consumer: the public reader, the
# receipt record and (through the generated Web mirror) the pre-audit UI
# promise. Receipt 823 proved the former latest-60/3-page window can hold
# zero standalone trade plans on a commentary-heavy channel (60 observed,
# denominator 49, coverage 0/49) while structured plans exist deeper in the
# same public history. Widening the window does not change the denominator:
# every observed post still enters it unless excluded with a named reason,
# and limit_reached/scope_complete keep reporting truncation. The read
# budget must be able to reach ten pages at the per-page timeout; a timeout
# still settles as SOURCE_TIMEOUT with scope_complete false, never as a
# complete sample.
MAX_PUBLIC_POSTS = 200
MAX_PUBLIC_PAGES = 10
PUBLIC_READ_BUDGET_SECONDS = 45
MIN_FULL_REPLAYS = 30
MIN_REPLAY_COVERAGE_PERCENT = 80
# Two simulation windows, both declared wherever either is announced. A
# written-level plan replays 24 hours from its visible publish time. A
# percent target proven from the actual fill is a G6 relative study bounded
# to 1000 one-minute candles (16h40m) by contract -- never 1440 -- so no
# surface may announce that row as a 24-hour replay.
SIMULATION_WINDOW_HOURS = 24
RELATIVE_SIMULATION_WINDOW_MINUTES = 1000
# Declared cost/abuse/rate limits for the open audit (plan 3.3), single
# reference for Core enforcement and the generated Web mirror that announces
# them before a run starts. Refusal names the limit hit; nothing is blocked
# silently and the owner-panel restriction stays a separate declared reason.
AUDIT_COOLDOWN_MINUTES = 10
MAX_ACTIVE_AUDITS_PER_ACTOR = 1
MAX_ACTIVE_AUDITS_GLOBAL = 2
MAX_AUDITS_PER_ACTOR_PER_DAY = 6
AUDIT_DAY_WINDOW_HOURS = 24
# Upper bound of AI-reader sends for one post, retries included (enforced by
# the attempt guard in channel_audit_service); announced with the cost line.
MAX_READER_SENDS_PER_POST = 3


def current_rate_limits() -> dict:
    return {"cooldown_minutes": AUDIT_COOLDOWN_MINUTES,
            "max_active_per_actor": MAX_ACTIVE_AUDITS_PER_ACTOR,
            "max_active_global": MAX_ACTIVE_AUDITS_GLOBAL,
            "max_per_actor_per_day": MAX_AUDITS_PER_ACTOR_PER_DAY,
            "day_window_hours": AUDIT_DAY_WINDOW_HOURS,
            "max_reader_sends_per_post": MAX_READER_SENDS_PER_POST}


def current_scope_limits() -> dict:
    """Limits a new audit run is created and read under, for its receipt."""
    return {"max_posts": MAX_PUBLIC_POSTS, "max_pages": MAX_PUBLIC_PAGES,
            "read_budget_seconds": PUBLIC_READ_BUDGET_SECONDS}


def recorded_scope_limits(meta: dict) -> dict:
    """Limits saved on one receipt at creation; unknown stays unknown.

    Receipts created before limits were recorded carry none of these keys.
    They must display as unknown, never as whatever the current constants
    happen to be when the old receipt is reopened.
    """
    def known(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
    return {"max_posts": known(meta.get("max_posts")), "max_pages": known(meta.get("max_pages")),
            "read_budget_seconds": known(meta.get("read_budget_seconds"))}


# The only window declared before limits were recorded on the receipt and
# confirmed in the start request. It is a closed historical fact, not a
# guess: every reservation or start request without recorded/confirmed
# limits was promised exactly this window, so transition work is capped at
# it and never widened to the current window nobody agreed to.
LEGACY_SCOPE_LIMITS = {"max_posts": 60, "max_pages": 3, "read_budget_seconds": 12}
SCOPE_LIMITS_CONFIRMED = "CONFIRMED"
SCOPE_LIMITS_LEGACY_LINK_ONLY = "LEGACY_LINK_ONLY"
SCOPE_LIMITS_LEGACY_UNRECORDED = "LEGACY_UNRECORDED_RESERVATION"
SCOPE_LIMITS_SOURCES = frozenset({
    SCOPE_LIMITS_CONFIRMED, SCOPE_LIMITS_LEGACY_LINK_ONLY, SCOPE_LIMITS_LEGACY_UNRECORDED,
})


def legacy_scope_limits() -> dict:
    """Declared pre-recording window; the ceiling for unconfirmed scope."""
    return dict(LEGACY_SCOPE_LIMITS)


def resolve_confirmed_scope_limits(value) -> dict:
    """Validate limits the user confirmed in the start request.

    Only a declared window (current or legacy) is a scope anyone was shown;
    anything else was never promised and is refused instead of executed.
    """
    if not isinstance(value, dict):
        raise ValueError("Confirmed channel audit scope limits are required")
    limits = recorded_scope_limits(value)
    if limits not in (current_scope_limits(), legacy_scope_limits()):
        raise ValueError("Confirmed channel audit scope is not a declared window")
    return limits


def execution_scope_limits(meta: dict) -> tuple[dict, str]:
    """Limits one queued reservation executes under, and their source.

    Recorded limits execute exactly as reserved. A reservation with no (or
    incomplete) recorded limits predates recording, when the only declared
    window was the legacy one, so it is capped there -- per missing field,
    never above a recorded value -- instead of widening to today's window.
    The caller stamps the executed limits and source on the receipt, so the
    denominator basis announces what actually ran.
    """
    recorded = recorded_scope_limits(meta)
    if all(value is not None for value in recorded.values()):
        source = meta.get("scope_limits_source")
        return recorded, source if source in SCOPE_LIMITS_SOURCES else SCOPE_LIMITS_CONFIRMED
    legacy = legacy_scope_limits()
    capped = {key: min(recorded[key], legacy[key]) if recorded[key] is not None else legacy[key]
              for key in legacy}
    return capped, SCOPE_LIMITS_LEGACY_UNRECORDED


def channel_audit_enabled(session) -> bool:
    """True unless the owner paused channel audit for everyone.

    Decided from the persisted owner control in ``session`` on every
    call; CHANNEL_AUDIT_ENABLED no longer blocks anyone silently, and a
    trader-only restriction (analyst/owner still able) is not a stop.
    """
    from capitalguard.application.services.owner_controls import globally_paused
    return not globally_paused("channel_audit", session)


def channel_audit_globally_paused(session) -> bool:
    """The only state that is a global stop, read from the database."""
    from capitalguard.application.services.owner_controls import globally_paused
    return globally_paused("channel_audit", session)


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
