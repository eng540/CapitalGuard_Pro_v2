from collections import OrderedDict
#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/api/main.py ---
# File: src/capitalguard/interfaces/api/main.py
# Backups are manual only; startup creates no backup task.

import logging
import asyncio
import os
import threading
from capitalguard.infrastructure.market.market_venue import spot_feed_enabled
import re
import html
import json
from decimal import Decimal
from pathlib import Path
import hmac
import time
from capitalguard.infrastructure.observability.swallow import (
    log_swallowed as _log_swallowed, sqlstate_of as _sqlstate_of)
from capitalguard.infrastructure.observability.build_identity import declared_build_identity
import traceback
import uuid
from time import perf_counter
from typing import List, Dict, Any, Optional, Tuple

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from telegram import Update, BotCommand
from telegram.ext import Application, ContextTypes, BasePersistence

from capitalguard.config import settings, validate_r5_noncommercial_controls
from capitalguard.boot import bootstrap_app, build_services
from capitalguard.interfaces.telegram.handlers import register_all_handlers
from capitalguard.interfaces.telegram.owner_web_app_menu import (
    configure_default_web_app_menu, configure_owner_web_app_menu, configured_web_app_origin,
)
from capitalguard.interfaces.telegram.handler_flow import safe_update_error_handler, track_private_events_dispatch
from capitalguard.interfaces.api.routers import auth as auth_router
from capitalguard.interfaces.api.routers import webapp as webapp_router
from capitalguard.interfaces.api.routers import channel_audit as channel_audit_router
from capitalguard.interfaces.api.routers import public_evidence
from capitalguard.interfaces.api.routers import v1 as v1_router
from capitalguard.interfaces.api.metrics import router as metrics_router
from capitalguard.interfaces.webhook.tradingview import router as tradingview_router
from capitalguard.interfaces.api.security.auth import validate_security_settings
from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.market_data_service import MarketDataService
from capitalguard.infrastructure.observability.metrics import HTTP_REQUEST_LATENCY_SECONDS, HTTP_REQUESTS_TOTAL


log = logging.getLogger(__name__)
TELEGRAM_WEBHOOK_ALLOWED_UPDATES = (
    "message",
    "callback_query",
    "channel_post",
    "edited_channel_post",
)
TELEGRAM_WEBHOOK_SECRET_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def validate_telegram_webhook_secret(secret: str | None) -> str:
    """Fail locally before Telegram rejects an invalid secret_token at startup."""
    if not secret:
        raise RuntimeError("TELEGRAM_WEBHOOK_SECRET is required when TELEGRAM_WEBHOOK_URL is configured.")
    if not TELEGRAM_WEBHOOK_SECRET_PATTERN.fullmatch(secret):
        raise RuntimeError(
            "TELEGRAM_WEBHOOK_SECRET must be 1-256 characters using only A-Z, a-z, 0-9, '_' or '-'."
        )
    return secret


# PTB persistence lives in infrastructure.telegram_persistence:
# PostgreSQL-backed when Redis does not answer (2026-12-24 external
# Redis stopped and Core refused to start), Redis byte-identical when
# it does. Re-exported here for the existing import paths.
from capitalguard.infrastructure.telegram_persistence import (  # noqa: E402
    PostgresPersistence,
    RedisPersistence,
    _PersistenceCodec,
    build_startup_persistence,
)
from capitalguard.infrastructure.telegram_persistence import dump_persistence as _dump_persistence  # noqa: E402
from capitalguard.infrastructure.telegram_persistence import load_persistence as _load_persistence  # noqa: E402

# --- FastAPI Application ---

app = FastAPI(title="CapitalGuard Pro API", version="27.2-webapp") # ✅ Version Bump
app.state.ptb_app = None
app.state.services = None
app.state.background_tasks: set[asyncio.Task] = set()
app.state.degraded_tasks: set[str] = set()
app.state.ready = False
app.state.runtime_status = "starting"
# Owner-visible summary of the boot progress resume (internal
# diagnostics only; feed/evidence gaps are owner-only, never a
# user surface).  None until startup runs it.
app.state.boot_progress_resume = None


def _on_background_task_done(task: asyncio.Task) -> None:
    app.state.background_tasks.discard(task)
    if task.cancelled():
        return
    try:
        error = task.exception()
    except asyncio.CancelledError:
        return
    if error is not None:
        task_name = task.get_name()
        app.state.degraded_tasks.add(task_name)
        log.error("Background task failed: %s", task_name, exc_info=(type(error), error, error.__traceback__))


def _register_background_task(task: asyncio.Task) -> None:
    """Track a long-lived task so shutdown cancels and awaits it cleanly."""
    app.state.background_tasks.add(task)
    task.add_done_callback(_on_background_task_done)


# Bounded retry for a top-level boot-resume failure (scope
# discovery / database unreachable).  Incident 2027-01-01: one
# transient database failure during a restart storm turned into a
# permanent boot_resume_failed -- the finisher never retries and
# the only recovery was another restart, whose own entrypoint
# database gates could fail the same way.  Retrying discovery in
# this thread keeps every rule intact: observers still start only
# after a completed resume, no bound is consumed on trust, and a
# database that stays down still ends named boot_resume_failed
# after the last delay instead of looping forever.
BOOT_RESUME_RETRY_DELAYS_SECONDS = (5, 15, 30, 60, 120, 240)


def _run_boot_progress_resume() -> None:
    """Resume the five progress checkpoints before live evaluation.

    Runs off the event loop, before the market observers start, so
    the generation the resumer acquires never fences a live tick
    and live evaluation resumes only over the last contiguous
    proven bounds reconciled here (verify chain/anchor, legacy
    receipts, persisted/evaluated bounds, manifests, named
    financial holes).  A scope that cannot resume stops named in
    the owner summary; healthy scopes and startup itself continue
    -- a resume failure never invents a result and never holds the
    whole process hostage.  A top-level failure (discovery/database)
    retries bounded with backoff before it may declare the boot
    failed.  Evaluating verified-but-unevaluated intervals belongs
    to the alert evaluation owner (no synchronous interval evaluator
    exists to inject), so those intervals stop named
    ``boot_evaluator_unavailable`` at the proven bound."""
    from capitalguard.application.services.boot_resume_wiring import (
        run_boot_progress_resume)
    from capitalguard.application.services.progress_resumer import (
        boot_resume_summary, degraded_boot_scopes,
        fatal_boot_blockers)
    from capitalguard.infrastructure.db.uow import _session_factory

    def _progress(done, total, scope):
        app.state.boot_progress_resume = {
            "status": "running", "scopes_done": done,
            "scopes_total": total,
            "current_scope": ":".join(scope) if scope else None}
        log.info(
            "Boot progress resume: %d/%s scope(s) done%s.",
            done, total if total is not None else "?",
            f", next {':'.join(scope)}" if scope else "")

    delays = tuple(BOOT_RESUME_RETRY_DELAYS_SECONDS)
    attempt = 0
    while True:
        attempt += 1
        app.state.boot_progress_resume = {
            "status": "running", "attempt": attempt}
        try:
            reports = run_boot_progress_resume(
                _session_factory, progress_callback=_progress)
            break
        except Exception as _exc:
            sqlstate = _sqlstate_of(_exc)
            if attempt > len(delays):
                app.state.boot_progress_resume = {
                    "status": "failed", "error": type(_exc).__name__,
                    "sqlstate": sqlstate, "attempts": attempt}
                log.error(
                    "Boot progress resume failed (%s sqlstate=%s) "
                    "after %d attempt(s); startup continues, no "
                    "progress bound was consumed on trust.",
                    type(_exc).__name__, sqlstate or "unknown",
                    attempt)
                return
            delay = delays[attempt - 1]
            app.state.boot_progress_resume = {
                "status": "running", "attempt": attempt,
                "last_error": type(_exc).__name__,
                "last_sqlstate": sqlstate,
                "retry_in_seconds": delay}
            log.error(
                "Boot progress resume attempt %d failed (%s "
                "sqlstate=%s); retrying in %ds, observers not "
                "started and no bound consumed on trust.",
                attempt, type(_exc).__name__,
                sqlstate or "unknown", delay)
            time.sleep(delay)
    summary = boot_resume_summary(reports)
    fatal = fatal_boot_blockers(reports)
    if fatal:
        # Verification failed for at least one scope (tamper,
        # anchor/horizon, ordering, resume failure): fail-closed.
        # Observers/outbox do not start and Ready is never
        # declared over unverified bounds; designed non-fatal
        # states (evaluator unavailable, financial proof pending,
        # probe unavailable, awaiting first/next verified batch)
        # do not land here.
        app.state.boot_progress_resume = {
            "status": "blocked", "scopes": summary,
            "fatal_blockers": {
                ":".join(scope): list(blockers)
                for scope, blockers in fatal.items()},
            "attempts": attempt}
        log.error(
            "Boot progress resume blocked by verification failure "
            "in %d scope(s); not ready.", len(fatal))
        for scope, blockers in sorted(fatal.items()):
            log.error("Boot resume fatal blocker %s: %s",
                      ":".join(scope), "; ".join(blockers))
        return
    degraded = degraded_boot_scopes(reports)
    app.state.boot_progress_resume = {
        "status": "completed", "scopes": summary,
        "degraded_scopes": {
            ":".join(scope): list(blockers)
            for scope, blockers in degraded.items()},
        "attempts": attempt}
    for scope, blockers in sorted(degraded.items()):
        # Declared degraded, owner-only (reviewer 20846): source
        # data absent/unproven for this scope, no bound consumed
        # past its hole, other scopes and startup proceed.  Feed/
        # evidence gaps are never a user surface.
        log.warning(
            "Boot resume degraded scope %s: %s",
            ":".join(scope), "; ".join(blockers))
    blocked = {scope: entry["blockers"]
               for scope, entry in summary.items()
               if entry["blockers"]}
    log.info(
        "Boot progress resume completed: %d scope(s), "
        "%d with named blockers.",
        len(summary), len(blocked))
    for scope, blockers in sorted(blocked.items()):
        log.warning("Boot progress resume blocker %s: %s",
                    scope, "; ".join(blockers))


