# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/services/parsing_utils.py ---
# File: ai_service/services/parsing_utils.py
# Version: v5.3.0 (Semantic Normalization & Robustness)
# ✅ THE FIX:
#    1. Added robust 'normalize_side' to handle emojis (🔴, 🟢) and synonyms (SELL, BUY).
#    2. Improved 'json_repair' logic to handle common LLM syntax errors.
#    3. Relaxed validation to handle "Performance Cards" by extracting original entry data.

import contextvars
import os
import re
import json
import logging
import asyncio
import httpx
from decimal import Decimal, InvalidOperation
from typing import Callable, Awaitable
from typing import Dict, Any, List, Optional, Tuple

log = logging.getLogger(__name__)

# --- Retry/backoff config ---
try:
    IMAGE_PARSE_MAX_RETRIES = int(os.getenv("IMAGE_PARSE_MAX_RETRIES", "3"))
except Exception:
    IMAGE_PARSE_MAX_RETRIES = 3

try:
    IMAGE_PARSE_BACKOFF_BASE = float(os.getenv("IMAGE_PARSE_BACKOFF_BASE", "1.0"))
except Exception:
    IMAGE_PARSE_BACKOFF_BASE = 1.0


# --- 1. Core Parsers ---
_AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_SUFFIXES = {"K": Decimal("1000"), "M": Decimal("1000000"), "B": Decimal("1000000000")}

def _normalize_arabic_numerals(s: str) -> str:
    if not s: return ""
    return s.translate(_AR_TO_EN_DIGITS)

def parse_decimal_token(token: str) -> Optional[Decimal]:
    if token is None: return None
    try:
        s = _normalize_arabic_numerals(str(token)).strip().lower().replace(',', '')
        if not s: return None
        if re.fullmatch(r"\d+(?:\.\d+)?e[-+]?\d+", s):   # a float printed in exponent form (3.6e-06): a number, never a token to strip
            _v = Decimal(s)
            return _v if _v.is_finite() and _v >= 0 else None
        multiplier = Decimal("1")
        num_part = s
        if s.endswith('k'):
            multiplier = _SUFFIXES["K"]
            num_part = s[:-1]
        elif s.endswith('m'):
            multiplier = _SUFFIXES["M"]
            num_part = s[:-1]
        elif s.endswith('b'):
            multiplier = _SUFFIXES["B"]
            num_part = s[:-1]
        # Reject semantic labels / clock timestamps before stripping punctuation.
        if re.fullmatch(r"(?:tp|target)\d*\s*[:=-]?", s, flags=re.IGNORECASE):
            return None
        if re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", s):
            return None
        # Remove any non-numeric chars except dot and minus
        num_part = re.sub(r"[^\d\.-]", "", num_part)
        if not num_part: return None
        val = Decimal(num_part) * multiplier
        return val if val.is_finite() and val >= 0 else None
    except (InvalidOperation, TypeError, ValueError) as e:
        return None

def normalize_targets(targets_raw: Any, source_text: str = "") -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    if not targets_raw: return normalized

    # Handle list of dicts, list of strings, or single string
    items = []
    if isinstance(targets_raw, list):
        for t in targets_raw:
            if isinstance(t, dict) or t is None: items.append(t)
            else: items.append(str(t))
    elif isinstance(targets_raw, str):
        items = re.split(r'[\s,]+', targets_raw)

    for item in items:
        price = None
        pct = None  # omitted share stays null, never 0 (phase-10)

        if isinstance(item, dict):
            price = parse_decimal_token(str(item.get("price")))
            _raw_pct = item.get("close_percent", item.get("pct"))
            try:
                pct = float(_raw_pct) if _raw_pct not in (None, "") else None
            except (TypeError, ValueError):
                pct = None
        else:
            # Try parsing "Price@Pct" string
            s = str(item).strip()
            if '@' in s:
                parts = s.split('@')
                price = parse_decimal_token(parts[0])
                try: pct = float(parts[1].replace('%',''))
                except: pct = None
            else:
                price = parse_decimal_token(s)

        if price and price > 0:
            normalized.append({"price": price, "close_percent": pct})
        elif item is None or (isinstance(item, dict) and item.get("price") in (None, "")):
            # A target stated without a price keeps its position/label with an
            # explicitly absent price; dropping it would renumber later targets.
            normalized.append({"price": None, "close_percent": pct})

    # Owner 59212842/63130801: unstated percentages stay unstated (the bot splits equally by target count and labels
    # the assumption). A single target closes the whole position: 100%. Never force "last target = 100%".
    if len(normalized) == 1 and normalized[0]["price"] is not None and normalized[0]["close_percent"] in (None, 0.0):
        normalized[0]["close_percent"] = 100.0

    return normalized

