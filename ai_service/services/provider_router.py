"""Configuration-driven provider/model routing for the AI parsing service."""
from __future__ import annotations

import json
import logging
import os
import time
from urllib.parse import urlparse
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from services.parsing_utils import _build_openai_headers, redact_sensitive_text

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProviderRoute:
    provider: str
    model: str
    api_url: str
    api_key: str
    protocol: str = "openai"
    capabilities: frozenset[str] = frozenset({"text", "vision"})
    priority: int = 100
    name: str = ""
    extra_body: tuple = ()  # ((key, value), ...) merged into the request body, e.g. (('reasoning_effort', 'low'),)
    timeout: Optional[float] = None  # per-route request timeout (seconds); None = AI_ROUTE_TIMEOUT_SECONDS

    @property
    def route_name(self) -> str:
        return self.name or f"{self.provider}:{self.model}"

    def headers(self) -> Dict[str, str]:
        if self.protocol == "fal":
            return {"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"}
        return _build_openai_headers(self.api_key)


@dataclass
class _Circuit:
    failures: int = 0
    opened_until: float = 0.0


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


# Closed capability enum (stage 7): a request flag is validated, never a
# free string silently matching nothing at import or call time.
CAPABILITIES = frozenset({"text", "vision"})


def _require_capability(capability: str) -> str:
    if capability not in CAPABILITIES:
        raise ValueError(f"unknown provider capability: {capability!r}")
    return capability


