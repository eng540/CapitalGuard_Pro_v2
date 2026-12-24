from collections import OrderedDict
#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/api/main.py ---
# File: src/capitalguard/interfaces/api/main.py
# Version: v27.2 - Webapp Portfolio Shortcut & Auto-Backup
# ✅ THE FIX: Added Auto-Backup loop to FastAPI startup event for production.

import logging
import asyncio
import os
from capitalguard.infrastructure.market.market_venue import spot_feed_enabled
import re
import html
import json
from decimal import Decimal
from pathlib import Path
import hmac
import time
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed
from capitalguard.infrastructure.observability.build_identity import declared_build_identity
import traceback
import uuid
from time import perf_counter
from typing import List, Dict, Any, Optional, Tuple

import redis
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

# ✅ NEW: Import auto_backup_loop for background execution in production
from capitalguard.infrastructure.db.backup_service import auto_backup_loop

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


class _PersistenceCodec:
    """JSON codec for PTB persistence data; deliberately rejects unknown types."""

    @staticmethod
    def encode(value):
        if isinstance(value, dict):
            return {
                "__type__": "dict",
                "items": [[_PersistenceCodec.encode(k), _PersistenceCodec.encode(v)] for k, v in value.items()],
            }
        if isinstance(value, tuple):
            return {"__type__": "tuple", "items": [_PersistenceCodec.encode(v) for v in value]}
        if isinstance(value, set):
            return {"__type__": "set", "items": [_PersistenceCodec.encode(v) for v in value]}
        if isinstance(value, list):
            return [_PersistenceCodec.encode(v) for v in value]
        if isinstance(value, Decimal):
            return {"__type__": "decimal", "value": str(value)}
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise TypeError(f"Unsupported persistence type: {type(value).__name__}")

    @staticmethod
    def decode(value):
        if isinstance(value, list):
            return [_PersistenceCodec.decode(v) for v in value]
        if not isinstance(value, dict):
            return value
        marker = value.get("__type__")
        if marker == "dict":
            return {
                _PersistenceCodec.decode(k): _PersistenceCodec.decode(v)
                for k, v in value.get("items", [])
            }
        if marker == "tuple":
            return tuple(_PersistenceCodec.decode(v) for v in value.get("items", []))
        if marker == "set":
            return set(_PersistenceCodec.decode(v) for v in value.get("items", []))
        if marker == "decimal":
            if "value" not in value:
                raise ValueError("Decimal persistence payload has no value")
            return Decimal(value["value"])
        raise ValueError("Unknown persistence payload type")


def _dump_persistence(value) -> bytes:
    return json.dumps(_PersistenceCodec.encode(value), separators=(",", ":")).encode("utf-8")


def _load_persistence(data: bytes):
    return _PersistenceCodec.decode(json.loads(data.decode("utf-8")))


# --- Redis Persistence Implementation (Complete & Correct) ---