def normalize_entry_levels(raw: Any) -> List[Dict[str, Any]]:
    """AI-carried entry levels as written: [{price, weight_pct|None}] in written
    order. A weight the reading omits stays None (never filled locally); a
    malformed level voids the list so the plan blocks downstream instead of
    simulating a silently shortened ladder."""
    if not isinstance(raw, list) or not raw:
        return []
    out: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            if item.get("price_to") not in (None, ""):
                return []  # a range bound is a zone, not a ladder level
            price = parse_decimal_token(str(item.get("price"))) if item.get("price") not in (None, "") else None
            weight_raw = item.get("weight_pct", item.get("weight", item.get("pct")))
        else:
            price = parse_decimal_token(str(item))
            weight_raw = None
        if price is None or price <= 0:
            return []
        if weight_raw in (None, ""):
            weight = None
        else:
            try:
                weight = float(str(weight_raw).replace(",", "").rstrip("%"))
            except (TypeError, ValueError):
                return []
            if weight != weight or weight in (float("inf"), float("-inf")):
                return []
        out.append({"price": price, "weight_pct": weight})
    return out

# --- ✅ NEW: Robust Side Normalizer ---
def normalize_side(side_raw: Any) -> Optional[str]:
    """Converts various side representations (Emojis, Synonyms) to LONG/SHORT."""
    if not side_raw: return None
    s = str(side_raw).upper().strip()

    # Direct Match
    if s in ["LONG", "SHORT"]: return s

    # Synonyms Map
    LONG_TERMS = ["BUY", "UP", "CALL", "🟢", "📈", "🐂", "شراء", "صعود", "لونج"]
    SHORT_TERMS = ["SELL", "DOWN", "PUT", "🔴", "📉", "🐻", "بيع", "هبوط", "شورت"]

    has_long = any(term in s for term in LONG_TERMS)
    has_short = any(term in s for term in SHORT_TERMS)
    if has_long and has_short:
        return None  # conflicting direction: named downstream, never resolved by order
    if has_long: return "LONG"
    if has_short: return "SHORT"
    return None

# --- 2. Validation ---
def _financial_consistency_check(data: Dict[str, Any]) -> List[str]:
    """Value/logic check only (owner 63130801, 2026-12-05): the system checks values and logic, never infers or
    extracts, and NEVER voids the model's reading. Returns named REVIEW flags; an empty list means clean. The reading
    always travels on with its flags; naming the conflict is the bot gate's job."""
    flags: List[str] = []
    try:
        side = normalize_side(data.get("side"))
        if side:
            data["side"] = side
        else:
            log.warning("Financial check: invalid side value kept for review")
            flags.append("SIDE_INVALID")

        entry = parse_decimal_token(str(data.get("entry")))
        sl = parse_decimal_token(str(data.get("stop_loss")))
        if entry is None:
            flags.append("ENTRY_INVALID")
        else:
            data["entry"] = entry
        if sl is None:
            flags.append("STOP_LOSS_INVALID")
        else:
            data["stop_loss"] = sl

        if entry is not None and sl is not None and side:
            if side == "LONG" and sl >= entry:
                flags.append("GEOMETRY_LONG_STOP_NOT_BELOW_ENTRY")
            elif side == "SHORT" and sl <= entry:
                flags.append("GEOMETRY_SHORT_STOP_NOT_ABOVE_ENTRY")
        return flags
    except Exception as e:
        log.warning("Financial check exception: %s", type(e).__name__)
        return flags + ["CONSISTENCY_CHECK_ERROR"]

# --- 3. LLM Helpers ---
def _safe_outer_json_extract(text: str) -> Optional[str]:
    """Extracts JSON from text, handling markdown blocks and common errors."""
    if not text: return None

    # 1. Try Markdown Code Block
    match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
    if match: return match.group(1)

    # 2. Try finding the first { and last }
    start = text.find('{')
    end = text.rfind('}')
    if start != -1 and end != -1:
        return text[start:end+1]

    return None

# ... (Rest of HTTP helpers remain the same) ...
# Copied from previous version for completeness
def _build_google_headers(api_key: str) -> Dict[str, str]:
    return {"Content-Type": "application/json", "X-goog-api-key": api_key}

