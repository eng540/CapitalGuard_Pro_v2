"""SHADOW execution of AI-first routing for historical TEXT (observation only).

The live decision (route_text) is never touched. In SHADOW mode a second reading (route_text_ai_first) is computed
in the background and stored as values under receipt.metadata_json["ai_routing"] for review and measurement.

Safety contract:
- Mode comes from one env var, HISTORICAL_AI_ROUTING_MODE. Only the exact value SHADOW activates it. Anything else,
  including unset, is OFF.
- Nothing here can change staging, routing, the user's reply or any financial value. Failures are logged by exception
  class name only (no provider text, no message text) and never raise out of `run_shadow` / `store_record`.
- Free models only and no call cap by owner decision (2026-11-30 14:19). Provider limits are handled by bounded
  retry with backoff here plus the ai-service route fallback; failures are recorded, never disable the system.
  This module never selects a model or a paid service.
"""
from __future__ import annotations

import asyncio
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

MODE_ENV = "HISTORICAL_AI_ROUTING_MODE"
SHADOW = "SHADOW"
RECORD_KEY = "ai_routing"
SHADOW_DEADLINE_SECONDS = 90.0  # background task: not on the trader's reply path
RETRY_DELAYS = (2.0, 5.0)  # up to 3 attempts
STORE_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0, 8.0, 11.0)  # ~30 s for the handler transaction to commit
WRITTEN, EXISTS, MISSING, ERROR = "WRITTEN", "EXISTS", "MISSING", "ERROR"
# Shadow calls share the ai-service (and its free-tier quota) with the live path. ai-service gives live calls no
# priority and no separate route, so shadow never competes in parallel: one shadow call at a time per event loop.
SHADOW_CONCURRENCY = 1
_SEMAPHORES: dict = {}


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _SEMAPHORES.get(loop)
    if sem is None:
        _SEMAPHORES.clear()  # drop semaphores of finished loops
        sem = _SEMAPHORES[loop] = asyncio.Semaphore(SHADOW_CONCURRENCY)
    return sem


# Failure classes of the LIVE call that mean the provider is limited or failing right now.
LIVE_PROVIDER_LIMIT_CLASSES = frozenset({
    "AiProviderError", "AI_DEADLINE", "BAD_REPLY", "AI_PROVIDER_RATE_LIMITED", "AI_PROVIDER_UNAVAILABLE",
    "AI_VALIDATION_ERROR", "AI_LLM_UNEXPECTED",
})


def live_hit_provider_limit(decision: Any) -> bool:
    return getattr(decision, "failure_class", None) in LIVE_PROVIDER_LIMIT_CLASSES


AI_FIRST = "AI_FIRST"


def ai_first_live() -> bool:
    """Same single setting as SHADOW. Only the exact value AI_FIRST makes the AI-first reading the live decision.
    Anything else, including unset, is OFF. Default is the existing behavior."""
    return (os.getenv(MODE_ENV) or "").strip() == AI_FIRST


def make_ai_first_call(ai_call: Callable[[str], Awaitable[dict]], retry_delays: tuple[float, ...] = RETRY_DELAYS):
    """Live AI-first call: free-model retry with backoff, and the answering model captured for the record.
    Returns (call, model_info) where model_info is filled when a reply names its route."""
    model_info: dict[str, str] = {}
    inner = with_retry(ai_call, retry_delays)

    async def call(text: str) -> dict:
        reply = await inner(text)
        info = reply.get("model_info") if isinstance(reply, dict) else None
        if isinstance(info, dict):
            model_info.clear()
            model_info.update({str(k): str(v) for k, v in info.items()})
        return reply

    return call, model_info


def _local_authority() -> bool:
    from capitalguard.application.services.historical_ai_routing import local_authority_on
    return local_authority_on()


def gate_ai_decision(decision: Any, raw_text: str, local: Any):
    """Verify an AI_PARSED decision against the source BEFORE staging. Any price field (entry, stop, a target price)
    that cannot be bound to its role in the source text is removed and the result is staged as PARTIAL for review:
    it is never a complete signal, so it is not auto-replayed or presented as clean. Returns (decision, contract).
    Never raises: on any error the decision is downgraded to PARTIAL with nothing price-related kept."""
    try:
        contract = build_contract(
            raw_text, decision.data,
            method=METHOD_AI if decision.outcome == "AI_PARSED" else METHOD_LOCAL,
            conflicts=decision.conflicts,
            allocation_provenance=None,
            local_data=(getattr(local, "data", None) or {}) if _local_authority() else {},
        )
        if decision.outcome != "AI_PARSED":
            return decision, contract
        bad = list(unverified_price_fields(contract))
        from capitalguard.application.services.stop_close_evidence import stop_close_in_text
        close_unverified = bool((decision.data or {}).get("stop_close")) and not stop_close_in_text(raw_text, (decision.data or {}).get("stop_close"))
        if close_unverified:
            bad.append("stop_close")  # the condition is not stated in the post: removed, and the reading goes to review
        if not bad:
            return decision, contract
        data = dict(decision.data or {})
        if close_unverified:
            data.pop("stop_close", None)
        for name in ("entry", "stop_loss"):
            if name in bad:
                data[name] = None
        keep = [t for i, t in enumerate(data.get("targets") or [], 1) if f"targets[{i}]" not in bad]
        data["targets"] = keep
        data.pop("financial_consistency", None)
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
        record["fallback_used"] = decision.outcome in ("LOCAL_PARSED", "LOCAL_KEPT") and decision.failure_class is not None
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


def shadow_enabled() -> bool:
    return (os.getenv(MODE_ENV) or "").strip() == SHADOW


def with_retry(
    ai_call: Callable[[str], Awaitable[dict]],
    delays: tuple[float, ...] = RETRY_DELAYS,
) -> Callable[[str], Awaitable[dict]]:
    """Retry transport/provider-limit failures with backoff. A usable reply (including no-signal) returns at once."""

    async def call(text: str) -> dict:
        attempt = 0
        while True:
            try:
                reply = await ai_call(text)
                retryable = isinstance(reply, dict) and reply.get("status") != "success" and reply.get("error_code") in AI_FAILURE_ERROR_CODES
                if not retryable or attempt >= len(delays):
                    return reply
            except AiProviderError:
                if attempt >= len(delays):
                    raise
            await asyncio.sleep(delays[attempt])
            attempt += 1

    return call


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
        async with _semaphore():
            decision, unread = await route_text_ai_first_verified(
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