async def _start_market_observers(alert_service, native_spot):
    if native_spot is not None:
        _register_background_task(asyncio.create_task(native_spot.run(), name='native-spot-evidence'))

    def build_initial_alert_index():
        # The AlertService loop and its locks do not exist until start().
        # Do the initial blocking database read off the API/capture loop too.
        return asyncio.run(alert_service.build_triggers_index())

    await asyncio.to_thread(build_initial_alert_index)
    alert_service.start()


async def _finish_boot_after_resume(resume_task, alert_service,
                                    native_spot, publication_outbox):
    """Start live evaluation only after boot resume completes.

    Boot resume verifies the whole persisted chain per scope; that
    reconciliation must precede live evaluation (its lease
    generation must never fence a live tick), but it must not hold
    the HTTP port hostage: uvicorn serves nothing until the
    lifespan startup handler returns, so awaiting resume inside
    on_startup meant /live never answered during a long verify
    and the platform killed/restarted the container in a loop
    (Hostless deploy of 93fdefbe, 2027-01-01).  Resume therefore
    runs as a background task and this finisher -- also background
    -- starts the market observers and outbox and only then marks
    ready.  Until then /live answers with runtime_status
    "starting" and /ready stays not-ready: liveness is not
    readiness, and no live tick is evaluated over unreconciled
    bounds.
    """
    await resume_task
    resume_state = app.state.boot_progress_resume or {}
    if resume_state.get("status") != "completed":
        # Top-level resume failure (scope discovery/DB down):
        # bounds were never reconciled, so live evaluation must
        # not start and ready must not be declared.  Named
        # per-scope blockers inside a completed resume are the
        # separate designed path and do not land here.
        app.state.ready = False
        app.state.runtime_status = "boot_resume_failed"
        log.error(
            "Boot progress resume failed at top level; market "
            "observers and outbox NOT started, service stays "
            "not-ready until a successful restart.")
        return
    degraded_scopes = resume_state.get("degraded_scopes") or {}
    if degraded_scopes:
        # Reviewer 20914: degraded is an operating gate, not a
        # label.  Hand every degraded scope to AlertService
        # BEFORE start so its ticks/replay/plan candles produce
        # no result and no send over the hole while healthy
        # scopes run; the gate lifts only on documented
        # verified recovery.  If the gate cannot be applied,
        # fail closed: observers do not start over the hole.
        apply_gate = getattr(
            alert_service, "apply_boot_degraded_scopes", None)
        applied = apply_gate(degraded_scopes) \
            if callable(apply_gate) else []
        if len(applied) != len(degraded_scopes):
            app.state.ready = False
            app.state.runtime_status = "boot_resume_failed"
            log.error(
                "Boot degraded scope gate could not be applied "
                "to all %d scope(s) (applied %s); market "
                "observers and outbox NOT started.",
                len(degraded_scopes), applied)
            return
    await _start_market_observers(alert_service, native_spot)
    log.info("AlertService background tasks started.")
    if publication_outbox:
        await publication_outbox.start()
        log.info("PublicationOutbox worker started.")
    app.state.ready = True
    app.state.runtime_status = "ready"
    log.info("🚀 Application startup sequence complete.")


# ✅ WEBAPP SUPPORT: Mount static files for WebApp
app.mount("/static", StaticFiles(directory="src/capitalguard/interfaces/api/static"), name="static")


def _request_correlation_id(request: Request) -> str:
    candidate = request.headers.get("X-Request-ID", "").strip()
    if candidate and len(candidate) <= 128 and re.fullmatch(r"[A-Za-z0-9._:-]+", candidate):
        return candidate
    return uuid.uuid4().hex


def _metric_route_label(request: Request) -> str:
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    return route_path if isinstance(route_path, str) else "unmatched"


@app.middleware("http")
async def observe_http_request(request: Request, call_next):
    """Record only method, route template, status, and duration for non-scrape
    requests, and apply default protective headers (stage 4.3).

    Framing: Core HTML surfaces (/new, /preview/values, /dash, /portfolio)
    are Telegram Mini App pages, so no X-Frame-Options DENY/SAMEORIGIN;
    HTML without its own CSP gets frame-ancestors limited to self +
    Telegram origins. Stricter route CSP/cache headers are never replaced.
    """
    started = perf_counter()
    correlation_id = _request_correlation_id(request)
    request.state.correlation_id = correlation_id
    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = correlation_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
        )
        forwarded_proto = request.headers.get("x-forwarded-proto", "")
        if request.url.scheme == "https" or "https" in {
            part.strip().lower() for part in forwarded_proto.split(",")
        }:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if response.headers.get("content-type", "").startswith("text/html"):
            frame_ancestors = (
                "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
            )
            csp = response.headers.get("Content-Security-Policy")
            if csp is None:
                response.headers["Content-Security-Policy"] = frame_ancestors
            elif "frame-ancestors" not in csp:
                # Route CSP (e.g. /new) keeps its own directives; only the
                # missing Telegram framing rule is appended. Stricter routes
                # already declaring frame-ancestors 'none' are untouched.
                response.headers["Content-Security-Policy"] = (
                    csp.rstrip("; ") + "; " + frame_ancestors
                )
        if request.url.path in ("/ready", "/health", "/internal/ready"):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/static/"):
            # Unhashed Core assets: short cache with revalidation, never immutable.
            response.headers.setdefault("Cache-Control", "public, max-age=300, must-revalidate")
    except Exception:
        if request.url.path != "/metrics":
            labels = {"method": request.method, "route": _metric_route_label(request), "status": "500"}
            HTTP_REQUESTS_TOTAL.labels(**labels).inc()
            HTTP_REQUEST_LATENCY_SECONDS.labels(**labels).observe(perf_counter() - started)
        raise
    if request.url.path != "/metrics":
        labels = {"method": request.method, "route": _metric_route_label(request), "status": str(response.status_code)}
        HTTP_REQUESTS_TOTAL.labels(**labels).inc()
        HTTP_REQUEST_LATENCY_SECONDS.labels(**labels).observe(perf_counter() - started)
    return response

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Type-only log and one fixed safe reply: exception text/tracebacks can carry the bot token or DB URL.
    await safe_update_error_handler(update, context)