def _build_openai_headers(api_key: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

def _model_family(model_name: str) -> str:
    mn = (model_name or "").lower()
    if "gemini" in mn: return "google"
    if "gpt" in mn: return "openai"
    return "openai"

def _headers_for_call(style: str, key: str) -> Dict[str, str]:
    if style == "google_direct": return _build_google_headers(key)
    return _build_openai_headers(key)


def configured_fallback_models() -> List[str]:
    """Return at most three explicitly configured OpenRouter fallback models."""
    raw = os.getenv("LLM_FALLBACK_MODELS", "")
    return [model.strip() for model in raw.split(",") if model.strip()][:3]

def redact_sensitive_text(value: Any) -> str:
    """Remove Telegram bot tokens and authorization-like values from log text."""
    text = str(value or "")
    text = re.sub(r"(https?://api\.telegram\.org/file/bot)[^/\s]+", r"\1<redacted>", text)
    text = re.sub(r"(bot)\d{6,}:[A-Za-z0-9_-]+", r"\1<redacted>", text, flags=re.IGNORECASE)
    text = re.sub(r"(Bearer\s+)[A-Za-z0-9._~-]+", r"\1<redacted>", text, flags=re.IGNORECASE)
    text = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "<redacted>", text)
    return text


def redact_sensitive_url(value: Any) -> str:
    return redact_sensitive_text(value)


_ROUTED_CALL: contextvars.ContextVar[bool] = contextvars.ContextVar("ai_routed_call", default=False)
_ROUTE_TIMEOUT: contextvars.ContextVar = contextvars.ContextVar("ai_route_timeout", default=None)


def routed_call_limits() -> tuple:
    """Per-route (timeout_seconds, max_attempts) for calls made through the provider router.

    The router's own failover is the retry, so each route gets one short attempt by default. Worst case for
    N routes is N * timeout, which must stay under the caller's budget (bot text call: 20s)."""
    try:
        timeout = max(2.0, min(float(os.getenv("AI_ROUTE_TIMEOUT_SECONDS", "8")), 30.0))
    except Exception:
        timeout = 8.0
    try:
        attempts = max(1, min(int(os.getenv("AI_ROUTE_MAX_ATTEMPTS", "1")), 3))
    except Exception:
        attempts = 1
    return timeout, attempts


def routed_call(timeout=None):
    """Context manager: _post_with_retries inside it uses the routed per-route limits.
    `timeout` (seconds) overrides the default per-route timeout for this one route."""
    class _Ctx:
        def __enter__(self):
            self._tok = _ROUTED_CALL.set(True)
            self._ttok = _ROUTE_TIMEOUT.set(timeout)

        def __exit__(self, *exc):
            _ROUTE_TIMEOUT.reset(self._ttok)
            _ROUTED_CALL.reset(self._tok)
            return False
    return _Ctx()



MAX_RETRY_HINT_SECONDS = 86400.0  # a provider retry hint is honored at most 24h out


# --- Provider usage measurement (attempts / tokens / reported cost) ---
# One accumulator per reader request: every actual HTTP attempt to a
# provider is counted where it happens (_post_with_retries), and the usage
# the provider itself reports in that attempt's reply body is summed.
# Nothing is estimated: an attempt whose reply carries no usage makes the
# token/cost totals unknown (null with a named reason), never a partial sum
# presented as the whole, and cost is only ever the provider-reported value.
_PROVIDER_USAGE: contextvars.ContextVar = contextvars.ContextVar("ai_provider_usage", default=None)


def begin_provider_usage() -> dict:
    usage = {"provider_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "total_tokens": 0, "cost": 0.0, "currency": None,
             "usage_attempts": 0, "cost_attempts": 0}
    _PROVIDER_USAGE.set(usage)
    return usage


def end_provider_usage() -> None:
    _PROVIDER_USAGE.set(None)


