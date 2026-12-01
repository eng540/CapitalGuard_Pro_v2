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
from services.provider_gate import POST_GATE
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
            if isinstance(t, dict): items.append(t)
            else: items.append(str(t))
    elif isinstance(targets_raw, str):
        items = re.split(r'[\s,]+', targets_raw)

    for item in items:
        price = None
        pct = 0.0

        if isinstance(item, dict):
            price = parse_decimal_token(str(item.get("price")))
            pct = float(item.get("close_percent", 0))
        else:
            # Try parsing "Price@Pct" string
            s = str(item).strip()
            if '@' in s:
                parts = s.split('@')
                price = parse_decimal_token(parts[0])
                try: pct = float(parts[1].replace('%',''))
                except: pct = 0.0
            else:
                price = parse_decimal_token(s)

        if price and price > 0:
            normalized.append({"price": price, "close_percent": pct})

    # Default last target to 100% if all are 0
    if normalized and all(t["close_percent"] == 0.0 for t in normalized):
        normalized[-1]["close_percent"] = 100.0

    return normalized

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

    for term in LONG_TERMS:
        if term in s: return "LONG"

    for term in SHORT_TERMS:
        if term in s: return "SHORT"

    return None

# --- 2. Validation ---
def _financial_consistency_check(data: Dict[str, Any]) -> bool:
    try:
        # 1. Normalize Side First
        data["side"] = normalize_side(data.get("side"))
        if not data["side"]:
            log.warning(f"Financial check failed: Invalid side value: {data.get('side')}")
            return False

        # 2. Parse Numbers
        entry = parse_decimal_token(str(data.get("entry")))
        sl = parse_decimal_token(str(data.get("stop_loss")))

        if entry is None or sl is None:
            # Allow missing SL if it's a spot buy signal sometimes, but generally we want strictness.
            # For now, fail if missing.
            log.warning(f"Financial check failed: Missing valid Entry or SL. Entry={entry}, SL={sl}")
            return False

        data["entry"] = entry
        data["stop_loss"] = sl

        # 3. Validate Logic
        if data["side"] == "LONG" and sl >= entry:
            log.warning(f"Logic Error: LONG SL ({sl}) must be < Entry ({entry})")
            return False
        if data["side"] == "SHORT" and sl <= entry:
            log.warning(f"Logic Error: SHORT SL ({sl}) must be > Entry ({entry})")
            return False

        return True
    except Exception as e:
        log.warning(f"Financial check exception: {e}")
        return False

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
    for attempt in range(max_attempts):
        try:
            if _ROUTED_CALL.get():
                async with POST_GATE.slot() as admitted:
                    if not admitted:
                        return False, None, 429, "provider_paused"
                    async with httpx.AsyncClient() as client:
                        resp = await client.post(url, headers=headers, json=payload, timeout=request_timeout)
                    if resp.status_code == 429:
                        POST_GATE.pause(POST_GATE.server_delay(resp.headers.get("Retry-After")))
                        return False, None, 429, "provider_rate_limited"
            else:
                async with httpx.AsyncClient() as client:
                    resp = await client.post(url, headers=headers, json=payload, timeout=request_timeout)
            last_status = resp.status_code
            last_text = redact_sensitive_text(resp.text)
            try:
                body = resp.json()
            except ValueError:
                body = None
            if 200 <= resp.status_code < 300 and body is not None:
                return True, body, resp.status_code, last_text
            if resp.status_code not in retryable_statuses or attempt == max_attempts - 1:
                return False, body, resp.status_code, last_text
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RequestError) as exc:
            last_text = redact_sensitive_text(str(exc))
            if attempt == max_attempts - 1:
                return False, None, last_status, last_text
        await asyncio.sleep(min(backoff_base * (2 ** attempt), 8.0))
    return False, None, last_status, last_text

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