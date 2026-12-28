# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
# File: src/capitalguard/infrastructure/price_cache.py
# A06-4: renamed from core_engine — this is the price cache (core_cache),
# not a strategy/execution engine; no behavior change.
# Version: v3.0.0-PER-LOOP-REDIS
#
# ✅ THE FIX (BUG-REDIS-LOOP):
#   "got Future <Future pending> attached to a different loop"
#
#   السبب:
#     redis.asyncio يُنشئ connection pool مرتبطاً بالـ event loop
#     الذي كان نشطاً عند إنشائه.
#     النظام يملك loop-ين:
#       Loop A: AlertService bg thread (يُنشئ Redis connection)
#       Loop B: FastAPI/uvicorn (يحاول استخدام نفس connection)
#     → خطأ "attached to a different loop"
#
#   الإصلاح:
#     بدلاً من connection واحد مشترك، نحتفظ بـ dict:
#       { loop_id → redis_client }
#     كل event loop يحصل على client منفصل خاص به.
#     _get_redis() يقرأ الـ loop الحالي ويُعيد client مناسب.
#
# ✅ محفوظ من v2.0:
#   - lazy REDIS_URL من env
#   - L1 memory cache
#   - CircuitBreaker
#   - AsyncPipeline
#
# Reviewed-by: Guardian Protocol v1 — 2026-03-15

import asyncio
import time
import logging
import json
import os
from typing import Any, Callable, Dict, Optional, TypeVar
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

try:
    import redis.asyncio as redis
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

T = TypeVar("T")
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────
class CacheStats:
    l1_hits: int = 0
    l2_hits: int = 0
    misses: int = 0


class AdvancedCacheSystem:
    """
    Hybrid Cache: L1 (memory per-process) + L2 (Redis per-loop).

    ✅ FIX v3.0: كل event loop يحصل على Redis client منفصل.
    يحل مشكلة "attached to a different loop" الناتجة عن وجود
    AlertService bg thread وFastAPI loop في نفس الوقت.
    """

    def __init__(self, redis_url: str = None):
        # L1: memory cache — مشترك بين كل الـ loops (بيانات غير async)
        self.l1_cache: Dict[str, Any] = {}
        self.l1_ttl: Dict[str, float] = {}

        # ✅ FIX v3.0: dict من loop_id → redis_client
        self._redis_url = redis_url
        self._redis_clients: Dict[int, Any] = {}   # { id(loop) → client }
        self._redis_url_resolved: Optional[str] = None
        self._url_resolved = False
        # After an L2 failure, skip Redis for a cooldown so a dead Redis
        # costs one bounded attempt per minute, not one per price read;
        # L1 memory keeps serving meanwhile.
        self._redis_down_until = 0.0

        self.stats = CacheStats()

    def _resolve_url(self) -> Optional[str]:
        """يقرأ REDIS_URL مرة واحدة ويُخزِّنه."""
        if not self._url_resolved:
            self._redis_url_resolved = self._redis_url or os.getenv("REDIS_URL")
            self._url_resolved = True
            if not self._redis_url_resolved:
                log.info("core_cache: No REDIS_URL — memory-only cache.")
        return self._redis_url_resolved

    def _get_redis(self) -> Optional[Any]:
        """
        ✅ FIX v3.0: يُعيد Redis client مرتبطاً بالـ event loop الحالي.
        كل loop يحصل على client منفصل → لا تعارض بين loops.
        """
        if not REDIS_AVAILABLE:
            return None
        if time.monotonic() < self._redis_down_until:
            return None

        url = self._resolve_url()
        if not url:
            return None

        # تحديد الـ loop الحالي
        try:
            loop = asyncio.get_running_loop()
            loop_id = id(loop)
        except RuntimeError:
            # لا يوجد loop نشط — لا يمكن استخدام Redis async
            return None

        # إذا كان لهذا الـ loop client موجود → أعِده
        if loop_id in self._redis_clients:
            return self._redis_clients[loop_id]

        # إنشاء client جديد لهذا الـ loop
        try:
            client = redis.from_url(url, decode_responses=False,
                                        socket_connect_timeout=2.0, socket_timeout=2.0)
            self._redis_clients[loop_id] = client
            log.info("core_cache: Redis client created for loop %s", loop_id)
            return client
        except Exception as e:
            log.warning("core_cache: Redis client creation failed (%s)", type(e).__name__)
            return None

    # ─────────────────────────────────────────────────────────────
    # Cache operations
    # ─────────────────────────────────────────────────────────────

    async def get(self, key: str) -> Any:
        # L1: memory
        if key in self.l1_cache:
            if time.time() < self.l1_ttl[key]:
                self.stats.l1_hits += 1
                return self.l1_cache[key]
            else:
                del self.l1_cache[key]
                self.l1_ttl.pop(key, None)

        # L2: Redis (loop-safe)
        r = self._get_redis()
        if r:
            try:
                data = await r.get(key)
                if data:
                    self.stats.l2_hits += 1
                    decoded = json.loads(data)
                    # populate L1
                    self._l1_store(key, decoded, 10)
                    return decoded
            except Exception as e:
                self._redis_down_until = time.monotonic() + 60.0
                log.warning("Redis get error (%s); L2 paused 60s, L1 serving.", type(e).__name__)

        self.stats.misses += 1
        return None

    _L1_MAX = 8192

    def _l1_store(self, key: str, value: Any, ttl: float) -> None:
        # Bounded L1: expired keys were only dropped when re-read, so
        # keys never asked again accumulated for the process life.
        now = time.time()
        self.l1_cache[key] = value
        self.l1_ttl[key] = now + ttl
        if len(self.l1_cache) > self._L1_MAX:
            for gone in [k for k, exp in self.l1_ttl.items() if exp <= now]:
                self.l1_cache.pop(gone, None)
                self.l1_ttl.pop(gone, None)
            while len(self.l1_cache) > self._L1_MAX:
                oldest = min(self.l1_ttl, key=self.l1_ttl.get)
                self.l1_cache.pop(oldest, None)
                self.l1_ttl.pop(oldest, None)

    async def set(self, key: str, value: Any, ttl: int = 60) -> None:
        # L1
        self._l1_store(key, value, ttl)
        # L2
        r = self._get_redis()
        if r:
            try:
                await r.setex(key, ttl, json.dumps(value, default=str))
            except Exception as e:
                self._redis_down_until = time.monotonic() + 60.0
                log.warning("Redis set error (%s); L2 paused 60s, L1 serving.", type(e).__name__)

    async def delete(self, key: str) -> None:
        self.l1_cache.pop(key, None)
        self.l1_ttl.pop(key, None)
        r = self._get_redis()
        if r:
            try:
                await r.delete(key)
            except Exception as _exc:
                self._redis_down_until = time.monotonic() + 60.0
                _log_swallowed(log, "price_cache:172", _exc, level=logging.WARNING)