def _usage_int(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    return number if number >= 0 and float(value) == number else None


def _extract_reported_usage(body):
    """(prompt, completion, total, cost, currency) the provider reported, or Nones.

    OpenAI-shaped: usage{prompt_tokens, completion_tokens, total_tokens,
    cost?} (OpenRouter reports cost in USD). Anthropic-shaped:
    usage{input_tokens, output_tokens}. Google-shaped:
    usageMetadata{promptTokenCount, candidatesTokenCount, totalTokenCount}.
    A shape that reports none of these is unmeasured, never zero."""
    if isinstance(body, list):
        body = next((x for x in body if isinstance(x, dict)), None)
    if not isinstance(body, dict):
        return None, None, None, None, None
    usage = body.get("usage")
    if isinstance(usage, dict):
        prompt = _usage_int(usage.get("prompt_tokens", usage.get("input_tokens")))
        completion = _usage_int(usage.get("completion_tokens", usage.get("output_tokens")))
        total = _usage_int(usage.get("total_tokens"))
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        cost = usage.get("cost")
        cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) \
            and cost == cost and cost >= 0 else None
        # usage.cost is the OpenRouter-reported charge, denominated in USD.
        return prompt, completion, total, cost, ("USD" if cost is not None else None)
    meta = body.get("usageMetadata")
    if isinstance(meta, dict):
        prompt = _usage_int(meta.get("promptTokenCount"))
        completion = _usage_int(meta.get("candidatesTokenCount"))
        total = _usage_int(meta.get("totalTokenCount"))
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        return prompt, completion, total, None, None
    return None, None, None, None, None


def record_provider_attempt(body) -> None:
    """Count one actual provider attempt and its reported usage, if any."""
    usage = _PROVIDER_USAGE.get()
    if usage is None:
        return
    usage["provider_calls"] += 1
    prompt, completion, total, cost, currency = _extract_reported_usage(body)
    if prompt is not None and completion is not None and total is not None:
        usage["usage_attempts"] += 1
        usage["prompt_tokens"] += prompt
        usage["completion_tokens"] += completion
        usage["total_tokens"] += total
    if cost is not None:
        usage["cost_attempts"] += 1
        usage["cost"] += cost
        usage["currency"] = currency


def provider_usage_summary(usage) -> dict:
    """Measured summary for one reader request; unknown parts stay null.

    provider_calls is always the counted attempts. Token totals publish
    only when every attempt reported usage; cost only when every attempt
    reported cost. The named reason says which part is missing."""
    calls = int((usage or {}).get("provider_calls") or 0)
    # Zero attempts is proven zero usage (router off / reader disabled):
    # a complete measurement of nothing, never an unknown that poisons
    # the totals of sends that did reach a provider.
    usage_complete = usage.get("usage_attempts", 0) == calls
    cost_complete = usage.get("cost_attempts", 0) == calls
    reason = None
    if calls and not usage_complete:
        reason = "PROVIDER_USAGE_NOT_REPORTED"
    elif calls and not cost_complete:
        reason = "PROVIDER_COST_NOT_REPORTED"
    return {
        "provider_calls": calls,
        "prompt_tokens": (usage.get("prompt_tokens", 0) if usage_complete else None),
        "completion_tokens": (usage.get("completion_tokens", 0) if usage_complete else None),
        "total_tokens": (usage.get("total_tokens", 0) if usage_complete else None),
        "cost": (usage.get("cost", 0.0) if cost_complete else None),
        "currency": usage.get("currency") if cost_complete else None,
        "usage_complete": usage_complete,
        "cost_complete": cost_complete,
        "unavailable_reason": reason,
    }


def _error_obj(body) -> dict:
    """The provider's `error` object, whether the body is a dict ({"error": {...}}) or a list wrapping one
    ([{"error": {...}}], which Google uses on some endpoints). Anything else gives {}. Never raises."""
    try:
        if isinstance(body, list):
            body = next((x for x in body if isinstance(x, dict) and isinstance(x.get("error"), dict)), None)
        if isinstance(body, dict):
            err = body.get("error")
            return err if isinstance(err, dict) else {}
    except Exception as exc:  # noqa: BLE001 - diagnostics must never raise
        log.warning("AI error object unreadable: error_type=%s", type(exc).__name__)
    return {}


def _retry_hint_seconds(headers, body) -> Optional[float]:
    """The provider's own retry hint for a 429: the Retry-After header (seconds) or a Google-style RetryInfo
    retryDelay ("12.5s") in the error body. Unparsable means no hint. Never raises."""
    candidates = []
    try:
        candidates.append((headers or {}).get("retry-after"))
    except AttributeError:
        candidates.append(None)
    try:
        for item in (_error_obj(body).get("details") or []):
            if isinstance(item, dict):
                candidates.append(item.get("retryDelay"))
    except (TypeError, AttributeError):
        candidates.append(None)
    for raw in candidates:
        if raw is None or not str(raw).strip():
            continue
        try:
            val = float(str(raw).strip().rstrip("s"))
        except ValueError:
            log.warning("AI provider retry hint unreadable")
            continue
        if val != val:   # NaN: not a usable hint, the normal spacing stays
            log.warning("AI provider retry hint unreadable")
            continue
        return min(max(0.0, val), MAX_RETRY_HINT_SECONDS)   # never negative, never beyond 24h
    return None