class RedisPersistence(BasePersistence):
    """A complete and PTB v21+ compatible persistence class that stores bot data in Redis."""

    def __init__(self, redis_client: redis.Redis):
        super().__init__()
        self.redis_client = redis_client
        # v2 namespace prevents accidentally decoding legacy pickle payloads.
        prefix = "ptb:v2:"
        self.user_data_key = f"{prefix}user_data"
        self.chat_data_key = f"{prefix}chat_data"
        self.bot_data_key = f"{prefix}bot_data"
        self.callback_data_key = f"{prefix}callback_data"
        self.conversations_key = f"{prefix}conversations"

    async def get_bot_data(self) -> Dict[str, Any]:
        data = self.redis_client.get(self.bot_data_key)
        return _load_persistence(data) if data else {}

    async def update_bot_data(self, data: Dict[str, Any]) -> None:
        self.redis_client.set(self.bot_data_key, _dump_persistence(data))

    async def get_chat_data(self) -> Dict[int, Dict[str, Any]]:
        data = self.redis_client.hgetall(self.chat_data_key)
        return {int(k): _load_persistence(v) for k, v in data.items()}

    async def update_chat_data(self, chat_id: int, data: Dict[str, Any]) -> None:
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self.redis_client.hdel(self.chat_data_key, str(chat_id))
            return  # PTB marks even read-only first contacts; do not leave an ID-only entry.
        self.redis_client.hset(self.chat_data_key, str(chat_id), _dump_persistence(data))

    async def get_user_data(self) -> Dict[int, Dict[str, Any]]:
        data = self.redis_client.hgetall(self.user_data_key)
        return {int(k): _load_persistence(v) for k, v in data.items()}

    async def update_user_data(self, user_id: int, data: Dict[str, Any]) -> None:
        from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
        snapshot = dict(data)
        if (snapshot.get(PREVIEW_KEY) or {}).get("form_actor"):
            snapshot.pop(PREVIEW_KEY)  # An in-flight private card has one owning bot process.
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self.redis_client.hdel(self.user_data_key, str(user_id))
            return  # Same for a PTB user key created only to handle a notice.
        self.redis_client.hset(self.user_data_key, str(user_id), _dump_persistence(snapshot))

    async def get_conversations(self, name: str) -> Dict:
        data = self.redis_client.hget(self.conversations_key, name)
        return _load_persistence(data) if data else {}

    async def update_conversation(self, name: str, key: Tuple[int, ...], new_state: Optional[object]) -> None:
        conversations = await self.get_conversations(name)
        if new_state is None:
            conversations.pop(key, None)
        else:
            conversations[key] = new_state
        self.redis_client.hset(self.conversations_key, name, _dump_persistence(conversations))

    async def drop_chat_data(self, chat_id: int) -> None:
        self.redis_client.hdel(self.chat_data_key, str(chat_id))

    async def drop_user_data(self, user_id: int) -> None:
        self.redis_client.hdel(self.user_data_key, str(user_id))

    async def get_callback_data(self) -> Optional[Any]:
        data = self.redis_client.get(self.callback_data_key)
        return _load_persistence(data) if data else None

    async def update_callback_data(self, data: Any) -> None:
        if data:
            self.redis_client.set(self.callback_data_key, _dump_persistence(data))
        else:
            self.redis_client.delete(self.callback_data_key)

    async def refresh_bot_data(self, bot_data: Dict) -> None:
        data = await self.get_bot_data()
        bot_data.update(data)

    async def refresh_chat_data(self, chat_id: int, chat_data: Dict) -> None:
        data = self.redis_client.hget(self.chat_data_key, str(chat_id))
        if data:
            chat_data.update(_load_persistence(data))

    async def refresh_user_data(self, user_id: int, user_data: Dict) -> None:
        data = self.redis_client.hget(self.user_data_key, str(user_id))
        if data:
            from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
            loaded = _load_persistence(data)
            if (user_data.get(PREVIEW_KEY) or {}).get("form_actor") or (loaded.get(PREVIEW_KEY) or {}).get("form_actor"):
                loaded.pop(PREVIEW_KEY, None)
            user_data.update(loaded)

    async def flush(self) -> None:
        pass

    async def clear_conversations(self) -> None:
        self.redis_client.delete(self.conversations_key)


