"""The deferred AI reader for historical TEXT receipts.

The live intake reads once through the AI-first route. This module holds the single reader used when that read must be
repeated later (the retry sweeper), and stores its result as values under receipt.metadata_json["ai_routing"]. The
stored records keep the mode label "SHADOW" for compatibility with existing records; there is no background shadow
reading and no mode switch.

Safety contract:
- Failures are logged by exception class name only (no provider text, no message text) and never raise out of
  `run_shadow` / `store_record`.
- Free models only and no call cap by owner decision (2026-11-30 14:19). Provider limits are handled by bounded
  retry with backoff here plus the ai-service route fallback. This module never selects a model or a paid service.
"""
from __future__ import annotations

import asyncio
import contextvars
from contextlib import asynccontextmanager
import logging
import os
from typing import Any, Awaitable, Callable, Optional

from capitalguard.application.services.historical_ai_routing import (
    AI_FAILURE_ERROR_CODES,
    AiProviderError,
    route_text_ai_first,
    route_text_ai_first_verified,
)
from capitalguard.application.services.extraction_contract import METHOD_AI, METHOD_LOCAL, build_contract, unverified_price_fields
from capitalguard.application.services.historical_ai_routing_record import build_routing_record

log = logging.getLogger(__name__)
AUDIT_ATTEMPTS: contextvars.ContextVar = contextvars.ContextVar("audit_attempts", default=None)
AUDIT_DEADLINE: contextvars.ContextVar = contextvars.ContextVar("audit_deadline", default=None)

SHADOW = "SHADOW"  # record label written by the deferred re-read; stored records carry it, so it stays readable
RECORD_KEY = "ai_routing"
SHADOW_DEADLINE_SECONDS = 90.0  # background task: not on the trader's reply path
RETRY_DELAYS = (2.0, 5.0)  # up to 3 attempts
STORE_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0, 8.0, 11.0)  # ~30 s for the handler transaction to commit
WRITTEN, EXISTS, MISSING, ERROR = "WRITTEN", "EXISTS", "MISSING", "ERROR"
# Shadow calls share the ai-service (and its free-tier quota) with the live path. ai-service gives live calls no
# priority and no separate route, so shadow never competes in parallel: one shadow call at a time per event loop.
SHADOW_CONCURRENCY = 1
# Channel audit reads many independent posts against a declared job budget;
# serialising it behind the background re-read sweeper starved receipt 838
# (0/195). The audit lane is separate and bounded at 3: each Core request
# may fan out to several provider routes inside ai-service, so a higher
# bound needs measured provider quotas first. Live intake keeps priority
# by never waiting on either lane.
AUDIT_CONCURRENCY = 3
# The audit bound itself lives at the execute gate (shared across jobs,
# rechecked after waiting); this lane only separates audit from sweeper.
_LANE_CAPACITY = {"shadow": SHADOW_CONCURRENCY, "audit": 64}
_SEMAPHORES: dict = {}


def _semaphore(lane: str = "shadow") -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    key = (loop, lane)
    sem = _SEMAPHORES.get(key)
    if sem is None:
        for stale in [k for k in _SEMAPHORES if k[0] is not loop]:
            del _SEMAPHORES[stale]  # drop semaphores of finished loops
        sem = _SEMAPHORES[key] = asyncio.Semaphore(_LANE_CAPACITY[lane])
    return sem


# Failure classes of the LIVE call that mean the provider is limited or failing right now.
LIVE_PROVIDER_LIMIT_CLASSES = frozenset({
    "AiProviderError", "AI_DEADLINE", "BAD_REPLY", "AI_PROVIDER_RATE_LIMITED", "AI_PROVIDER_UNAVAILABLE",
    "AI_VALIDATION_ERROR", "AI_LLM_UNEXPECTED",
})


AI_FIRST = "AI_FIRST"


def make_ai_first_call(ai_call: Callable[[str], Awaitable[dict]], retry_delays: tuple[float, ...] = RETRY_DELAYS,
                       *, transient_only: bool = False):
    """Live AI-first call: free-model retry with backoff, and the answering model captured for the record.
    Returns (call, model_info) where model_info is filled when a reply names its route."""
    model_info: dict[str, str] = {}
    inner = with_retry(ai_call, retry_delays, transient_only=transient_only)

    async def call(text: str) -> dict:
        reply = await inner(text)
        info = reply.get("model_info") if isinstance(reply, dict) else None
        if isinstance(info, dict):
            model_info.clear()
            model_info.update({str(k): str(v) for k, v in info.items()})
        return reply

    return call, model_info