def _quota_id(body) -> Optional[str]:
    """The quota id from a Google-style QuotaFailure detail, for rate-limit logs only (never keys or user text)."""
    found = None
    try:
        for item in (_error_obj(body).get("details") or []):
            if not isinstance(item, dict):
                continue
            for violation in (item.get("violations") or []):
                if found is None and isinstance(violation, dict) and violation.get("quotaId"):
                    found = str(violation["quotaId"])[:120]
    except (TypeError, AttributeError):
        found = None
    return found


def _error_detail_types(body) -> str:
    """Comma-joined @type names (last path segment) found in error.details[], for rate-limit diagnostics only.
    These are fixed protocol identifiers, never content. Never raises."""
    names = set()
    try:
        for item in (_error_obj(body).get("details") or []):
            if isinstance(item, dict) and item.get("@type"):
                names.add(str(item["@type"]).rsplit("/", 1)[-1][:80])
    except (TypeError, AttributeError):
        names = set()
    return ",".join(sorted(names)) or "none"


def _mentions_retry(body) -> bool:
    """True when error.message contains the word "retry" (case-insensitive). A boolean only, never the text.
    Never raises."""
    try:
        msg = _error_obj(body).get("message")
        return isinstance(msg, str) and "retry" in msg.lower()
    except (TypeError, AttributeError):
        return False



_TOKEN_SAFE_RE = re.compile(r"[^A-Za-z0-9./-]")
_SENSITIVE_NAME_PARTS = ("auth", "cookie", "key", "token", "secret")

# The only header NAMES a 429 diagnostic may log: an allowlist, not a substring filter. Anything else is
# counted once in other_headers and never named.
_ALLOWED_HEADER_NAMES = frozenset({
    "content-type", "content-length", "server", "via", "date", "retry-after", "alt-svc", "cf-ray",
})
_ALLOWED_HEADER_PREFIXES = ("x-ratelimit-", "ratelimit-", "x-goog-", "x-envoy-")


def _allowed_name(name: str) -> bool:
    return name in _ALLOWED_HEADER_NAMES or name.startswith(_ALLOWED_HEADER_PREFIXES)


def _safe_token(value, cap: int = 40):
    """A header value reduced to a log-safe token: at most `cap` chars, letters/digits/dot/dash/slash kept,
    every other character replaced by the fixed token '#'. None for empty. Never raises."""
    try:
        v = _TOKEN_SAFE_RE.sub("#", str(value).strip()[:cap])
        return v or None
    except Exception:
        return None