class MemoryPersistence(BasePersistence):
    """In-process PTB persistence with the same semantics as RedisPersistence.

    Degraded mode only (2026-12-24: external Redis stopped and Core
    refused to start). Same codec round-trip (types preserved, stored
    state isolated from caller mutation), same privacy empty-data rule,
    same preview form_actor exclusion. State is lost on process restart;
    that loss is announced via /ready redis=degraded, never silent.
    Conversations were already cleared at every startup even with Redis.
    """

    def __init__(self):
        super().__init__()
        self._user_data: Dict[int, Dict[str, Any]] = {}
        self._chat_data: Dict[int, Dict[str, Any]] = {}
        self._bot_data: Dict[str, Any] = {}
        self._callback_data: Optional[Any] = None
        self._conversations: Dict[str, Dict] = {}

    @staticmethod
    def _copy(value):
        return _load_persistence(_dump_persistence(value))

    async def get_bot_data(self) -> Dict[str, Any]:
        return self._copy(self._bot_data)

    async def update_bot_data(self, data: Dict[str, Any]) -> None:
        self._bot_data = self._copy(data)

    async def get_chat_data(self) -> Dict[int, Dict[str, Any]]:
        return self._copy(self._chat_data)

    async def update_chat_data(self, chat_id: int, data: Dict[str, Any]) -> None:
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self._chat_data.pop(chat_id, None)
            return
        self._chat_data[chat_id] = self._copy(data)

    async def get_user_data(self) -> Dict[int, Dict[str, Any]]:
        return self._copy(self._user_data)

    async def update_user_data(self, user_id: int, data: Dict[str, Any]) -> None:
        from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
        snapshot = dict(data)
        if (snapshot.get(PREVIEW_KEY) or {}).get("form_actor"):
            snapshot.pop(PREVIEW_KEY)
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not data:
            self._user_data.pop(user_id, None)
            return
        self._user_data[user_id] = self._copy(snapshot)

    async def get_conversations(self, name: str) -> Dict:
        return self._copy(self._conversations.get(name, {}))

    async def update_conversation(self, name: str, key: Tuple[int, ...], new_state: Optional[object]) -> None:
        conversations = self._conversations.setdefault(name, {})
        if new_state is None:
            conversations.pop(key, None)
        else:
            conversations[key] = self._copy(new_state)

    async def drop_chat_data(self, chat_id: int) -> None:
        self._chat_data.pop(chat_id, None)

    async def drop_user_data(self, user_id: int) -> None:
        self._user_data.pop(user_id, None)

    async def get_callback_data(self) -> Optional[Any]:
        return self._copy(self._callback_data) if self._callback_data is not None else None

    async def update_callback_data(self, data: Any) -> None:
        self._callback_data = self._copy(data) if data else None

    async def refresh_bot_data(self, bot_data: Dict) -> None:
        bot_data.update(await self.get_bot_data())

    async def refresh_chat_data(self, chat_id: int, chat_data: Dict) -> None:
        if chat_id in self._chat_data:
            chat_data.update(self._copy(self._chat_data[chat_id]))

    async def refresh_user_data(self, user_id: int, user_data: Dict) -> None:
        if user_id in self._user_data:
            from capitalguard.interfaces.telegram.text_signal_handler import PREVIEW_KEY
            loaded = self._copy(self._user_data[user_id])
            if (user_data.get(PREVIEW_KEY) or {}).get("form_actor") or (loaded.get(PREVIEW_KEY) or {}).get("form_actor"):
                loaded.pop(PREVIEW_KEY, None)
            user_data.update(loaded)

    async def flush(self) -> None:
        pass

    async def clear_conversations(self) -> None:
        self._conversations.clear()


def _redis_client(redis_url: str):
    return redis.from_url(
        redis_url, decode_responses=False,
        socket_connect_timeout=2, socket_timeout=5,
    )