@app.on_event("startup")
async def on_startup():
    # Bounded thread pools (see alert loop): default sizing follows
    # host cpu_count, not the container CPU quota.
    try:
        from concurrent.futures import ThreadPoolExecutor
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(
            max_workers=settings.CORE_IO_THREAD_WORKERS,
            thread_name_prefix="core-io"))
        import anyio
        anyio.to_thread.current_default_thread_limiter().total_tokens = (
            settings.CORE_IO_THREAD_WORKERS)
    except Exception as _exc:
        log.warning("Thread pool bound not applied (%s)", type(_exc).__name__)
    app.state.runtime_status = "starting"
    app.state.ready = False
    app.state.degraded_tasks.clear()
    log.info("🚀 Application startup sequence initiated...")
    try:
        from capitalguard.application.services.loop_freeze_watchdog import start_loop_freeze_watchdog
        start_loop_freeze_watchdog(asyncio.get_running_loop())
    except Exception as _exc:
        log.warning("LoopFreezeWatchdog not started (%s)", type(_exc).__name__)

    validate_security_settings()
    r5_controls = validate_r5_noncommercial_controls()
    log.info(
        "R5 noncommercial controls verified: billing=%s copy_trading=%s auto_trade=%s trade_live=%s",
        r5_controls["billing_enabled"],
        r5_controls["copy_trading_enabled"],
        r5_controls["auto_trade_enabled"],
        r5_controls["trade_live_enabled"],
    )

    # Version/schema compatibility: refuse to serve an incompatible
    # pair (downgraded schema, or schema newer than this binary after
    # an official rollback) with a declared Arabic reason, before any
    # surface can be served without the owner restrictions.
    from capitalguard.application.services import owner_controls as _owner_controls
    from capitalguard.infrastructure.db.uow import session_scope as _compat_session_scope
    try:
        with _compat_session_scope() as _compat_session:
            _owner_controls.check_schema_compatibility(_compat_session)
    except _owner_controls.OwnerControlUnavailable as _compat_exc:
        raise RuntimeError(_compat_exc.declared_message) from _compat_exc
    log.info("Version/schema compatibility verified.")
    # Durable feed evidence: name this restart against the previous
    # process and preserve its degradation snapshot, so an unexplained
    # host restart no longer wipes the failure-layer evidence.
    try:
        from capitalguard.infrastructure.observability.feed_evidence import (
            record_process_start as _record_feed_start,
        )
        with _compat_session_scope() as _feed_session:
            _feed_start = _record_feed_start(
                _feed_session,
                build_commit=os.getenv("DEPLOY_SOURCE_SHA"))
        log.info("Feed evidence restart reason: %s",
                 _feed_start.get("restart_reason"))
    except Exception as _exc:
        log.warning("Feed evidence start record unavailable (%s)",
                    type(_exc).__name__)

    # Boot progress resume: reconcile the five progress checkpoints
    # to the last contiguous proven bound per scope before any live
    # evaluation.  It runs in the background and the market
    # observers start only after it completes (see
    # _finish_boot_after_resume): awaiting it here blocked the
    # lifespan handler, so uvicorn never served /live during a
    # long whole-chain verify and the deploy timed out in a
    # restart loop.  A named failure here does not stop startup
    # or healthy symbols.
    boot_resume_task = asyncio.create_task(
        asyncio.to_thread(_run_boot_progress_resume),
        name="boot-progress-resume")
    _register_background_task(boot_resume_task)

    # Redis stays the backend while it answers; when it does not (or is
    # unset) PTB persistence runs on the existing PostgreSQL database.
    # Core never refuses to start over Redis alone again.
    persistence, persistence_backend = build_startup_persistence()
    # Checkable backend evidence for /ready (a coarse enum only --
    # "redis" or "postgresql", never a URL or credential): /ready=200
    # alone must not be the only proof of which store is live after
    # the transition.
    app.state.ptb_persistence_backend = persistence_backend
    log.info("PTB persistence backend: %s.", persistence_backend)


    # Declared exception from preservation (both backends, every
    # startup, unchanged policy): conversation states
    # (ptb:v2:conversations / the conversations namespace) are
    # cleared for a clean start; user/chat/bot/callback state is
    # preserved. This is the one namespace never carried across a
    # restart.
    log.warning("Clearing conversation states (declared preservation "
                "exception) to ensure a clean start...")
    await persistence.clear_conversations()
    log.info("Conversation states cleared (declared exception); "
             "other PTB state preserved.")

    ptb_app = bootstrap_app(persistence=persistence)
    if not ptb_app:
        raise RuntimeError("Could not create Telegram Application; refusing to start.")

    app.state.ptb_app = ptb_app
    await ptb_app.initialize()
    log.info("Telegram app initialized and persistence data loaded.")

    app.state.services = build_services(ptb_app=ptb_app)
    ptb_app.bot_data["services"] = app.state.services
    register_all_handlers(ptb_app)
    ptb_app.add_error_handler(error_handler)

    # Populate the symbol cache in the background: it is an external
    # catalog fetch (Binance, then CoinGecko), and with egress blocked
    # or a provider hanging it must not delay /health and /ready --
    # the boot proof runs with blocked egress, and a catalog that has
    # never been observed already reads as unknown, never as a
    # verified negative listing. The refresh still starts at startup
    # and the auto-refresh loop below keeps its cadence.
    market_data_service: MarketDataService = app.state.services.get("market_data_service")
    if market_data_service:
        log.info("Populating symbol cache (MarketDataService) in background...")
        _register_background_task(asyncio.create_task(
            market_data_service.refresh_symbols_cache(),
            name="market-data-initial-refresh",
        ))
        # ✅ P4-FIX: Circuit Breaker auto-recovery loop
        # يُعيد محاولة Binance تلقائياً بعد cooldown (30 دقيقة افتراضياً)
        # لا يستهلك موارد — ينام حتى ينتهي الـ cooldown
        market_refresh_task = asyncio.create_task(
            market_data_service._auto_refresh_loop(),
            name="market-data-auto-refresh",
        )
        _register_background_task(market_refresh_task)
        log.info("MarketDataService auto-refresh loop started.")
    else:
        log.error("MarketDataService not found, cache will not be populated on startup.")
    # --- End of Fix ---

    alert_service: AlertService = app.state.services.get("alert_service")
    if not alert_service:
        raise RuntimeError("AlertService is required; refusing to start without it.")
    publication_outbox = app.state.services.get("publication_outbox_service")
    _register_background_task(asyncio.create_task(
        _finish_boot_after_resume(
            boot_resume_task, alert_service,
            app.state.services.get('native_spot_evidence_owner'),
            publication_outbox),
        name="boot-finish-after-resume"))

    async def _feed_evidence_loop():
        # One small durable snapshot a minute: degradation evidence
        # survives the restart it may be needed to explain.
        from capitalguard.infrastructure.db.uow import session_scope as _fs
        from capitalguard.infrastructure.observability.feed_evidence import (
            persist_snapshot as _persist_feed,
        )
        while True:
            try:
                snapshot = alert_service.feed_diagnostics()
                def _write():
                    with _fs() as _session:
                        _persist_feed(_session, snapshot)
                await asyncio.to_thread(_write)
            except asyncio.CancelledError:
                raise
            except Exception as _exc:
                log.warning("Feed evidence persist unavailable (%s)",
                            type(_exc).__name__)
            await asyncio.sleep(60)
    _register_background_task(asyncio.create_task(
        _feed_evidence_loop(), name="feed-evidence"))

    # PublicationOutbox starts in _finish_boot_after_resume, after
    # boot resume and the market observers.

    # Backups are manual-only (owner order 2026-12-29): no scheduled
    # backup task is created at startup, whatever the environment says.

    # A6: weekly awareness notice for PENDING recommendations that never activated (notice only,
    # never changes state on its own). Runs after all critical dependencies are ready.
    from capitalguard.application.services.pending_reminder_service import pending_reminder_loop
    reminder_task = asyncio.create_task(
        pending_reminder_loop(app.state.services.get("notifier")),
        name="pending-reminder",
    )
    _register_background_task(reminder_task)

    # Durable PARTIAL channel-audit resumes: due work records are claimed
    # and run by Core itself after Retry-After, across restarts.
    from capitalguard.application.services.channel_audit_service import audit_retry_loop
    _register_background_task(asyncio.create_task(
        audit_retry_loop(), name="channel-audit-retry"))

    private_commands = [
        BotCommand("newrec", "📊 New Recommendation"),
        BotCommand("myportfolio", "📂 View My Trades"),
        BotCommand("pending", "⏳ My Pending Recommendations"),
        BotCommand("help", "ℹ️ Show Help"),
    ]
    await ptb_app.bot.set_my_commands(private_commands)
    log.info("Bot commands configured.")
    await configure_owner_web_app_menu(
        ptb_app.bot, settings.TELEGRAM_WEB_APP_URL, settings.TELEGRAM_WEB_APP_OWNER_CHAT_ID,
    )
    await configure_default_web_app_menu(ptb_app.bot, settings.TELEGRAM_WEB_APP_URL)

    if settings.TELEGRAM_WEBHOOK_URL:
        webhook_secret = validate_telegram_webhook_secret(settings.TELEGRAM_WEBHOOK_SECRET)
        await ptb_app.bot.set_webhook(
            url=settings.TELEGRAM_WEBHOOK_URL,
            secret_token=webhook_secret,
            allowed_updates=TELEGRAM_WEBHOOK_ALLOWED_UPDATES,
        )
        log.info(f"Webhook set to {settings.TELEGRAM_WEBHOOK_URL}")

    from capitalguard.interfaces.telegram.role_menu import register_test_menu_cleanup
    register_test_menu_cleanup(ptb_app)
    await ptb_app.start()
    log.info("Telegram bot started.")
    if ptb_app.bot:
        log.info(f"✅ Bot is running as @{ptb_app.bot.username}")

    # Ready is marked by _finish_boot_after_resume once boot
    # resume, market observers and outbox are actually running;
    # until then runtime_status stays "starting" and /ready
    # reports not-ready while /live already answers.
    log.info("Startup handler complete; awaiting boot resume "
             "before live evaluation and ready.")

