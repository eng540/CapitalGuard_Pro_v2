"""ق-9: the hourly simulation-completion sweeper.

Registered beside the other historical sweepers; one instance at a time (max_instances=1),
hourly cadence (owner definition), completing open simulations through the single owner,
SimulationCompletionService. Counts only are logged, never content.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)
# Uvicorn configures this logger at INFO. Do not raise root logging: HTTP
# transport INFO output can contain secret-bearing Telegram request URLs.
cycle_log = logging.getLogger("uvicorn.error.capitalguard.q9")

SWEEP_INTERVAL_SECONDS = 3600   # hourly cadence (owner definition)
SWEEP_FIRST_DELAY_SECONDS = 180


def _run_cycle() -> list[dict]:
    from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
    from capitalguard.infrastructure.db.uow import session_scope

    audit_records = []
    try:
        with session_scope() as session:
            return SimulationCompletionService().sweep(session, now=datetime.now(timezone.utc), audit_records=audit_records)
    finally:
        # This worker owns the outer session scope. Drain after its commit/rollback and close,
        # not merely after the dedicated advisory-lock connection has been returned.
        for message, *args in audit_records:
            try:
                cycle_log.info(message, *args)
            except Exception as exc:
                _log_swallowed(log, "q9_sweep:emit_evidence", exc)


async def simulation_completion_sweep_callback(context) -> None:
    from capitalguard.application.services.resource_priority import (
        Lane, LaneRefused, governor)
    token = governor.try_acquire_start(Lane.SIMULATION)
    if token is None:
        # Deferrable lane: live degradation or a running simulation
        # defers this cycle; durable state resumes it next hour.
        # Counts only, on the visible cycle logger: a deferred cycle
        # is never silent and never claims a finished summary.
        reason = "live_degraded" if governor.live_degraded else "lane_cap"
        cycle_log.info(
            "q9 cycle deferred: reason=%s attempted=0 closed=0 "
            "new_events=0 failed=0", reason)
        return

    def _run_cycle_started():
        # The worker claims the start instant itself: a degradation
        # flip between the grant and this thread's start defers the
        # cycle instead of beginning it degraded.
        if not governor.begin_start(token):
            raise LaneRefused(Lane.SIMULATION, "live_degraded")
        return _run_cycle()

    try:
        results = await asyncio.to_thread(_run_cycle_started)
    except LaneRefused as exc:
        cycle_log.info(
            "q9 cycle deferred: reason=%s attempted=0 closed=0 "
            "new_events=0 failed=0", exc.reason)
        return
    except Exception as exc:
        log.warning("q9 simulation completion sweep failed: %s", type(exc).__name__)
        return
    finally:
        governor.release_start(token)
    from capitalguard.application.services.simulation_completion_service import MARKET_UNPROVEN

    held = sum(r.get("status") == MARKET_UNPROVEN for r in results)
    closed = sum(r.get("status") == "CLOSED" for r in results)
    failed = sum(r.get("status") in {"FAILED", "PROVIDER_FAILED"} for r in results)
    new_events = sum(r.get("new_events", 0) for r in results if r.get("status") in {"OPEN", "CLOSED"})
    # sweep() returns each success only after its transaction commits. A
    # completed cycle is not proof that its attempted records all completed.
    cycle_log.info(
        "q9 cycle finished: attempted=%d closed=%d new_events=%d failed=%d%s",
        len(results) - held, closed, new_events, failed, f" market_unproven={held}" if held else "",
    )


def register_simulation_completion_sweeper(application) -> None:
    from capitalguard.interfaces.telegram.historical_ai_retry import MISFIRE_KWARGS

    jq = getattr(application, "job_queue", None)
    if jq is None:
        log.warning("No job queue: simulation completion sweeper not scheduled.")
        return
    jq.run_repeating(
        simulation_completion_sweep_callback,
        interval=SWEEP_INTERVAL_SECONDS,
        first=SWEEP_FIRST_DELAY_SECONDS,
        name="simulation-completion-sweeper",
        job_kwargs={**MISFIRE_KWARGS, "max_instances": 1},
    )