class ProviderRouter:
    """Select enabled routes and temporarily isolate unhealthy providers."""

    def __init__(self, routes: Iterable[ProviderRoute], failure_threshold: int = 3, cooldown_seconds: float = 30.0):
        self.routes = tuple(sorted(routes, key=lambda route: (route.priority, route.provider, route.model)))
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_seconds = max(1.0, cooldown_seconds)
        try:
            self.permanent_cooldown_seconds = max(
                self.cooldown_seconds,
                float(os.getenv("AI_CIRCUIT_PERMANENT_COOLDOWN_SECONDS", "900")),
            )
        except ValueError:
            self.permanent_cooldown_seconds = max(self.cooldown_seconds, 900.0)
        self._circuits: Dict[str, _Circuit] = {}
        # Client-side throttling so we do not burn a free quota ourselves: after a 429 a route rests for a while
        # (the next route, possibly on another key or model, answers meanwhile), and an optional minimum gap between
        # two uses of the same route.
        self.rate_limit_cooldown_seconds = _env_float("AI_RATE_LIMIT_COOLDOWN_SECONDS", 45.0)
        self.min_interval_seconds = _env_float("AI_ROUTE_MIN_INTERVAL_SECONDS", 0.0)
        self._last_used: Dict[str, float] = {}
        self._resting: Dict[str, float] = {}
        # Routes resting on a LONG provider quota hint (e.g. a daily free
        # quota, retry_after of hours) are skipped entirely until the rest
        # ends: demoting them to last still burned one attempt per post.
        self._long_resting: Dict[str, float] = {}
        self._last_success: Dict[str, float] = {}
        self.long_rest_seconds = _env_float("AI_LONG_REST_SECONDS", 300.0)

    @classmethod
    def from_env(cls) -> "ProviderRouter":
        routes = _routes_from_json_env()
        if not routes and "AI_MODEL_ROUTES" not in os.environ and os.getenv("AI_LEGACY_ROUTES_ENABLED", "0") == "1":
            routes = _legacy_routes_from_env()
        try:
            threshold = int(os.getenv("AI_CIRCUIT_FAILURE_THRESHOLD", "3"))
        except ValueError:
            threshold = 3
        try:
            cooldown = float(os.getenv("AI_CIRCUIT_COOLDOWN_SECONDS", "30"))
        except ValueError:
            cooldown = 30.0
        return cls(routes, threshold, cooldown)

    def routes_for(self, capability: str) -> List[ProviderRoute]:
        _require_capability(capability)
        now = time.monotonic()
        selected: List[ProviderRoute] = []
        eligible: List[ProviderRoute] = []
        for route in self.routes:
            if capability not in route.capabilities:
                continue
            circuit = self._circuits.get(route.route_name)
            if circuit and circuit.opened_until > now:
                continue
            if self._long_resting.get(route.route_name, 0.0) > now:
                continue  # long quota rest: not sent to at all until it ends
            if circuit and circuit.opened_until:
                circuit.opened_until = 0.0
                circuit.failures = 0
            eligible.append(route)
            if self.min_interval_seconds and now - self._last_used.get(route.route_name, -1e9) < self.min_interval_seconds:
                continue
            selected.append(route)
        if not selected and eligible:
            # Every route was used too recently: never answer "unavailable" because of our own spacing. Use the one
            # that was used longest ago.
            selected = [min(eligible, key=lambda r: self._last_used.get(r.route_name, -1e9))]
        # Routes that just answered 429 go last: other keys and models answer first, and they are still tried if
        # nothing else works. sorted() is stable, so the priority order is kept inside each group.
        # Short-resting routes go last; among the rest, the most recently
        # successful route goes first (stable within equal keys).
        selected = sorted(selected, key=lambda r: (self._resting.get(r.route_name, 0.0) > now,
                                                   r.priority,
                                                   -self._last_success.get(r.route_name, 0.0)))
        for route in selected[:1]:
            self._last_used[route.route_name] = now
        return selected

    def record_success(self, route: ProviderRoute) -> None:
        self._circuits.pop(route.route_name, None)
        self._last_success[route.route_name] = time.monotonic()

    def resting_retry_after(self, capability: str) -> Optional[float]:
        """Seconds until the earliest long-resting/circuit-open route for the
        capability may be tried again, or None when nothing is resting."""
        _require_capability(capability)
        now = time.monotonic()
        waits = []
        for route in self.routes:
            if capability not in route.capabilities:
                continue
            until = max(self._long_resting.get(route.route_name, 0.0),
                        (self._circuits.get(route.route_name).opened_until
                         if self._circuits.get(route.route_name) else 0.0))
            if until > now:
                waits.append(until - now)
        return min(waits) if waits else None

    def record_failure(self, route: ProviderRoute, status: int, retry_after: Optional[float] = None) -> None:
        circuit = self._circuits.setdefault(route.route_name, _Circuit())
        circuit.failures += 1
        permanent_failure = status in {400, 401, 402, 403, 404, 422}
        if status == 429:
            # Not an open circuit (a 429 counts once, as before): the route is only demoted to last place for a while.
            # The provider's own retry hint (Retry-After / retryDelay) wins when it is longer than the fixed
            # cooldown, so a daily-quota exhaustion rests the route instead of re-hitting it every 45s.
            rest = self.rate_limit_cooldown_seconds
            if retry_after is not None:
                try:
                    rest = max(rest, min(float(retry_after), 86400.0))
                except (TypeError, ValueError):
                    log.warning("AI route retry hint unreadable route=%s", route.route_name)
            if rest > self.rate_limit_cooldown_seconds:
                log.info("AI route resting on provider retry hint route=%s rest_seconds=%s", route.route_name, int(rest))
            self._resting[route.route_name] = time.monotonic() + rest
            if rest >= self.long_rest_seconds:
                self._long_resting[route.route_name] = time.monotonic() + rest
        if permanent_failure or circuit.failures >= self.failure_threshold:
            cooldown = self.permanent_cooldown_seconds if permanent_failure else self.cooldown_seconds
            circuit.opened_until = time.monotonic() + cooldown
            log.warning(
                "AI route circuit opened route=%s status=%s cooldown_seconds=%s permanent=%s",
                route.route_name,
                status,
                cooldown,
                permanent_failure,
            )

    def capability_busy(self, capability: str) -> bool:
        """True only when at least one route serves the capability and EVERY such route is circuit-open
        or resting after a 429. Used by the chart-levels second pass so image reads never spend capacity
        while text extraction has none."""
        _require_capability(capability)
        now = time.monotonic()
        routes = [r for r in self.routes if capability in r.capabilities and r.api_key and r.api_url and r.model]
        if not routes:
            return False
        for route in routes:
            circuit = self._circuits.get(route.route_name)
            if circuit and circuit.opened_until > now:
                continue
            if self._resting.get(route.route_name, 0.0) > now:
                continue
            return False
        return True

    def public_status(self) -> List[Dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "provider": route.provider,
                "model": route.model,
                "capabilities": sorted(route.capabilities),
                "priority": route.priority,
                "enabled": bool(route.api_key and route.api_url and route.model),
                "circuit_open": bool(self._circuits.get(route.route_name) and self._circuits[route.route_name].opened_until > now),
            }
            for route in self.routes
        ]