class ResilientPersistence(BasePersistence):
    """Redis PTB persistence with an announced in-memory degraded mode.

    Healthy Redis: byte-identical RedisPersistence behaviour. Redis
    missing/unreachable at startup, or dying mid-run: Core keeps serving
    on MemoryPersistence, status is "degraded" (named on /ready, which
    goes red; /health stays up so Railway does not restart-loop), and a
    periodic probe reconnects automatically without a restart. On
    reconnect, in-memory entries merge into Redis (memory wins per key,
    other Redis keys preserved) before the backend swaps back. Data
    that lived only in the unreachable Redis is not claimed recovered:
    user/chat/bot/callback state starts empty in degraded mode.
    """

    RECONNECT_INTERVAL_SECONDS = 30.0

    def __init__(self, redis_url: Optional[str], backend):
        super().__init__()
        self._redis_url = redis_url
        self._backend = backend
        self.status = "ok" if isinstance(backend, RedisPersistence) else "degraded"

    @property
    def backend_name(self) -> str:
        return "redis" if isinstance(self._backend, RedisPersistence) else "memory"

    def _degrade(self, exc: Exception) -> None:
        log.critical(
            "REDIS DEGRADED: persistence backend failed (%s); serving on "
            "in-memory persistence. PTB state will not survive a restart "
            "until Redis returns.", type(exc).__name__,
        )
        self._backend = MemoryPersistence()
        self.status = "degraded"

    async def _call(self, method: str, *args):
        try:
            return await getattr(self._backend, method)(*args)
        except Exception as exc:
            if not isinstance(self._backend, RedisPersistence):
                raise
            if not isinstance(exc, (redis.RedisError, OSError)):
                raise
            self._degrade(exc)
            return await getattr(self._backend, method)(*args)

    async def get_bot_data(self): return await self._call("get_bot_data")
    async def update_bot_data(self, data): return await self._call("update_bot_data", data)
    async def get_chat_data(self): return await self._call("get_chat_data")
    async def update_chat_data(self, chat_id, data): return await self._call("update_chat_data", chat_id, data)
    async def get_user_data(self): return await self._call("get_user_data")
    async def update_user_data(self, user_id, data): return await self._call("update_user_data", user_id, data)
    async def get_conversations(self, name): return await self._call("get_conversations", name)
    async def update_conversation(self, name, key, new_state): return await self._call("update_conversation", name, key, new_state)
    async def drop_chat_data(self, chat_id): return await self._call("drop_chat_data", chat_id)
    async def drop_user_data(self, user_id): return await self._call("drop_user_data", user_id)
    async def get_callback_data(self): return await self._call("get_callback_data")
    async def update_callback_data(self, data): return await self._call("update_callback_data", data)
    async def refresh_bot_data(self, bot_data): return await self._call("refresh_bot_data", bot_data)
    async def refresh_chat_data(self, chat_id, chat_data): return await self._call("refresh_chat_data", chat_id, chat_data)
    async def refresh_user_data(self, user_id, user_data): return await self._call("refresh_user_data", user_id, user_data)
    async def flush(self): return await self._call("flush")
    async def clear_conversations(self): return await self._call("clear_conversations")

    def _try_reconnect(self) -> bool:
        """One bounded reconnect attempt; merges memory into Redis on success.

        Runs on the event loop so no PTB update can interleave with the
        merge/swap; bounded by the client timeouts and small state.
        """
        if self.status == "ok" or not self._redis_url:
            return self.status == "ok"
        try:
            client = _redis_client(self._redis_url)
            client.ping()
            redis_backend = RedisPersistence(redis_client=client)
            memory = self._backend
            for user_id, data in memory._user_data.items():
                client.hset(redis_backend.user_data_key, str(user_id), _dump_persistence(data))
            for chat_id, data in memory._chat_data.items():
                client.hset(redis_backend.chat_data_key, str(chat_id), _dump_persistence(data))
            if memory._bot_data:
                client.set(redis_backend.bot_data_key, _dump_persistence(memory._bot_data))
            if memory._callback_data:
                client.set(redis_backend.callback_data_key, _dump_persistence(memory._callback_data))
            for name, conversations in memory._conversations.items():
                if not conversations:
                    continue
                existing = client.hget(redis_backend.conversations_key, name)
                merged = _load_persistence(existing) if existing else {}
                merged.update(conversations)
                client.hset(redis_backend.conversations_key, name, _dump_persistence(merged))
        except Exception as exc:
            log.warning("REDIS DEGRADED: reconnect attempt failed (%s); still in-memory.", type(exc).__name__)
            return False
        self._backend = redis_backend
        self.status = "ok"
        log.info("Redis recovered: PTB persistence back on Redis, in-memory state merged.")
        return True

    async def reconnect_loop(self) -> None:
        while True:
            await asyncio.sleep(self.RECONNECT_INTERVAL_SECONDS)
            if self.status != "ok":
                self._try_reconnect()


def build_startup_persistence() -> ResilientPersistence:
    """Redis when it answers a bounded ping; announced degraded memory otherwise."""
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        log.critical(
            "REDIS DEGRADED: REDIS_URL is not set; serving on in-memory "
            "persistence. PTB state will not survive a restart."
        )
        return ResilientPersistence(None, MemoryPersistence())
    try:
        client = _redis_client(redis_url)
        client.ping()
    except Exception as exc:
        log.critical(
            "REDIS DEGRADED: Redis did not answer at startup (%s); serving "
            "on in-memory persistence. PTB state will not survive a restart "
            "until Redis returns; reconnect is retried automatically.",
            type(exc).__name__,
        )
        return ResilientPersistence(redis_url, MemoryPersistence())
    log.info("✅ Connected to Redis for persistence.")
    return ResilientPersistence(redis_url, RedisPersistence(redis_client=client))