@app.on_event("shutdown")
async def on_shutdown():
    app.state.runtime_status = "stopping"
    log.info("🔌 Application shutdown sequence initiated...")
    app.state.ready = False
    native_spot = app.state.services.get('native_spot_evidence_owner') if app.state.services else None
    if native_spot is not None:
        native_spot.close_admission()
    tasks = tuple(app.state.background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if native_spot is not None:
        await native_spot.drain()
    alert_service: AlertService | None = (
        app.state.services.get("alert_service") if app.state.services else None
    )
    # Reviewer 20342: AlertService.stop() returns False on a
    # declared degraded/incomplete stop (e.g. checkpoint thread
    # alive past the bounded join, leases not released).  That
    # must never be marked graceful or logged complete,
    # and the graceful marker below is withheld while the
    # stuck thread commit may still land.
    alert_stop_complete = True
    if alert_service:
        alert_stop_complete = alert_service.stop() is not False
        if alert_stop_complete:
            log.info("AlertService stopped.")
        else:
            log.error(
                "AlertService stop DEGRADED/incomplete: declared "
                "in owner diagnostics (stop_degraded); shutdown "
                "will not be marked graceful.")
    publication_outbox = app.state.services.get("publication_outbox_service") if app.state.services else None
    if publication_outbox:
        await publication_outbox.stop()
        log.info("PublicationOutbox worker stopped.")
    if app.state.ptb_app:
        await app.state.ptb_app.stop()
        await app.state.ptb_app.shutdown()
        log.info("Telegram app shut down.")
    if alert_stop_complete:
        try:
            from capitalguard.infrastructure.db.uow import session_scope as _gs
            from capitalguard.infrastructure.observability.feed_evidence import (
                mark_graceful_shutdown as _mark_graceful,
            )
            with _gs() as _graceful_session:
                _mark_graceful(_graceful_session)
        except Exception as _exc:
            log.warning("Feed evidence graceful marker unavailable (%s)",
                        type(_exc).__name__)
    else:
        log.error(
            "Graceful-shutdown marker withheld: AlertService "
            "stop was degraded/incomplete.")
    app.state.runtime_status = (
        "stopped" if alert_stop_complete else "stopped_incomplete")
    if alert_stop_complete:
        log.info("🔌 Application shutdown complete.")
    else:
        log.error(
            "🔌 Application shutdown DEGRADED/incomplete "
            "(AlertService stop did not complete).")

@app.get("/live", status_code=200, tags=["System"])
def liveness_check():
    """Process liveness: independent from external dependencies and startup readiness."""
    return {"status": "ok", "runtime_status": app.state.runtime_status}



STUCK_RECEIPT_AFTER_SECONDS = 600
STUCK_RECEIPT_MAX_AGE_SECONDS = 86400
# Counts are oversight signals, not live state: 5 minutes keeps the
# metered-DB transfer of the background refresh negligible.
STUCK_RECEIPT_CACHE_SECONDS = 300
_STUCK_CACHE: dict = {"value": None, "left": None, "at": None, "running": False}

# CG-A09: ai-service health is an announced readiness signal. The probe is
# cached and refreshed in a background thread (like the stuck-receipt counts)
# so /ready never waits on the ai-service, and only a coarse enum is ever
# disclosed: no URL, host, provider, or error text leaves this process.
AI_SERVICE_PROBE_CACHE_SECONDS = 30.0
AI_SERVICE_PROBE_TIMEOUT_SECONDS = 2.0
_AI_SERVICE_CACHE: dict = {"status": "unknown", "at": None, "running_since": None}


def _ai_service_probe_url() -> str | None:
    """Origin of the configured AI_SERVICE_URL + /ready, or None when unset.

    AI_SERVICE_URL points at a parse endpoint (…/ai/parse); the ai-service
    readiness route lives at its origin. An unparseable value returns ""
    (configured but invalid), distinct from unset.
    """
    # Same effective configuration as the image reader: process env, else
    # Settings (which also reads .env). Env-only would report unconfigured
    # while a .env-configured reader is actually degraded (reviewer 15050).
    raw = (os.getenv("AI_SERVICE_URL") or getattr(settings, "AI_SERVICE_URL", None) or "").strip()
    if not raw:
        return None
    from urllib.parse import urlsplit

    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}/ready"


def _probe_ai_service(url: str) -> str:
    """One bounded probe: "ok" only on HTTP 200 with status ok, else "degraded"."""
    import httpx

    try:
        from capitalguard.application.services.ai_service_auth import ai_service_headers
        response = httpx.get(url, timeout=AI_SERVICE_PROBE_TIMEOUT_SECONDS, headers=ai_service_headers())
        if response.status_code != 200:
            return "degraded"
        body = response.json()
    except Exception as exc:
        _log_swallowed(log, "main:ai_service_probe", exc, level=logging.WARNING)
        return "degraded"
    return "ok" if isinstance(body, dict) and body.get("status") == "ok" else "degraded"