def _routes_from_json_env() -> List[ProviderRoute]:
    raw = os.getenv("AI_MODEL_ROUTES", "").strip()
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError:
        log.error("AI_MODEL_ROUTES is not valid JSON; ignoring it.")
        return []
    if not isinstance(entries, list):
        log.error("AI_MODEL_ROUTES must be a JSON array; ignoring it.")
        return []

    routes: List[ProviderRoute] = []
    for index, entry in enumerate(entries[:20]):
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider", "")).strip().lower()
        model = str(entry.get("model", "")).strip()
        api_url = str(entry.get("api_url", "")).strip()
        key_env = str(entry.get("api_key_env", "")).strip()
        api_key = os.getenv(key_env, "") if key_env else ""
        protocol = str(entry.get("protocol", "openai")).strip().lower()
        capabilities = frozenset(
            value for value in (str(v).strip().lower() for v in entry.get("capabilities", ["text", "vision"]))
            if value in CAPABILITIES)
        try:
            priority = int(entry.get("priority", index * 10 + 10))
        except (TypeError, ValueError):
            priority = index * 10 + 10
        extra_body = _safe_extra_body(entry.get("extra_body"))
        timeout = _safe_route_timeout(entry.get("timeout"))
        if provider and model and api_url and api_key and _is_allowed_route(provider, protocol, api_url):
            route = ProviderRoute(provider, model, api_url, api_key, protocol, capabilities, priority, str(entry.get("name", "")), extra_body, timeout)
            if any(existing.route_name == route.route_name for existing in routes):
                # Circuits are keyed by route_name; a duplicate would share health state with the first route.
                log.error("Ignoring AI route with duplicate route name at index=%s", index)
                continue
            routes.append(route)
        elif provider and api_url and not _is_allowed_route(provider, protocol, api_url):
            log.error("Ignoring disallowed AI route provider=%s url=%s", provider, redact_sensitive_text(api_url))
    return routes


_EXTRA_BODY_ALLOWED = {"reasoning_effort": {"none", "minimal", "low", "medium", "high"}}


def _safe_extra_body(value: Any) -> tuple:
    """Only whitelisted request fields with whitelisted values; anything else is dropped (config cannot inject
    arbitrary body fields such as model or messages)."""
    if not isinstance(value, dict):
        return ()
    return tuple(sorted((k, v) for k, v in value.items() if k in _EXTRA_BODY_ALLOWED and v in _EXTRA_BODY_ALLOWED[k]))


def _safe_route_timeout(value: Any) -> Optional[float]:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return max(2.0, min(seconds, 30.0))


def _is_allowed_route(provider: str, protocol: str, api_url: str) -> bool:
    host = (urlparse(api_url).hostname or "").lower()
    if protocol == "fal" or provider == "fal":
        return host == "fal.run" or host.endswith(".fal.run")
    if provider == "openrouter":
        return host == "openrouter.ai" or host.endswith(".openrouter.ai")
    if provider == "huggingface":
        return host == "router.huggingface.co" or host.endswith(".huggingface.co")
    if provider == "nvidia":
        # Exact host, https only, no userinfo (the bearer key travels in the request).
        # Trial terms: internal test/eval use only. Never raise: one bad entry must not drop other routes.
        try:
            parsed = urlparse(api_url)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and host == "integrate.api.nvidia.com"
            and port in (None, 443)
            and parsed.username is None
            and parsed.password is None
        )
    if provider == "google":
        # Gemini through Google's OpenAI-compatible endpoint: exact host and path, https only, no userinfo.
        try:
            parsed = urlparse(api_url)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and host == "generativelanguage.googleapis.com"
            and port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and parsed.path == "/v1beta/openai/chat/completions"
            and not parsed.query
            and not parsed.fragment
            and not parsed.params
            and protocol == "openai"
        )
    return os.getenv("AI_ALLOW_CUSTOM_PROVIDER_URLS", "0").lower() in {"1", "true", "yes"}