# --- FastAPI Application ---

app = FastAPI(title="CapitalGuard Pro API", version="27.2-webapp") # ✅ Version Bump
app.state.ptb_app = None
app.state.services = None
app.state.background_tasks: set[asyncio.Task] = set()
app.state.degraded_tasks: set[str] = set()
app.state.ready = False
app.state.runtime_status = "starting"
app.state.redis_persistence = None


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


async def _start_market_observers(alert_service, native_spot):
    if native_spot is not None:
        _register_background_task(asyncio.create_task(native_spot.run(), name='native-spot-evidence'))

    def build_initial_alert_index():
        # The AlertService loop and its locks do not exist until start().
        # Do the initial blocking database read off the API/capture loop too.
        return asyncio.run(alert_service.build_triggers_index())

    await asyncio.to_thread(build_initial_alert_index)
    alert_service.start()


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

    # Redis is the PTB persistence backend while it answers; when it
    # does not, Core serves in announced degraded mode (in-memory
    # persistence, /ready red naming redis=degraded, automatic
    # reconnect) instead of refusing to start (2026-12-24 outage).
    persistence = build_startup_persistence()
    app.state.redis_persistence = persistence
    _register_background_task(asyncio.create_task(
        persistence.reconnect_loop(), name="redis-reconnect"))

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
        raise RuntimeError(_owner_controls.SCHEMA_INCOMPATIBLE_MESSAGE) from _compat_exc
    log.info("Version/schema compatibility verified.")

    # CRITICAL FIX: Correctly clear all persisted conversation states.
    log.warning("Clearing all persisted conversation states to ensure a clean start...")
    await persistence.clear_conversations()
    log.info("All conversation states have been cleared from persistence.")

    ptb_app = bootstrap_app(persistence=persistence)
    if not ptb_app:
        raise RuntimeError("Could not create Telegram Application; refusing to start.")

    app.state.ptb_app = ptb_app
    await ptb_app.initialize()
    log.info("Telegram app initialized and persistence data loaded (backend=%s).", persistence.backend_name)

    app.state.services = build_services(ptb_app=ptb_app)
    ptb_app.bot_data["services"] = app.state.services
    register_all_handlers(ptb_app)
    ptb_app.add_error_handler(error_handler)

    # --- ✅ GEO-BLOCK FIX: Populate symbol cache *before* starting alert service ---
    market_data_service: MarketDataService = app.state.services.get("market_data_service")
    if market_data_service:
        log.info("Populating symbol cache (MarketDataService)...")
        await market_data_service.refresh_symbols_cache()
        log.info("Symbol cache population complete.")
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
    await _start_market_observers(alert_service, app.state.services.get('native_spot_evidence_owner'))
    log.info("AlertService background tasks started.")

    publication_outbox = app.state.services.get("publication_outbox_service")
    if publication_outbox:
        await publication_outbox.start()
        log.info("PublicationOutbox worker started.")

    # Start recurring work only after all critical dependencies are ready.
    backup_task = asyncio.create_task(auto_backup_loop(), name="auto-backup")
    _register_background_task(backup_task)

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

    app.state.ready = True
    app.state.runtime_status = "ready"
    log.info("🚀 Application startup sequence complete.")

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
    if alert_service:
        alert_service.stop()
        log.info("AlertService stopped.")
    publication_outbox = app.state.services.get("publication_outbox_service") if app.state.services else None
    if publication_outbox:
        await publication_outbox.stop()
        log.info("PublicationOutbox worker stopped.")
    if app.state.ptb_app:
        await app.state.ptb_app.stop()
        await app.state.ptb_app.shutdown()
        log.info("Telegram app shut down.")
    app.state.runtime_status = "stopped"
    log.info("🔌 Application shutdown complete.")

@app.get("/live", status_code=200, tags=["System"])
def liveness_check():
    """Process liveness: independent from external dependencies and startup readiness."""
    return {"status": "ok", "runtime_status": app.state.runtime_status}