def _refresh_ai_service_status() -> None:
    cache = _AI_SERVICE_CACHE  # bound at start, like _refresh_stuck_receipts
    try:
        url = _ai_service_probe_url()
        if url is None:
            cache["status"] = "unconfigured"
        elif url == "":
            cache["status"] = "degraded"
        else:
            cache["status"] = _probe_ai_service(url)
    except Exception as exc:
        _log_swallowed(log, "main:ai_service_refresh", exc, level=logging.WARNING)
        cache["status"] = "degraded"
    finally:
        cache["at"] = time.monotonic()
        cache["running_since"] = None


def _ai_service_status() -> tuple[str, float | None]:
    """(enum, probe age seconds). Never blocks, never raises.

    A proven degradation ("degraded": configured but unreachable, invalid,
    or not ok) turns /ready red. "unknown" (first probe still in flight)
    and "unconfigured" (no AI_SERVICE_URL; declared local-fallback mode)
    are announced in the summary without turning readiness red.
    """
    import threading

    cache = _AI_SERVICE_CACHE
    try:
        now = time.monotonic()
        at = cache.get("at")
        stale = at is None or now - float(at) > AI_SERVICE_PROBE_CACHE_SECONDS
        running_since = cache.get("running_since")
        # A refresh thread that died must not pin the status at unknown:
        # allow a new probe once the previous one outlives its timeout bound.
        running = running_since is not None and now - float(running_since) < (
            AI_SERVICE_PROBE_TIMEOUT_SECONDS + 8.0
        )
        if stale and not running:
            cache["running_since"] = now
            threading.Thread(
                target=_refresh_ai_service_status, name="ai-service-probe", daemon=True
            ).start()
        age = None if at is None else round(now - float(at), 1)
        status = cache.get("status")
        if status not in ("ok", "degraded", "unconfigured", "unknown"):
            status = "unknown"
        return status, age
    except Exception as exc:
        _log_swallowed(log, "main:ai_service_status", exc, level=logging.WARNING)
        return "unknown", None


def _count_stuck_receipts(session, now=None) -> int:
    """Auto-intake (DIRECT_AUTO) receipts from the last STUCK_RECEIPT_MAX_AGE_SECONDS that are still STAGED after
    STUCK_RECEIPT_AFTER_SECONDS with no AI routing record at all: the reading never arrived and no verdict was
    stored (like receipt 98). A receipt that has a record (even REVIEW_REQUIRED) got its verdict and
    waits for the user by design, so it is not counted. Manual batches are not counted. A receipt stays counted (marked or not) until the deferred re-read resolves it
    or gives up with its one final note (ai_retry.notified); then it leaves this count and, if it gave up, shows in left. Counts only, no content."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt as R
    from sqlalchemy import func, or_, select

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=STUCK_RECEIPT_AFTER_SECONDS)
    oldest = (now or datetime.now(timezone.utc)) - timedelta(seconds=STUCK_RECEIPT_MAX_AGE_SECONDS)
    # Count in SQL on extracted keys only: fetching metadata_json for
    # up to 500 rows every refresh moved whole receipt metadata over
    # the metered DB link for a single integer. ai_routing is only
    # ever written as a record dict, so a null extract is its absence.
    notified = R.metadata_json["ai_retry"]["notified"].as_string()
    return int(session.execute(
        select(func.count()).select_from(R).where(
            R.validation_status == "STAGED",
            R.created_at < cutoff,
            R.created_at > oldest,
            R.metadata_json["intake_mode"].as_string() == "DIRECT_AUTO",
            R.metadata_json["ai_routing"].as_string().is_(None),
            or_(notified.is_(None), notified == ""),
        )
    ).scalar() or 0)

def _count_left_receipts(session, now=None) -> int:
    """Auto-intake receipts the deferred AI re-read gave up on (marked LEFT after 24h, or FAIL after the last try, each with its one final note) in the last 7 days. Counts only."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt as R
    from sqlalchemy import func, select

    since = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    return int(session.execute(
        select(func.count()).select_from(R).where(
            R.validation_status == "STAGED",
            R.created_at > since,
            R.metadata_json["ai_retry"]["notified"].as_string().in_(("LEFT", "FAIL")),
        )
    ).scalar() or 0)


def _count_duplicate_events(session, now=None) -> int:
    """Single-fire user-trade events (ACTIVATED, SL_HIT, TPn_HIT, FINAL_CLOSE, MANUAL_CLOSE) recorded more than once for the same trade in the last 7 days.
    Counts only; 0 is the healthy value. A lost event cannot be counted from the log itself, only a repeated one."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models.user_trade_event import UserTradeEvent as E
    from sqlalchemy import func, select

    since = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    single = (E.event_type.in_(("ACTIVATED", "SL_HIT", "FINAL_CLOSE", "MANUAL_CLOSE")) | E.event_type.like("TP%\\_HIT", escape="\\"))
    grouped = (select(E.user_trade_id, E.event_type).where(E.event_timestamp > since, single)
               .group_by(E.user_trade_id, E.event_type).having(func.count(E.id) > 1).limit(1000).subquery())
    return int(session.execute(select(func.count()).select_from(grouped)).scalar() or 0)


STUCK_SHADOW_REC_MIN_AGE_SECONDS = 900  # longer than the whole background activation retry window


def _count_stuck_shadow_recs(session, now=None) -> int:
    """F-44 detection: recommendations still marked shadow (not monitored, not tracked) more than 15 minutes after creation,
    i.e. past the whole background activation retry window. Closed ones are ignored. Counts only; 0 is the healthy value.
    Detection only: no repair, no state change."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.domain.entities import RecommendationStatus
    from sqlalchemy import func, select

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=STUCK_SHADOW_REC_MIN_AGE_SECONDS)
    return int(session.execute(
        select(func.count()).select_from(Recommendation).where(
            Recommendation.is_shadow.is_(True),
            Recommendation.created_at < cutoff,
            Recommendation.status.in_((RecommendationStatus.PENDING, RecommendationStatus.ACTIVE)),
        )
    ).scalar() or 0)


def _refresh_stuck_receipts() -> None:
    """Background thread: /ready never waits for the DB. A 1s statement timeout bounds the query on Postgres."""
    import time
    cache = _STUCK_CACHE  # bound at start: a late thread never writes into a different cache
    # Before startup completes the counters are unknown, not zero: keep them None until the app is ready.
    if not getattr(app.state, "ready", False):
        cache["value"] = cache["left"] = cache["dup_events"] = cache["shadow_stuck"] = None
        cache["at"] = time.monotonic()
        cache["running"] = False
        return
    try:
        from capitalguard.infrastructure.db.uow import session_scope
        from sqlalchemy import text

        with session_scope() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET LOCAL statement_timeout = 1000"))
            cache["value"] = _count_stuck_receipts(session)
            cache["left"] = _count_left_receipts(session)
            cache["dup_events"] = _count_duplicate_events(session)
            cache["shadow_stuck"] = _count_stuck_shadow_recs(session)
    except Exception:
        cache["value"] = None
        cache["left"] = None
        cache["dup_events"] = None
        cache["shadow_stuck"] = None
    finally:
        cache["at"] = time.monotonic()
        cache["running"] = False


def _stuck_receipt_count() -> int | None:
    """Cached count (None = unknown). Starts a background refresh when the cache is older than 60s; never blocks, never raises."""
    import threading
    import time
    try:
        at = _STUCK_CACHE["at"]
        stale = at is None or time.monotonic() - float(at) > STUCK_RECEIPT_CACHE_SECONDS
        if stale and not _STUCK_CACHE["running"]:
            _STUCK_CACHE["running"] = True
            threading.Thread(target=_refresh_stuck_receipts, name="stuck-receipts", daemon=True).start()
    except Exception:
        _STUCK_CACHE["running"] = False
    return _STUCK_CACHE["value"]