def _legacy_routes_from_env() -> List[ProviderRoute]:
    order = [value.strip().lower() for value in os.getenv("AI_PROVIDER_ORDER", "openrouter,huggingface,fal").split(",") if value.strip()]
    routes: List[ProviderRoute] = []
    for index, provider in enumerate(order):
        if provider == "openrouter":
            key = os.getenv("LLM_API_KEY", "")
            url = os.getenv("LLM_API_URL", "")
            model = os.getenv("LLM_MODEL", "")
            protocol = "openai"
        elif provider == "huggingface":
            key = os.getenv("HUGGINGFACE_TOKEN", "")
            url = os.getenv("HUGGINGFACE_API_URL", "https://router.huggingface.co/v1/chat/completions")
            model = os.getenv("HUGGINGFACE_MODEL", "")
            protocol = "openai"
        elif provider == "fal":
            key = os.getenv("FAL_KEY", "")
            model = os.getenv("FAL_MODEL", "")
            url = os.getenv("FAL_API_URL", "") or (f"https://fal.run/{model}" if model else "")
            protocol = "fal"
        else:
            log.warning("Ignoring unsupported AI provider=%s", redact_sensitive_text(provider))
            continue
        if key and url and model:
            routes.append(ProviderRoute(provider, model, url, key, protocol, frozenset({"text", "vision"}), index * 10 + 10))
    return routes


def router_enabled() -> bool:
    return os.getenv("AI_ROUTER_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def extract_text_response(body: Any) -> str:
    """Extract text from common OpenAI/HF/FAL response envelopes."""
    if isinstance(body, str):
        return body
    if isinstance(body, list):
        for item in body:
            text = extract_text_response(item)
            if text:
                return text
        return ""
    if not isinstance(body, dict):
        return ""
    choices = body.get("choices")
    if choices:
        text = extract_text_response(choices[0])
        if text:
            return text
    for key in ("message", "content", "text", "output", "result", "response"):
        if key in body:
            text = extract_text_response(body[key])
            if text:
                return text
    return ""


_ROUTER: Optional[ProviderRouter] = None
_ROUTER_FINGERPRINT: Optional[tuple[str, ...]] = None


def get_provider_router() -> ProviderRouter:
    """Return a process-local router so circuit state survives requests."""
    global _ROUTER, _ROUTER_FINGERPRINT
    # Stage 7: the fingerprint covers everything that changes router
    # behavior — routes, order, circuit, rate-limit rest, spacing, long
    # rest, legacy/enabled flags and key presence (never key values in a
    # log; presence only changes which routes exist).
    fingerprint = tuple(os.getenv(name, "") for name in (
        "AI_ROUTER_ENABLED",
        "AI_MODEL_ROUTES",
        "AI_PROVIDER_ORDER",
        "AI_LEGACY_ROUTES_ENABLED",
        "AI_CIRCUIT_FAILURE_THRESHOLD",
        "AI_CIRCUIT_COOLDOWN_SECONDS",
        "AI_CIRCUIT_PERMANENT_COOLDOWN_SECONDS",
        "AI_RATE_LIMIT_COOLDOWN_SECONDS",
        "AI_ROUTE_MIN_INTERVAL_SECONDS",
        "AI_LONG_REST_SECONDS",
        "LLM_API_URL",
        "LLM_MODEL",
        "HUGGINGFACE_API_URL",
        "HUGGINGFACE_MODEL",
        "FAL_API_URL",
        "FAL_MODEL",
    )) + tuple("1" if os.getenv(name) else "0" for name in (
        "LLM_API_KEY", "HUGGINGFACE_API_KEY", "FAL_API_KEY", "OPENAI_API_KEY",
        "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
    ))
    if _ROUTER is None or fingerprint != _ROUTER_FINGERPRINT:
        _ROUTER = ProviderRouter.from_env()
        _ROUTER_FINGERPRINT = fingerprint
    return _ROUTER