def gate_ai_decision(decision: Any, raw_text: str, local: Any):
    """Verify an AI_PARSED decision against the source BEFORE staging. The gate only FLAGS (owner 59996907: code
    never deletes the model's reading): a price field (entry, stop, a target price) that cannot be bound to its
    role in the source text is NAMED in conflicts and the result is staged as PARTIAL for review. The values stay
    in the record; a complete-but-unmatched reading is simulated provisionally and labelled (owner 50542858),
    an incomplete one stays blocked. Returns (decision, contract).
    Never raises: on any error the decision is downgraded to PARTIAL with nothing price-related kept."""
    try:
        contract = build_contract(
            raw_text, decision.data,
            method=METHOD_AI if decision.outcome == "AI_PARSED" else METHOD_LOCAL,
            conflicts=decision.conflicts,
            allocation_provenance=None,
            local_data={},
        )
        if decision.outcome != "AI_PARSED":
            return decision, contract
        bad = list(unverified_price_fields(contract))
        # owner 63130801 (c): a stop_close the model read is never flagged or removed by a text check
        if not bad:
            return decision, contract
        data = dict(decision.data or {})  # flag-only: the model's values stay; the conflicts name what is unverified
        gated = type(decision)("AI_UNVERIFIED", True, "PARTIAL", "ai_service", data, "AI_UNVERIFIED_FIELDS",
                               ai_candidate=decision.data, conflicts=tuple(bad))
        return gated, contract
    except Exception as exc:
        log.warning("AI-first gate error: error_type=%s", type(exc).__name__)
        data = {k: v for k, v in (getattr(decision, "data", None) or {}).items() if k in ("asset", "side")}
        gated = type(decision)("AI_UNVERIFIED", True, "PARTIAL", "ai_service", data, "AI_GATE_ERROR")
        return gated, None


def live_record(decision: Any, raw_text: str, local: Any, model_info: Optional[dict], contract: Optional[dict] = None) -> Optional[dict[str, Any]]:
    """Record (with extraction contract) of a LIVE AI-first decision (the decision after gating). Never raises."""
    try:
        record = build_routing_record(
            decision, raw_text=raw_text, local_data=getattr(local, "data", None) or {}, model_info=model_info or None
        )
        record["mode"] = AI_FIRST
        record["needs_review"] = record.get("resolution") != "RESOLVED"
        record["fallback_used"] = False  # single reading path: there is no local fallback
        record["gate"] = {"applied": decision.outcome == "AI_UNVERIFIED", "unverified": list(decision.conflicts) if decision.outcome == "AI_UNVERIFIED" else []}
        if contract is None:
            contract = build_contract(
                raw_text, decision.data,
                method=METHOD_AI if decision.outcome == "AI_PARSED" else METHOD_LOCAL,
                conflicts=decision.conflicts,
                allocation_provenance=record.get("allocation_provenance"),
                model_info=record.get("model_info"),
                sha256=record.get("raw_text_sha256"),
                local_data=getattr(local, "data", None) or {},
            )
        else:
            contract = dict(contract, model_info=record.get("model_info"), source_sha256=record.get("raw_text_sha256"))
        record["contract"] = contract
        return record
    except Exception as exc:
        log.warning("Live AI-first record skipped: error_type=%s", type(exc).__name__)
        return None


def _consume_audit_retry() -> bool:
    """One transport retry per audit row, preserved across quota resume."""
    budget = AUDIT_ATTEMPTS.get()
    if budget is None:
        return True
    if budget.get("retries", 0) >= 1:
        return False
    budget["retries"] = budget.get("retries", 0) + 1
    return True