_BOOT_MONO = time.monotonic()
FEED_BLIND_GRACE_SECONDS = 180.0
FEED_BLIND_CONFIRM_SECONDS = 60.0
# Newest routed tick older than this (with active triggers) is a
# stale feed; mirrors AlertService._FEED_STALE_TICK_SECONDS, pinned
# together by test so the two definitions cannot drift silently.
FEED_STALE_TICK_SECONDS = 120.0
_BLIND_FIRST_SEEN: list = [None]
_BLIND_FIRST_SEEN_SPOT: list = [None]


def _alert_feed_blind(alert_service, symbol_ages: dict, market: Optional[str] = None, state: Optional[list] = None) -> bool:
    """True when the index holds active triggers but the judged market's feed is not live: its WS socket
    disconnected, its newest routed tick older than FEED_STALE_TICK_SECONDS, or no tick ever -- each
    confirmed for FEED_BLIND_CONFIRM_SECONDS (from the proven disconnect/silence start where one exists,
    else from first observation after the startup grace) so a transient drop never turns /ready red.
    That confirmation clock is shared with the owner /ops_status face: a real AlertService owns it
    (observe_feed_blind) and both surfaces observe through it, so neither confirms from trigger age
    alone and both confirm together once the window completes.
    A feed that silently watches nothing must turn /ready red (it did once: 0 symbols for 13 minutes;
    again 2026-12-27: Futures socket down ~24 minutes with a 329s-old tick and /ready green, because
    any historical tick used to satisfy this check forever). Known limit: triggers only on very thin
    symbols with no trade for that long can read blind; a quiet market is debounced, not excluded.
    Service-wide only; never per symbol."""
    _st = _BLIND_FIRST_SEEN if state is None else state
    if alert_service is None:
        _st[0] = None
        return False
    observer = getattr(alert_service, "observe_feed_blind", None)
    if callable(observer):
        try:
            result = observer(
                market, symbol_ages, fallback_started_mono=_BOOT_MONO)
        except Exception as _exc:
            _log_swallowed(log, "main:feed_blind_check", _exc, level=logging.WARNING)
            return False
        if isinstance(result, dict) and isinstance(result.get("blind"), bool):
            first_seen = result.get("first_seen")
            if first_seen is None or (
                    isinstance(first_seen, (int, float))
                    and not isinstance(first_seen, bool)
                    and float("-inf") < first_seen < float("inf")):
                # Mirror for existing callers/tests that read the
                # module state; the service state is authoritative
                # and is never seeded from this list.
                _st[0] = first_seen
                return result["blind"]
        # A stand-in without the shared observer contract falls
        # through to the first-seen logic below, judging the same
        # three shapes (disconnected / stale tick / no tick).
    now = time.monotonic()
    ages = [float(age) for age in (symbol_ages or {}).values()
            if isinstance(age, (int, float))
            and not isinstance(age, bool)
            and float("-inf") < age < float("inf")]
    newest_age = min(ages) if ages else None
    streamer = getattr(alert_service, "streamer", None)
    try:
        client = getattr(
            streamer, "spot_client" if market == "Spot" else "client",
            None) if streamer is not None else None
        disconnected = getattr(client, "connected", None) is False
    except Exception:
        client, disconnected = None, False
    if not disconnected and newest_age is not None \
            and newest_age <= FEED_STALE_TICK_SECONDS:
        _st[0] = None
        return False
    started = getattr(alert_service, "_started_mono", None)
    base = started if isinstance(started, (int, float)) else _BOOT_MONO
    if now - base < FEED_BLIND_GRACE_SECONDS:
        _st[0] = None
        return False
    try:
        if int(alert_service.active_trigger_count() if market is None else alert_service.active_trigger_count(market)) <= 0:
            _st[0] = None
            return False
    except Exception as _exc:
        _log_swallowed(log, "main:feed_blind_check", _exc, level=logging.WARNING)
        return False
    # Proven-duration shapes confirm from their own start (the
    # disconnect stamp, or when the newest tick crossed the stale
    # bound -- earliest of both, so a stampless disconnect never
    # masks proven tick silence); no-tick keeps the
    # first-observation clock.
    proven_candidates = []
    if disconnected:
        stamp = getattr(client, "disconnected_since_mono", None)
        if isinstance(stamp, (int, float)) \
                and not isinstance(stamp, bool) \
                and float("-inf") < stamp < float("inf"):
            proven_candidates.append(float(stamp))
    if newest_age is not None and newest_age > FEED_STALE_TICK_SECONDS:
        proven_candidates.append(
            now - newest_age + FEED_STALE_TICK_SECONDS)
    proven_start = min(proven_candidates) if proven_candidates else None
    if proven_start is not None:
        proven_start = max(proven_start,
                           base + FEED_BLIND_GRACE_SECONDS)
        _st[0] = proven_start if _st[0] is None \
            else min(_st[0], proven_start)
    elif _st[0] is None:
        _st[0] = now
    return now - _st[0] >= FEED_BLIND_CONFIRM_SECONDS


SPOT_SILENT_SECONDS = 600.0


def _spot_silent_count(alert_service, spot_ages: dict) -> int:
    """Informational count: Spot index keys with triggers whose last tick is missing or older than SPOT_SILENT_SECONDS
    (a symbol that does not trade on Spot, e.g. a futures-only 1000-prefixed name, looks like this). Counts only."""
    try:
        keys = [k for k in list(alert_service.active_triggers.keys()) if k.endswith(":Spot") and alert_service.active_triggers.get(k)]
    except Exception as _exc:
        _log_swallowed(log, "main:spot_silent", _exc, level=logging.WARNING)
        return 0
    return sum(1 for k in keys if spot_ages.get(k) is None or spot_ages[k] > SPOT_SILENT_SECONDS)


def _plan_meter_lock_timeouts() -> int:
    from capitalguard.application.services import entitlement_service

    return int(entitlement_service.METER_LOCK_TIMEOUTS)