STUCK_RECEIPT_AFTER_SECONDS = 600
STUCK_RECEIPT_MAX_AGE_SECONDS = 86400
STUCK_RECEIPT_CACHE_SECONDS = 60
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
        response = httpx.get(url, timeout=AI_SERVICE_PROBE_TIMEOUT_SECONDS)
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
    from sqlalchemy import select

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=STUCK_RECEIPT_AFTER_SECONDS)
    oldest = (now or datetime.now(timezone.utc)) - timedelta(seconds=STUCK_RECEIPT_MAX_AGE_SECONDS)
    rows = session.execute(
        select(R.metadata_json).where(R.validation_status == "STAGED", R.created_at < cutoff, R.created_at > oldest).limit(500)
    ).all()
    return sum(1 for (meta,) in rows if isinstance(meta, dict) and meta.get("intake_mode") == "DIRECT_AUTO" and "ai_routing" not in meta and not (meta.get("ai_retry") or {}).get("notified"))


def _count_left_receipts(session, now=None) -> int:
    """Auto-intake receipts the deferred AI re-read gave up on (marked LEFT after 24h, or FAIL after the last try, each with its one final note) in the last 7 days. Counts only."""
    from datetime import datetime, timedelta, timezone
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt as R
    from sqlalchemy import select

    since = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    rows = session.execute(select(R.metadata_json).where(R.validation_status == "STAGED", R.created_at > since).limit(1000)).all()
    return sum(1 for (meta,) in rows if isinstance(meta, dict) and (meta.get("ai_retry") or {}).get("notified") in ("LEFT", "FAIL"))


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
_BLIND_FIRST_SEEN: list = [None]
_BLIND_FIRST_SEEN_SPOT: list = [None]


def _alert_feed_blind(alert_service, symbol_ages: dict, market: Optional[str] = None, state: Optional[list] = None) -> bool:
    """True when the index holds active triggers but no symbol has produced a tick, after the startup grace
    (counted from the alert service start when known) AND the condition has held for FEED_BLIND_CONFIRM_SECONDS across
    calls. A feed that silently watches nothing must turn /ready red (it did once: 0 symbols for 13 minutes).
    Known limit: triggers only on very thin symbols with no trade for that long can read blind; a quiet market is
    debounced, not excluded. Service-wide only; never per symbol."""
    _st = _BLIND_FIRST_SEEN if state is None else state
    now = time.monotonic()
    if alert_service is None or symbol_ages:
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
    if _st[0] is None:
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
        # CG-A09: coarse ai-service health enum + probe age. No URL/host/error.
        "ai_service_status": ai_service_status,
        "ai_service_probe_age_seconds": ai_service_probe_age,
        # Redis persistence health: "ok" / "degraded" (in-memory, state
        # lost on restart) / "unknown" (startup has not built it yet).
        "redis_status": getattr(getattr(app.state, "redis_persistence", None), "status", "unknown"),
        "persistence_backend": getattr(getattr(app.state, "redis_persistence", None), "backend_name", "unknown"),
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
    ready = not (not startup_complete or not telegram_ready or not services or degraded_tasks is None
                 or degraded_tasks or not alert_thread_alive or degraded_symbols
                 or monitoring_blind or spot_red or ai_service_status == "degraded"
                 or checks["redis_status"] == "degraded")
    detail = {"status": "ok" if ready else "not_ready", "runtime_status": runtime_status,
              **identity, "checks": checks}
    return ready, detail


@app.get("/ready", status_code=200, tags=["System"])
def readiness_check():
    """Public readiness summary only: status + serving build identity.

    Internal checks (feed state, counts, degradation reasons) are not
    disclosed here; they live on /internal/ready behind the diagnostics
    guard. detail.build_commit is preserved on 503 for the guarded-deploy
    reader (rollback_redeploy.active_build_commit).
    """
    ready, detail = _readiness_detail()
    # CG-A09: the coarse ai-service enum is announced publicly so a degraded
    # reader is never silent; nothing else about it is disclosed.
    summary = {"status": detail["status"],
               "ai_service": detail["checks"]["ai_service_status"],
               "redis": detail["checks"]["redis_status"],
               "build_commit": detail["build_commit"],
               "build_commit_state": detail["build_commit_state"]}
    if not ready:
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