# ─────────────────────────────────────────────────────────────────
class CircuitBreakerOpenError(Exception):
    pass


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        recovery_timeout: int = 30,
    ):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.state = "CLOSED"
        self.last_failure_time = 0

    async def execute(self, func: Callable, *args, **kwargs):
        if self.state == "OPEN":
            if time.time() - self.last_failure_time > self.recovery_timeout:
                self.state = "HALF_OPEN"
            else:
                raise CircuitBreakerOpenError(
                    f"Circuit {self.name} is OPEN."
                )
        try:
            if asyncio.iscoroutinefunction(func):
                result = await func(*args, **kwargs)
            else:
                result = await asyncio.to_thread(func, *args, **kwargs)
            if self.state == "HALF_OPEN":
                self.reset()
            return result
        except Exception as e:
            self._handle_failure()
            raise e

    def _handle_failure(self):
        self.failure_count += 1
        self.last_failure_time = time.time()
        if self.failure_count >= self.failure_threshold:
            self.state = "OPEN"
            log.critical(
                "Circuit %s OPENED after %d failures.",
                self.name, self.failure_count,
            )

    def reset(self):
        self.state = "CLOSED"
        self.failure_count = 0
        log.info("Circuit %s CLOSED (Recovered).", self.name)


# ─────────────────────────────────────────────────────────────────
class AsyncPipeline:
    @staticmethod
    async def execute_parallel(tasks: Dict[str, Callable]):
        keys = list(tasks.keys())
        coroutines = [
            func() if asyncio.iscoroutinefunction(func)
            else asyncio.to_thread(func)
            for func in tasks.values()
        ]
        results = await asyncio.gather(*coroutines, return_exceptions=True)
        output = {}
        for i, key in enumerate(keys):
            if isinstance(results[i], Exception):
                log.error("Pipeline Error in %s: %s", key, results[i])
                output[key] = None
            else:
                output[key] = results[i]
        return output


# ─────────────────────────────────────────────────────────────────
# Global singletons
# ─────────────────────────────────────────────────────────────────
# REDIS_URL يُقرأ من env تلقائياً عند أول استخدام.
# كل event loop يحصل على Redis client منفصل.
core_cache  = AdvancedCacheSystem()
cb_telegram = CircuitBreaker("telegram_api", failure_threshold=3)
cb_db       = CircuitBreaker("database",     failure_threshold=5)

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