def _readiness_detail() -> tuple[bool, dict]:
    """Dependency readiness with explicit degraded background-task reporting.

    B3 / F-11: also fails when the AlertService monitoring thread has died -
    it runs in a daemon thread inside this process, so a crash there used to
    leave readiness green while price monitoring was silently down. /health is
    intentionally unchanged (Railway healthcheck): a transient thread state
    must not trigger a restart loop. Full detail is internal only (stage
    4.3): the public /ready returns a summary, /internal/ready serves this
    detail behind the diagnostics guard.
    """
    services = getattr(app.state, "services", None)
    runtime_status = getattr(app.state, "runtime_status", "unknown")
    telegram_ready = bool(getattr(app.state, "ptb_app", None))
    degraded_tasks = getattr(app.state, "degraded_tasks", None)
    alert_service: AlertService | None = services.get("alert_service") if services else None
    alert_thread_alive = bool(alert_service and alert_service.is_running())
    tick_age = alert_service.last_tick_age_seconds() if alert_service else None
    degraded_symbols = alert_service.degraded_symbols() if alert_service else []
    symbol_ages = alert_service.symbol_tick_ages() if alert_service else {}
    spot_enabled = spot_feed_enabled()
    def coverage_count(name):
        reader = getattr(alert_service, name, None)
        try:
            count = reader() if callable(reader) else None
        except Exception as exc:
            _log_swallowed(log, "main:scalar_spot_coverage", exc, level=logging.WARNING)
            count = None
        return count if type(count) is int and count >= 0 else None

    spot_count = coverage_count("scalar_spot_trigger_count")
    other_spot_count = coverage_count("other_spot_trigger_count")
    spot_held = coverage_count("scalar_spot_reconciliation_held_count") if spot_enabled else 0
    other_spot_held = coverage_count("other_spot_cutover_held_count") if spot_enabled else 0
    spot_without_feed = (0 if spot_enabled else spot_count) if spot_count is not None else None
    other_spot_without_feed = (0 if spot_enabled else other_spot_count) if other_spot_count is not None else None
    spot_degradation = None
    if spot_count is None or other_spot_count is None or spot_held is None or other_spot_held is None:
        spot_degradation = "COVERAGE_UNVERIFIABLE"
    elif spot_without_feed or other_spot_without_feed:
        spot_degradation = "FEED_DISABLED_WITH_OPEN_RECOMMENDATIONS"
    elif spot_held or other_spot_held:
        spot_degradation = "ORDERED_SPOT_RECONCILIATION_PENDING"
    spot_checks, spot_red = {}, False
    spot_degraded: list = []
    spot_blind = False
    if spot_enabled:
        # Per-market view, only when the Spot feed is on (flag off keeps the exact contract above).
        # A Futures tick must never make a dead Spot feed look healthy: ages, degraded and blind are split per market.
        futures_ages = {k: v for k, v in symbol_ages.items() if k.endswith(":Futures")}
        spot_ages = {k: v for k, v in symbol_ages.items() if k.endswith(":Spot")}
        spot_degraded = [d for d in degraded_symbols if d.endswith(":Spot")]
        degraded_symbols = [d for d in degraded_symbols if not d.endswith(":Spot")]
        symbol_ages = futures_ages
        spot_blind = _alert_feed_blind(alert_service, spot_ages, market="Spot", state=_BLIND_FIRST_SEEN_SPOT)
        silent = _spot_silent_count(alert_service, spot_ages)
        spot_checks = {
            "alert_spot_symbols_watched": len(spot_ages),
            "alert_spot_degraded_symbols": len(spot_degraded),   # informational: one lost Spot symbol never turns /ready red
            "alert_spot_silent_symbols": silent,                  # informational: Spot triggers with no recent tick
            "alert_spot_feed_blind": spot_blind,
            "alert_other_spot_cutover_held": other_spot_held,                  # service-wide per market, debounced
        }
        spot_red = spot_blind
    feed_blind = _alert_feed_blind(alert_service, symbol_ages, market=("Futures" if spot_enabled else None))
    monitoring_blind = feed_blind or spot_degradation is not None
    ai_service_status, ai_service_probe_age = _ai_service_status()
    startup_complete = bool(getattr(app.state, "ready", False)) and runtime_status == "ready"
    checks = {
        "startup_complete": startup_complete,
        "telegram": telegram_ready,
        "services": bool(services),
        "background_tasks": sorted(degraded_tasks) if degraded_tasks is not None else None,
        "alert_service_thread": alert_thread_alive,
        "alert_last_tick_age_seconds": (round(tick_age, 1) if tick_age is not None else None),
        # Feed provenance visibility, aggregate only (unauthenticated route):
        # the stream identity and COUNTS — symbol names identify private
        # positions and stay on the authenticated diagnostics route.
        # Any-symbol tick age alone never proves a subscribed symbol is live,
        # and any degraded symbol must go red.
        "alert_stream": ("binance-um-futures-aggtrade+binance-spot-aggtrade" if spot_enabled else "binance-um-futures-aggtrade"),
        "alert_symbols_watched": len(symbol_ages),
        "alert_degraded_symbols": len(degraded_symbols),
        "alert_feed_blind": monitoring_blind,
        "alert_scalar_spot_feed_enabled": spot_enabled,
        "alert_scalar_spot_triggers_without_feed": spot_without_feed,
        "alert_other_spot_triggers_without_feed": other_spot_without_feed,
        "alert_scalar_spot_degradation": spot_degradation,
        "alert_scalar_spot_reconciliation_held": spot_held,
        **spot_checks,
        # Informational (does not turn /ready red): receipts older than 10 min with no verdict. Counts only.
        "historical_stuck_receipts": _stuck_receipt_count() if startup_complete else None,
        "historical_ai_left_receipts": _STUCK_CACHE.get("left") if startup_complete else None,
        # Informational: single-fire trade events recorded twice for one trade in 7 days (0 = healthy). Counts only.
        "duplicate_trade_events_7d": _STUCK_CACHE.get("dup_events") if startup_complete else None,
        # Informational (F-44): recommendations still shadow (unmonitored) 15+ minutes after creation (0 = healthy). Counts only.
        "stuck_shadow_recommendations": _STUCK_CACHE.get("shadow_stuck") if startup_complete else None,
        # Informational: plan-meter lock waits that timed out and failed open since process start (0 = healthy; always 0
        # while PLAN_LIMITS_ENFORCED is false). Count only.
        "plan_meter_lock_timeouts": _plan_meter_lock_timeouts(),
        # PTB persistence backend actually selected at startup: a
        # coarse enum ("redis"/"postgresql"), None before startup
        # selects one. No URL/host/credential is ever disclosed.
        "ptb_persistence_backend": (
            getattr(app.state, "ptb_persistence_backend", None)
            if getattr(app.state, "ptb_persistence_backend", None)
            in ("redis", "postgresql") else None),
        # CG-A09: coarse ai-service health enum + probe age. No URL/host/error.
        "ai_service_status": ai_service_status,
        "ai_service_probe_age_seconds": ai_service_probe_age,
    }
    native_spot = services.get('native_spot_evidence_owner') if services else None
    if native_spot is not None:
        checks.update(native_spot.diagnostics())
        checks['native_spot_sequence_armed'] = bool(getattr(native_spot, '_on_verified_page', None))
    # Build identity (unauthenticated-safe): the git commit Railway injected at build time, so the serving
    # build is provable from the outside instead of inferred from deploy states. None when not running on Railway.
    # Validated fingerprint or a named missing/invalid state (4.4); the raw
    # value is never echoed when invalid.
    identity = declared_build_identity()
    # Fixed names of the gating checks that failed, in a stable order.
    # Names only -- never a value, count, symbol, or task name -- so the
    # public 503 can name its sub-reason (2026-12-28: /ready sat at 503
    # for hours with no named cause and no log line) without disclosing
    # the internal detail that stays behind /internal/ready. Computed
    # from the source variables, not the merged checks values, so feed
    # blindness and Spot degradation are named apart. Informational
    # checks (stuck receipts, duplicate events, ...) never appear here:
    # they do not gate readiness.
    failed_checks = []
    if not startup_complete:
        failed_checks.append("startup_complete")
    if not telegram_ready:
        failed_checks.append("telegram")
    if not services:
        failed_checks.append("services")
    if degraded_tasks is None or degraded_tasks:
        failed_checks.append("background_tasks")
    if not alert_thread_alive:
        failed_checks.append("alert_service_thread")
    if degraded_symbols:
        failed_checks.append("alert_degraded_symbols")
    if feed_blind:
        failed_checks.append("alert_feed_blind")
    if spot_degradation is not None:
        failed_checks.append("alert_scalar_spot_degradation")
    if spot_red:
        failed_checks.append("alert_spot_feed_blind")
    if ai_service_status == "degraded":
        failed_checks.append("ai_service_status")
    ready = not failed_checks
    # Blueprint 3.5: publish live degradation to the resource governor so
    # deferrable simulation/audit lanes pause while live proof is held.
    try:
        from capitalguard.application.services.resource_priority import (
            governor as _resource_governor)
        # Spot degradation/blindness are split out of the Futures
        # variables above for the per-market view; they are still
        # live-path degradation and must pause deferrable lanes too.
        _live_degraded_reason = (
            "alert_degraded_symbols" if degraded_symbols else
            "alert_spot_degraded_symbols" if spot_degraded else
            "alert_spot_feed_blind" if spot_blind else
            "alert_scalar_spot_degradation" if spot_degradation is not None else
            "alert_feed_blind" if monitoring_blind else None)
        _resource_governor.set_live_degraded(
            _live_degraded_reason is not None,
            reason=_live_degraded_reason)
    except Exception as _exc:
        _log_swallowed(log, "main:resource_governor", _exc, level=logging.WARNING)
    detail = {"status": "ok" if ready else "not_ready", "runtime_status": runtime_status,
              **identity, "checks": checks, "failed_checks": failed_checks}
    return ready, detail