def with_retry(
    ai_call: Callable[[str], Awaitable[dict]],
    delays: tuple[float, ...] = RETRY_DELAYS,
    *,
    transient_only: bool = False,
) -> Callable[[str], Awaitable[dict]]:
    """Retry transport/provider-limit failures with backoff. A usable reply (including no-signal) returns at once."""

    async def call(text: str) -> dict:
        attempt = 0
        while True:
            try:
                reply = await ai_call(text)
                # Audit lane (transient_only): semantic failures
                # (validation_error) and rate limits (the shared pause
                # owns those) never re-POST. Live lane keeps its contract.
                codes = ({"provider_unavailable", "ai_unreachable", "ai_http_error"}
                         if transient_only else AI_FAILURE_ERROR_CODES)
                retryable = isinstance(reply, dict) and reply.get("status") != "success" and reply.get("error_code") in codes
                if not retryable or attempt >= len(delays):
                    return reply
                if transient_only and not _consume_audit_retry():
                    return reply
            except AiProviderError as exc:
                # Permanent replies (422 and other 4xx, bad JSON) are not
                # retried: only transient transport/5xx failures are.
                if attempt >= len(delays) or (transient_only and not getattr(exc, "retryable", True)):
                    raise
                if transient_only and not _consume_audit_retry():
                    raise
            await asyncio.sleep(delays[attempt])
            attempt += 1

    return call


@asynccontextmanager
async def reader_lane(lane: str = "shadow"):
    """Bound one reader lane; every audit reader branch passes through it."""
    async with _semaphore(lane):
        yield


async def read_verified_historical_text(local, raw_text, ai_call, *, deadline_seconds, lane: str = "shadow"):
    """Share the verified reader across background historical reads.

    The sweeper lane stays serial; the channel-audit lane is bounded at
    AUDIT_CONCURRENCY so one audit cannot queue behind the sweeper.
    """
    async with _semaphore(lane):
        return await route_text_ai_first_verified(local, raw_text, ai_call, deadline_seconds=deadline_seconds)


async def run_shadow(
    local: Any,
    raw_text: str,
    ai_call: Optional[Callable[[str], Awaitable[dict]]],
    *,
    retry_delays: tuple[float, ...] = RETRY_DELAYS,
    deadline_seconds: float = SHADOW_DEADLINE_SECONDS,
) -> Optional[dict[str, Any]]:
    """Return the routing record, or None when the shadow reading could not be built. Never raises (except
    cancellation)."""
    if ai_call is None:
        return None
    model_info: dict[str, str] = {}

    async def capturing(text: str) -> dict:
        reply = await ai_call(text)
        info = reply.get("model_info") if isinstance(reply, dict) else None
        if isinstance(info, dict):
            model_info.clear()
            model_info.update({str(k): str(v) for k, v in info.items()})
        return reply

    try:
        decision, unread = await read_verified_historical_text(
            local, raw_text, with_retry(capturing, retry_delays), deadline_seconds=deadline_seconds
        )
        record = build_routing_record(
            decision, raw_text=raw_text, local_data=getattr(local, "data", None) or {}, model_info=model_info or None
        )
        record["mode"] = SHADOW
        if unread:
            record["unread_numbers"] = list(unread)[:8]
            from capitalguard.application.services.historical_ai_first_adapter import entry_leg_numbers
            record["entry_legs"] = sorted(entry_leg_numbers(record, raw_text))
        try:
            record["contract"] = build_contract(
                raw_text,
                decision.data,
                method=METHOD_AI if decision.outcome == "AI_PARSED" else METHOD_LOCAL,
                conflicts=decision.conflicts,
                allocation_provenance=record.get("allocation_provenance"),
                model_info=record.get("model_info"),
                sha256=record.get("raw_text_sha256"),
                local_data=getattr(local, "data", None) or {},
            )
        except Exception as exc:  # the contract is additive; never lose the base record
            log.warning("Extraction contract skipped: error_type=%s", type(exc).__name__)
        return record
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("Historical AI shadow failed: error_type=%s", type(exc).__name__)
        return None


def store_record(session: Any, receipt_id: Any, record: dict[str, Any], receipt_model: Any) -> str:
    """Write the record under metadata_json[RECORD_KEY] in the caller's session. Merge-only: other keys are kept and
    an existing record is never overwritten. Returns WRITTEN, EXISTS (a record is already there: stop),
    MISSING (receipt not visible yet: may retry) or ERROR (type-only log)."""
    try:
        receipt = session.query(receipt_model).filter(receipt_model.id == receipt_id).with_for_update().one_or_none()
        if receipt is None:
            return MISSING
        metadata = dict(receipt.metadata_json or {})
        if RECORD_KEY in metadata:
            return EXISTS
        metadata[RECORD_KEY] = record
        receipt.metadata_json = metadata
        session.flush()
        return WRITTEN
    except Exception as exc:
        log.warning("Historical AI shadow store failed: error_type=%s", type(exc).__name__)
        return ERROR