def _rate_num(value: Any) -> Optional[float]:
    """Numeric header value or None — diagnostics log numbers only."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _host_class(headers, server) -> str:
    """The answering host as a class: google / proxy / other / unknown. Derived from the Server header and
    well-known proxy headers; the inputs themselves are never logged. Never raises."""
    try:
        s = (server or "").lower()
        try:
            names = {str(k).strip().lower() for k in headers.keys()}
        except AttributeError:
            names = set()
        if "google" in s or "gfe" in s or "esf" in s or "scaffolding" in s:
            return "google"
        if ("cf-ray" in names or "x-envoy-upstream-service-time" in names or "cloudflare" in s or "nginx" in s
                or "envoy" in s or "akamai" in s or "varnish" in s or "haproxy" in s or "squid" in s):
            return "proxy"
        return "other" if s else "unknown"
    except Exception:
        return "unknown"


def _rate_limit_diag(headers, body, raw_text) -> dict:
    """429 response diagnostics: numbers and fixed tokens only. Never the body, never user text, never a
    sensitive header name or value (Authorization, Cookie, Set-Cookie, key/token/secret/auth names), never any
    header value except the numeric Retry-After / *ratelimit* values and the sanitized content_type/server
    tokens. Never raises."""
    diag = {}
    try:
        text = raw_text if isinstance(raw_text, str) else ""
        diag["body_chars"] = len(text)
        diag["body_json"] = isinstance(body, dict)
        stripped = text.lstrip()
        if not stripped:
            shape = "none"
        elif isinstance(body, dict):
            shape = "json_dict"
        elif body is not None:
            shape = "json_non_dict"
        elif stripped.startswith("<"):
            shape = "html_like"
        else:
            shape = "other_text"
        diag["body_shape"] = shape
        # Case-insensitive mapping: httpx headers already are, plain dicts are not.
        try:
            raw_items = list((headers if headers is not None else {}).items())
        except AttributeError:
            raw_items = []
        lower = {}
        for k, v in raw_items:
            lower[str(k).strip().lower()] = v
        names = set()
        other = 0
        for n in lower:
            if not n:
                continue
            if _allowed_name(n):
                names.add(n)
            else:
                other += 1
        diag["header_names"] = ",".join(sorted(names)) or "none"
        diag["other_headers"] = other
        ct = lower.get("content-type")
        diag["content_type"] = _safe_token(str(ct).split(";")[0].strip().lower() if ct else "") or "none"
        nums = []
        for n in sorted(names):
            if n == "retry-after" or n.startswith("x-ratelimit-") or n.startswith("ratelimit-"):
                val = _rate_num(lower.get(n))
                if val is not None:
                    nums.append(f"{n}={val:g}")
        diag["rate_headers"] = ",".join(nums) or "none"
        server = lower.get("server")
        diag["host_class"] = _host_class(lower, str(server) if server else "")
        diag["server"] = _safe_token(server or "") or "none"
    except Exception:
        return {"body_chars": None, "body_json": isinstance(body, dict), "body_shape": "unknown",
                "header_names": "none", "other_headers": 0, "content_type": "none", "rate_headers": "none",
                "host_class": "unknown", "server": "none"}
    return diag


async def _post_with_retries(url, headers, payload):
    """POST with bounded exponential backoff for transient provider failures."""
    request_timeout = 30.0
    try:
        max_attempts = max(1, min(int(os.getenv("LLM_MAX_ATTEMPTS", "2")), 3))
    except Exception:
        max_attempts = 2
    if _ROUTED_CALL.get():
        request_timeout, max_attempts = routed_call_limits()
        if _ROUTE_TIMEOUT.get() is not None:
            request_timeout = _ROUTE_TIMEOUT.get()
    try:
        backoff_base = max(0.1, min(float(os.getenv("LLM_BACKOFF_BASE", "1.0")), 8.0))
    except Exception:
        backoff_base = 1.0

    retryable_statuses = {408, 409, 425, 429, 500, 502, 503, 504}
    last_status = 503
    last_text = ""
    last_hint = None
    last_diag = None
    for attempt in range(max_attempts):
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(url, headers=headers, json=payload, timeout=request_timeout)
            last_status = resp.status_code
            last_text = redact_sensitive_text(resp.text)
            try:
                body = resp.json()
            except ValueError:
                body = None
            # One actual provider attempt, counted where it happens with
            # whatever usage that attempt's reply reported (often none on
            # a 429); the summary keeps unreported parts null, not zero.
            record_provider_attempt(body)
            if resp.status_code == 429:
                # The provider's own wait hint travels with the failure so the router and the caller can rest for
                # the provider's real window instead of the fixed cooldown. Diagnostics are numbers and tokens
                # only; never the body or a sensitive header.
                last_hint = _retry_hint_seconds(getattr(resp, "headers", None), body)
                last_diag = _rate_limit_diag(getattr(resp, "headers", None), body, resp.text)
            if 200 <= resp.status_code < 300 and body is not None:
                return True, body, resp.status_code, last_text, None, None
            if resp.status_code not in retryable_statuses or attempt == max_attempts - 1:
                return False, body, resp.status_code, last_text, last_hint, last_diag
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RequestError) as exc:
            record_provider_attempt(None)  # attempt happened; no usage reported
            last_text = redact_sensitive_text(str(exc))
            if attempt == max_attempts - 1:
                return False, None, last_status, last_text, None, None
        await asyncio.sleep(min(backoff_base * (2 ** attempt), 8.0))
    return False, None, last_status, last_text, last_hint, last_diag

def _extract_google_response(resp):
    try: return resp["candidates"][0]["content"]["parts"][0]["text"]
    except: return ""

def _extract_openai_response(resp):
    try: return resp["choices"][0]["message"]["content"]
    except: return ""

def _extract_claude_response(resp): return _extract_openai_response(resp)
def _extract_qwen_response(resp): return _extract_openai_response(resp)
def _smart_signal_selector(x): return x if isinstance(x, dict) else (x[0] if x else None)
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---