# Last failed-check set a /ready request logged, so a steady 503 logs
# once per transition / reason change instead of once per probe.
_READY_LOG_LOCK = threading.Lock()
_READY_LAST_LOGGED_FAILED: tuple = ()


def _log_readiness_transition(failed_checks) -> None:
    """One warning when /ready enters not_ready or its reason set
    changes; silent while the same set repeats, and re-armed by a
    ready reading so the next failure logs again. Names only."""
    global _READY_LAST_LOGGED_FAILED
    current = tuple(failed_checks)
    with _READY_LOG_LOCK:
        if current == _READY_LAST_LOGGED_FAILED:
            return
        _READY_LAST_LOGGED_FAILED = current
    if current:
        log.warning("Readiness not_ready: failed_checks=%s", ",".join(current))


@app.get("/ready", status_code=200, tags=["System"])
def readiness_check():
    """Public readiness summary only: status + serving build identity.

    Internal check values (counts, symbols, task names, ages) are not
    disclosed here; they live on /internal/ready behind the diagnostics
    guard. The one addition on 503 is failed_checks: the fixed names of
    the gating checks that failed, so the sub-reason is named without
    any value behind it. The 200 body is unchanged. detail.build_commit
    is preserved on 503 for the guarded-deploy reader
    (rollback_redeploy.active_build_commit).
    """
    ready, detail = _readiness_detail()
    # CG-A09: the coarse ai-service enum is announced publicly so a degraded
    # reader is never silent; nothing else about it is disclosed.
    summary = {"status": detail["status"],
               "ai_service": detail["checks"]["ai_service_status"],
               # Coarse backend enum only: proves which PTB store is
               # live after the Redis->PostgreSQL transition without
               # disclosing any connection detail.
               "ptb_persistence_backend":
                   detail["checks"]["ptb_persistence_backend"],
               "build_commit": detail["build_commit"],
               "build_commit_state": detail["build_commit_state"]}
    _log_readiness_transition(detail["failed_checks"])
    if not ready:
        summary["failed_checks"] = detail["failed_checks"]
        raise HTTPException(status_code=503, detail=summary)
    return summary

_SEEN_UPDATES: "OrderedDict[int, float]" = OrderedDict()
_SEEN_MAX = 2000
_SEEN_TTL = 3600.0


def _already_seen(update_id) -> bool:
    """True for a Telegram redelivery of an update already taken (marked on entry, so a retry that arrives while the
    first request is still running is dropped too). In-memory: bounded, one hour."""
    if not isinstance(update_id, int):
        return False
    now = time.monotonic()
    while _SEEN_UPDATES and (len(_SEEN_UPDATES) > _SEEN_MAX or now - next(iter(_SEEN_UPDATES.values())) > _SEEN_TTL):
        _SEEN_UPDATES.popitem(last=False)
    if update_id in _SEEN_UPDATES:
        return True
    _SEEN_UPDATES[update_id] = now
    return False


def _update_diag(data) -> tuple:
    """(update kind, callback-data prefix) for the webhook log. Only the kind and the first two ':' segments of a
    callback's data (at most 24 chars); never message text, ids or tokens."""
    if not isinstance(data, dict):
        return "invalid", ""
    cq = data.get("callback_query")
    if isinstance(cq, dict):
        raw = str(cq.get("data") or "")
        return "callback_query", ":".join(raw.split(":")[:2])[:24]
    for k in ("message", "edited_message", "channel_post", "edited_channel_post", "my_chat_member"):
        if k in data:
            return k, ""
    return "other", ""


@app.post("/webhook/telegram")
async def telegram_webhook(
    request: Request,
    telegram_secret_token: str | None = Header(
        default=None,
        alias="X-Telegram-Bot-Api-Secret-Token",
    ),
):
    configured_secret = settings.TELEGRAM_WEBHOOK_SECRET
    if not configured_secret:
        log.error("Telegram webhook received while TELEGRAM_WEBHOOK_SECRET is not configured.")
        raise HTTPException(status_code=503, detail="Telegram webhook authentication is not configured")
    if not telegram_secret_token or not hmac.compare_digest(telegram_secret_token, configured_secret):
        raise HTTPException(status_code=403, detail="Telegram webhook authentication rejected")
    ptb_app = request.app.state.ptb_app
    if ptb_app:
        try:
            data = await request.json()
            _kind, _prefix = _update_diag(data)
            if _already_seen(data.get("update_id")):
                log.info("webhook: update kind=%s data_prefix=%s duplicate_skipped=True", _kind, _prefix)
                return {"status": "ok"}
            if _prefix:
                log.info("webhook: update kind=%s data_prefix=%s duplicate_skipped=False", _kind, _prefix)
            update = Update.de_json(data, ptb_app.bot)
            with track_private_events_dispatch(update):
                await ptb_app.process_update(update)
        except Exception as _e:
            log.error("Error processing Telegram update in webhook. (%s) kind=%s data_prefix=%s", type(_e).__name__, locals().get("_kind"), locals().get("_prefix"))
    return {"status": "ok"}

@app.get("/")
def root():
    return {"message": f"🚀 CapitalGuard API v{app.version} is running", **declared_build_identity()}

@app.get("/health", status_code=200, tags=["System"])
def health_check():
    """Readiness endpoint: never reports healthy before startup is complete."""
    from fastapi import HTTPException

    if not app.state.ready or not app.state.ptb_app or not app.state.services:
        raise HTTPException(status_code=503, detail={
            "status": "not_ready", "detail": "Service is not ready",
            **declared_build_identity()})
    return {"status": "ok", **declared_build_identity()}

# ✅ WEBAPP SUPPORT: Include WebApp router
app.include_router(auth_router.router)
app.include_router(webapp_router.router)
app.include_router(channel_audit_router.router)
app.include_router(public_evidence.router)
from capitalguard.interfaces.api.routers import preview_values as preview_values_router
app.include_router(preview_values_router.router)
app.include_router(v1_router.router)
app.include_router(metrics_router)
from capitalguard.interfaces.api.routers import diagnostics as diagnostics_router  # noqa: E402
app.include_router(diagnostics_router.router)


@app.get("/internal/ready", tags=["internal"],
         dependencies=[Depends(diagnostics_router.require_alert_diag_access)])
def readiness_detail_internal():
    """Full readiness detail for in-container diagnostics callers only
    (loopback peer + ALERT_DIAG_KEY bearer, same guard as alert diagnostics)."""
    ready, detail = _readiness_detail()
    if not ready:
        raise HTTPException(status_code=503, detail=detail)
    return detail
app.include_router(tradingview_router)

@app.get("/dash")
async def serve_dashboard():
    return FileResponse("src/capitalguard/interfaces/api/static/signal_dashboard.html", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

@app.get("/new")
async def serve_creator():
    # Keep the existing no-redirect Web proxy and armed paper panel working.
    # The ordinary creation flow has exactly one renderer on the Web origin.
    origin = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL)
    content = Path(__file__).with_name('static').joinpath('creator_launch.html').read_text(encoding='utf-8')
    link = (f'<a href="{html.escape(origin, quote=True)}/analyst/workspace">فتح نموذج إنشاء التوصية</a>'
            if origin else '<p>نموذج إنشاء التوصية غير متاح الآن.</p>')
    return HTMLResponse(content.replace('<!-- CANONICAL_CREATOR_LINK -->', link), headers={
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
        'Content-Security-Policy': "default-src 'none'; script-src 'self' https://telegram.org; connect-src 'self'; base-uri 'none'; form-action 'none'",
    })


@app.get("/preview/values", include_in_schema=False)
async def serve_preview_values():
    return FileResponse("src/capitalguard/interfaces/api/static/preview_values.html", headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'",
    })


@app.get("/portfolio")
async def serve_portfolio():
    return FileResponse("src/capitalguard/interfaces/api/static/my_portfolio.html", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/api/main.py ---
