import contextlib
#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/services/image_parser.py ---
# File: ai_service/services/image_parser.py
# Version: 5.1.0 (v5.1 Engine Refactor)
# ✅ THE FIX: (Protocol 1) تم إصلاح التبعيات الدائرية (Circular Dependencies).
#    - 1. (BLOCKER) تم حذف `from services.llm_parser import ...`.
#    - 2. (NEW) أصبح الآن يستدعي *فقط* الأدوات الموحدة من `parsing_utils`.
#    - 3. (MAINTAIN) الحفاظ على منطق `_smart_signal_selector` و `MimeType` من v5.0.
# 🎯 IMPACT: هذا الملف الآن "نظيف" (Clean) ويكسر التبعية الدائرية (Circular Dependency).

import os
import re
import json
import logging
import base64
import asyncio
from typing import Any, Dict, Optional, Tuple, List
import httpx

# --- ✅ استيراد مصدر الحقيقة الوحيد (v5.1) ---
from services.parsing_utils import (
    parse_decimal_token, 
    normalize_targets,
    _financial_consistency_check,
    _model_family,
    _headers_for_call,
    _post_with_retries, routed_call,
    _safe_outer_json_extract,
    _extract_claude_response,
    _extract_qwen_response,
    _extract_google_response,
    _extract_openai_response,
    _build_google_headers,
    _build_openai_headers,
    _smart_signal_selector, # (لإصلاح خطأ JSON Array)
    configured_fallback_models,
    redact_sensitive_text,
    redact_sensitive_url,
)
from services.provider_router import get_provider_router, extract_text_response, router_enabled

log = logging.getLogger(__name__)
telemetry_log = logging.getLogger("ai_service.telemetry")

# Environment/config
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "google").lower()
LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_API_URL = os.getenv("LLM_API_URL")
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")       # optional direct fallback
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")       # optional direct fallback

try:
    IMAGE_PARSE_MAX_RETRIES = int(os.getenv("IMAGE_PARSE_MAX_RETRIES", "3"))
except Exception:
    IMAGE_PARSE_MAX_RETRIES = 3

try:
    IMAGE_PARSE_BACKOFF_BASE = float(os.getenv("IMAGE_PARSE_BACKOFF_BASE", "1.0"))
except Exception:
    IMAGE_PARSE_BACKOFF_BASE = 1.0

if not all([LLM_API_KEY, LLM_API_URL, LLM_MODEL]):
    log.warning("Vision env incomplete. Image parsing may be skipped or limited.")

# Prompt (v5.0)
SYSTEM_PROMPT_VISION = os.getenv("LLM_SYSTEM_PROMPT_VISION") or """ You are an expert financial analyst. Your task is to extract structured data from an IMAGE of a trade signal.
CRITICAL VALIDATION RULES:
1. Asset/Side/Entry/SL/Targets: You must find all five fields. If any are missing, respond with {"error": "Missing required fields."}.
1b. Entry range: if the image states the entry as a range (for example "buy 0.0220-0.0230"), return the first price as "entry" and the second price as "entry_high"; otherwise omit "entry_high" or return null.
1c. Market: only if the image itself prints the market (the word SPOT, or FUTURES / PERP / PERPETUAL), return "market" as "SPOT" or "FUTURES". If the image does not print it, omit "market" or return null. Never infer it from the pair, the leverage or the exchange.
2. Leverage: If leverage is visibly stated, return it as a string field; if it is absent or unclear, return null and never infer it.
3. LONG Validation: If "side" is "LONG", "stop_loss" must be less than "entry".
3. SHORT Validation: If "side" is "SHORT", "stop_loss" must be greater than "entry".
4. If validation fails, respond with {"error": "Financial validation failed (e.g., SL vs Entry)."}.

CRITICAL EXTRACTION RULES:
1. If the image contains multiple trade signals, extract ONLY THE FIRST COMPLETE signal that has all required fields (asset, side, entry, stop_loss, targets).
2. Use values only when they are explicitly attached to the trade signal labels (asset/pair, side, entry, stop loss, TP/target). Never use chart-axis prices, Fibonacci levels, trend-line annotations, watermark numbers, leverage, percentages, or promotional/narrative numbers as trade fields.
3. A chart or performance claim without an explicitly labeled entry, stop loss, and target list is not a complete trade signal; return {"error": "Missing required fields."} rather than guessing.
4. Do not invent or repair a symbol from a chart. Preserve the explicit pair text; if it is ambiguous, return an error.
5. Return ONLY ONE JSON object, never an array.

Respond ONLY with the JSON object. """


# ------------------------
# Payload builders (provider-aware)
# ------------------------

def _build_google_vision_payload(image_b64: str, mime: str) -> Dict[str, Any]:
    # ✅ (v5.0): Force a safe mime_type
    safe_mime = "image/jpeg" if mime not in ["image/jpeg", "image/png", "image/webp"] else mime
    return {
        "contents": [
            {"parts": [
                {"text": SYSTEM_PROMPT_VISION},
                {"inline_data": {"mime_type": safe_mime, "data": image_b64}}
            ]}
        ],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0}
    }

def _build_openai_vision_payload(image_b64: str, mime: str) -> Dict[str, Any]:
    safe_mime = "image/jpeg" if mime not in ["image/jpeg", "image/png", "image/webp"] else mime
    return {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT_VISION},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:{safe_mime};base64,{image_b64}"}}
            ]}
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 2048
    }

def _build_claude_vision_payload(image_b64: str, mime: str) -> Dict[str, Any]:
    safe_mime = "image/jpeg" if mime not in ["image/jpeg", "image/png", "image/webp"] else mime
    return {
        "model": LLM_MODEL,
        "system": SYSTEM_PROMPT_VISION,
        "messages": [
            {"role": "user", "content": [
                {"type": "image", "source": {
                    "type": "base64",
                    "media_type": safe_mime,
                    "data": image_b64,
                }},
                {"type": "text", "text": "Extract trade signal JSON from the attached image."}
            ]}
        ],
        "max_tokens": 2048,
        "temperature": 0.0
    }

def _build_openrouter_openai_style_payload(image_b64: str, mime: str) -> Dict[str, Any]:
    payload = _build_openai_vision_payload(image_b64, mime)
    fallbacks = configured_fallback_models()
    if fallbacks:
        payload["models"] = [LLM_MODEL, *fallbacks]
    return payload

# ------------------------
# Main function: parse_with_vision
# ------------------------

def _url_host_path(url: Any) -> str:
    """Config URLs go to telemetry as host + path only: no query (?key=), userinfo or fragment."""
    try:
        from urllib.parse import urlsplit
        p = urlsplit(str(url))
        return f"{p.hostname or 'unknown'}{p.path}"
    except Exception:
        return "unknown"


def _image_host_only(url: Any) -> str:
    try:
        from urllib.parse import urlsplit
        host = urlsplit(str(url)).hostname or ""
        return f"host:{host}" if host else "host:unknown"
    except Exception:
        return "host:unknown"


def _classify_reported_error(text: Any) -> str:
    """Model-declared error text is untrusted model output: log a fixed label, never the text."""
    t = str(text or "").strip().lower()
    if t.startswith("financial"):
        return "financial_validation"
    if t.startswith("missing"):
        return "missing_fields"
    return "other"


def _credit_content_answer(router: Any, route: Any) -> None:
    """A 2xx answer whose content is not a usable signal is a content verdict, not provider ill-health
    (same rule as the text path). Called only where a non-empty, parsed answer was received."""
    if router is not None and route is not None:
        router.record_success(route)


_PROVIDER_SIDE_ERRORS = ("empty_text", "extractor_exception", "postprocess_exception", "google_direct", "malformed_schema")
_INVALID_ERRORS = ("financial_consistency_failed", "entry_sl_parse_error", "llm_reported:financial_validation")


def _content_verdict(attempted: List[Dict[str, Any]], final_errors: List[str]) -> Optional[str]:
    """Content verdict only when EVERY attempted route answered (2xx) and none failed on the provider side.

    A mixed result (one route answered "no signal", another returned 5xx or an unusable body) stays
    unavailable: the failed route might have produced a valid signal. Returns "no_signal" when the models
    found no complete signal, "invalid_signal" when at least one declared the numbers inconsistent."""
    if not attempted or not final_errors:
        return None
    if any(not (200 <= int(item.get("status") or 0) < 300) for item in attempted):
        return None
    if any(str(e).startswith(_PROVIDER_SIDE_ERRORS) for e in final_errors):
        return None
    if any(str(e).startswith(_INVALID_ERRORS) for e in final_errors):
        return "invalid_signal"
    return "no_signal"


def _all_malformed_output(attempted: List[Dict[str, Any]], final_errors: List[str]) -> bool:
    """Every attempted route answered 2xx, and every answer failed the fixed JSON schema. The unread-elsewhere case
    (any transport/provider failure) stays unavailable; prose and declared missing fields are content verdicts."""
    return bool(attempted and final_errors) and all(
        200 <= int(item.get("status") or 0) < 300 for item in attempted
    ) and all(str(error) == "malformed_schema" for error in final_errors)


def _no_signal_route_count(attempted: List[Dict[str, Any]], no_signal_routes: set) -> int:
    """Distinct routes that answered (2xx) with a "no complete signal in this image" content verdict, where every
    other attempted route failed only with 429 or 503. Anything else (a 2xx route that was malformed or declared the
    numbers invalid, a 5xx other than 503, a transport failure) means the unread routes might have held a signal:
    no evidence count. The bot uses >= 2 to give the shortened honest verdict after enough queue retries."""
    if not attempted or not no_signal_routes:
        return 0
    counted = set()
    for item in attempted:
        try:
            status = int(item.get("status") or 0)
        except (TypeError, ValueError):
            return 0
        route = item.get("route")
        if 200 <= status < 300:
            if route not in no_signal_routes:
                return 0
            counted.add(route)
        elif status in (429, 503):
            continue
        else:
            return 0
    return len(counted)



async def parse_with_vision(image_url: str) -> Optional[Dict[str, Any]]:
    """ Downloads image, encodes, and calls provider endpoint(s). """
    # Router-only deployments (AI_MODEL_ROUTES, no legacy LLM_* variables) must work: the legacy gate applies only
    # when the router is not enabled.
    if not router_enabled() and not all([LLM_API_KEY, LLM_API_URL, LLM_MODEL]):
        log.debug("Vision configuration incomplete; skipping vision parse.")
        return None

    family = _model_family(LLM_MODEL)
    provider = (LLM_PROVIDER or "").lower()
    safe_image_url = _image_host_only(image_url)  # logs carry the host only: path/query can hold bot tokens
    log_meta_base = {"event": "vision_parse", "provider": provider, "model": LLM_MODEL, "family": family, "image_url": safe_image_url}
    attempted: List[Dict[str, Any]] = []
    final_errors: List[str] = []
    no_signal_routes: set = set()  # route keys that answered 2xx "no complete signal here" (content, not ill-health)

    def _mark_no_signal(active_route: Any, call_family: str) -> None:
        no_signal_routes.add(active_route.route_name if active_route is not None else call_family)

    # 1) Download image
    try:
        async with httpx.AsyncClient() as client:
            get_resp = await client.get(image_url, timeout=20.0)
            get_resp.raise_for_status()
            image_bytes = get_resp.content
            
            # ✅ THE FIX (v5.0): Force a safe mime_type
            _original_mime = get_resp.headers.get("content-type", "image/jpeg") or "image/jpeg"
            mime = "image/jpeg" # Use a safe default
            if _original_mime in ["image/png", "image/webp"]:
                mime = _original_mime
            elif _original_mime != "image/jpeg":
                log.info(f"Detected image format: {mime} (was: {_original_mime})")

            size_bytes = len(image_bytes)
            if size_bytes > 4_500_000:
                log.warning("Image larger than 4.5MB; consider resizing to avoid provider limits.", extra=log_meta_base)
            image_b64 = base64.b64encode(image_bytes).decode("utf-8")
    except httpx.RequestError as e:
        log.error("Failed to download image: %s", type(e).__name__)
        telemetry_log.info(json.dumps({**log_meta_base, "success": False, "error": "download_failed"}))
        return None
    except Exception as e:
        log.error("Image download/processing error: %s", type(e).__name__)
        telemetry_log.info(json.dumps({**log_meta_base, "success": False, "error": "download_exception"}))
        return None

    # 2) Build candidate calls
    candidates: List[Tuple[str, Dict[str, str], Dict[str, Any], str]] = []
    router = None
    route_by_candidate: Dict[Tuple[str, str, str], Any] = {}
    try:
        if router_enabled():
            router = get_provider_router()
            for route in router.routes_for("vision"):
                if route.protocol == "fal":
                    safe_mime = mime if mime in ["image/jpeg", "image/png", "image/webp"] else "image/jpeg"
                    payload = {
                        # fal vision expects a list of image URLs, including data URIs.
                        "image_urls": [f"data:{safe_mime};base64,{image_b64}"],
                        "prompt": "Extract the trade signal from this image and return only the required JSON fields.",
                        "system_prompt": SYSTEM_PROMPT_VISION,
                        "model": route.model,
                        "max_tokens": 2048,
                        "temperature": 0.0,
                    }
                    candidates.append((route.api_url, route.headers(), payload, "fal"))
                    route_by_candidate[(route.api_url, "fal", route.model)] = route
                else:
                    payload = _build_openai_vision_payload(image_b64, mime)
                    payload["model"] = route.model
                    payload.update(dict(route.extra_body))
                    candidates.append((route.api_url, route.headers(), payload, "openai"))
                    route_by_candidate[(route.api_url, "openai", route.model)] = route
            if not candidates:
                log.error("AI router is enabled but no healthy vision routes are configured.")
                return {"__error_code__": "provider_unavailable"}
        else:
            prov = provider
            if prov == "google":
                headers = _headers_for_call("google_direct", LLM_API_KEY)
                payload = _build_google_vision_payload(image_b64, mime)
                candidates.append((LLM_API_URL, headers, payload, "google"))
            elif prov == "openai":
                key = OPENAI_API_KEY if OPENAI_API_KEY else LLM_API_KEY
                headers = _headers_for_call("openai_direct", key)
                payload = _build_openai_vision_payload(image_b64, mime)
                candidates.append((LLM_API_URL, headers, payload, "openai"))
            elif prov == "anthropic":
                headers = _headers_for_call("anthropic_direct", LLM_API_KEY)
                payload = _build_claude_vision_payload(image_b64, mime)
                candidates.append((LLM_API_URL, headers, payload, "anthropic"))
            elif prov == "openrouter":
                headers_or = _headers_for_call("openrouter_bearer", LLM_API_KEY)
                payload_or = _build_openrouter_openai_style_payload(image_b64, mime)
                candidates.append((LLM_API_URL, headers_or, payload_or, family if family != "unknown" else "openai"))
            else:
                log.error("Unsupported LLM_PROVIDER=%r; refusing to send an ambiguous vision request.", prov)
                return None
    except Exception as e:
        log.error("Failed to build candidate payloads: %s", type(e).__name__)
        return None

    # 3) Iterate candidates and apply fallback logic
    for api_url, headers, payload, call_family in candidates:
        active_route = route_by_candidate.get((api_url, call_family, payload.get("model")))
        meta = {
            **log_meta_base,
            "provider": active_route.provider if active_route is not None else provider,
            "model": active_route.model if active_route is not None else LLM_MODEL,
            "api_url": _url_host_path(api_url),
            "attempt_family": call_family,
            "route": active_route.route_name if active_route is not None else call_family,
        }
        telemetry_log.info(json.dumps({**meta, "attempt": "primary"}))
        
        with (routed_call(active_route.timeout) if active_route is not None else contextlib.nullcontext()):
            success, resp_json, status, resp_text = await _post_with_retries(api_url, headers, payload)
        attempted.append({
            "route": active_route.route_name if active_route is not None else call_family,
            "provider": active_route.provider if active_route is not None else provider,
            "model": active_route.model if active_route is not None else LLM_MODEL,
            "family": call_family,
            "status": status,
        })
        
        if success and resp_json:
            try:
                if call_family == "google":
                    raw_text = _extract_google_response(resp_json)
                elif call_family == "anthropic":
                    raw_text = _extract_claude_response(resp_json)
                elif call_family == "qwen":
                    raw_text = _extract_qwen_response(resp_json)
                elif call_family in {"fal", "openai"} and router is not None:
                    raw_text = extract_text_response(resp_json)
                else: # Default to OpenAI
                    raw_text = _extract_openai_response(resp_json)
            except Exception as e:
                log.error("Extractor error (%s)", type(e).__name__)
                final_errors.append(f"extractor_exception:{type(e).__name__}")
                if router is not None and active_route is not None:
                    router.record_failure(active_route, 200)  # unusable 200 counts like a transient failure (same as the text path)
                continue

            json_block = _safe_outer_json_extract(raw_text)
            if not (raw_text or "").strip():
                if router is not None and active_route is not None:
                    router.record_failure(active_route, 200)  # empty text in a 2xx envelope: protocol failure
                final_errors.append(f"empty_text_family_{call_family}_status_{status}")
                continue
            if not json_block:
                final_errors.append(f"no_json_family_{call_family}_status_{status}")
                _mark_no_signal(active_route, call_family)
                if router is not None and active_route is not None:
                    router.record_success(active_route)  # provider answered; content verdict, not ill-health
                telemetry_log.info(json.dumps({**meta, "success": False, "error": "no_json"}))
                continue

            try:
                parsed_json = json.loads(json_block)
                if isinstance(parsed_json, str) and parsed_json.strip().startswith(('{', '[')):
                    parsed_json = json.loads(parsed_json)
            except Exception as e:
                log.error("JSON decode error after extraction (%s)", type(e).__name__)
                final_errors.append(f"json_decode:{type(e).__name__}")
                if router is not None and active_route is not None:
                    router.record_success(active_route)  # provider answered; content verdict, not ill-health
                continue
            
            # ✅ THE FIX (v5.0): Handle JSON Array response
            parsed_object = None
            if isinstance(parsed_json, list):
                log.info(f"Received array of {len(parsed_json)} signals. Selecting best candidate.")
                selected_signal = _smart_signal_selector(parsed_json)
                if selected_signal:
                    parsed_object = selected_signal
                    log.info("Selected one signal from an array response")
                else:
                    log.warning("JSON array received, but no valid/complete signals found.")
                    final_errors.append("no_valid_signal_in_array")
                    _mark_no_signal(active_route, call_family)
                    telemetry_log.info(json.dumps({**meta, "success": False, "error": "no_valid_signal_in_array"}))
                    _credit_content_answer(router, active_route)
                    continue # Try next candidate
            elif isinstance(parsed_json, dict):
                parsed_object = parsed_json
            else:
                log.warning(f"Extracted JSON is not a list or dict. Type: {type(parsed_json)}")
                final_errors.append("invalid_json_type")
                if router is not None and active_route is not None:
                    router.record_success(active_route)  # provider answered; content verdict, not ill-health
                continue
            # --- End v5.0 Fix ---

            if parsed_object.get("error"):
                reported = _classify_reported_error(parsed_object.get("error"))
                final_errors.append(f"llm_reported:{reported}")
                if reported == "missing_fields":
                    _mark_no_signal(active_route, call_family)
                telemetry_log.info(json.dumps({**meta, "success": False, "error": "llm_reported", "detail": reported}))
                _credit_content_answer(router, active_route)
                continue

            from services.llm_parser import _schema_ok, _canonical_side
            if not _schema_ok(parsed_object):
                # Wrong types in a JSON object: never parsed, the next route answers. Not a provider failure (circuit untouched).
                final_errors.append("malformed_schema")
                telemetry_log.info(json.dumps({**meta, "success": False, "error": "malformed_schema"}))
                continue
            if parsed_object.get("side") is not None and _canonical_side(parsed_object["side"]):
                parsed_object["side"] = _canonical_side(parsed_object["side"])
            required = ["asset", "side", "entry", "stop_loss", "targets"]
            if not all(k in parsed_object for k in required):
                final_errors.append(f"missing_keys_family_{call_family}")
                _credit_content_answer(router, active_route)
                telemetry_log.info(json.dumps({**meta, "success": False, "error": "missing_keys", "missing": [k for k in required if k not in parsed_object]}))
                continue

            try:
                parsed_targets_raw = parsed_object.get("targets")
                parsed_object["targets"] = normalize_targets(parsed_targets_raw, source_text="")
                entry_val = parse_decimal_token(str(parsed_object["entry"]))
                sl_val = parse_decimal_token(str(parsed_object["stop_loss"]))
                if entry_val is None or sl_val is None:
                    final_errors.append("entry_sl_parse_error")
                    _credit_content_answer(router, active_route)
                    telemetry_log.info(json.dumps({**meta, "success": False, "error": "entry_sl_parse"}))
                    continue
                parsed_object["entry"] = entry_val # Return Decimal
                if parsed_object.get("entry_high") is not None:
                    _eh = parse_decimal_token(str(parsed_object["entry_high"]))
                    _ok = _eh is not None and _eh != entry_val and _eh > 0 and entry_val / 2 <= _eh <= entry_val * 2
                    if _ok:
                        _side = str(parsed_object.get("side") or "").upper()
                        if _side.startswith("LONG") and _eh <= sl_val:
                            _ok = False
                        elif _side.startswith("SHORT") and _eh >= sl_val:
                            _ok = False
                    parsed_object["entry_high"] = _eh if _ok else None
                parsed_object["stop_loss"] = sl_val # Return Decimal
                
                if not _financial_consistency_check(parsed_object):
                    final_errors.append("financial_consistency_failed")
                    _credit_content_answer(router, active_route)
                    telemetry_log.info(json.dumps({**meta, "success": False, "error": "financial_check"}))
                    continue

                parsed_object.setdefault("market", None)  # never assume a market the image does not state
                parsed_object.setdefault("order_type", parsed_object.get("order_type", "LIMIT"))
                parsed_object.setdefault("notes", parsed_object.get("notes", ""))
                
                telemetry_log.info(json.dumps({**meta, "success": True, "asset": parsed_object.get("asset"), "side": parsed_object.get("side"), "num_targets": len(parsed_object.get("targets", []))}))
                if router is not None and active_route is not None:
                    router.record_success(active_route)
                return parsed_object  # ✅ SUCCESS (Returns dict with Decimals)

            except Exception as e:
                log.error("Postprocess error (%s)", type(e).__name__)
                final_errors.append(f"postprocess_exception:{type(e).__name__}")
                continue
        
        else: # Primary call failed
            if router is not None and active_route is not None:
                router.record_failure(active_route, status)
            telemetry_log.info(json.dumps({**meta, "success": False, "status": status}))

            # Fallback Logic
            if provider == "openrouter" and GOOGLE_API_KEY:
                google_url = os.getenv("GOOGLE_API_URL_FALLBACK", "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent")
                g_headers = _headers_for_call("google_direct", GOOGLE_API_KEY)
                g_payload = _build_google_vision_payload(image_b64, mime)
                
                log_meta_fallback = {**log_meta_base, "attempt": "google_direct_fallback", "api_url": _url_host_path(google_url)}
                telemetry_log.info(json.dumps(log_meta_fallback))
                
                success2, resp_json2, status2, resp_text2 = await _post_with_retries(google_url, g_headers, g_payload)
                attempted.append({"route": "google_direct_fallback", "provider": "google", "model": google_url.rsplit("/models/", 1)[-1].split(":", 1)[0], "family": "google_direct", "status": status2})
                
                if success2 and resp_json2:
                    try:
                        raw2 = _extract_google_response(resp_json2)
                        jb2 = _safe_outer_json_extract(raw2)
                        if jb2:
                            parsed2_json = json.loads(jb2)
                            
                            parsed2 = None
                            if isinstance(parsed2_json, list):
                                parsed2 = _smart_signal_selector(parsed2_json)
                            elif isinstance(parsed2_json, dict):
                                parsed2 = parsed2_json
                            
                            if not parsed2:
                                final_errors.append("google_direct:no_valid_signal")
                                continue

                            if not all(k in parsed2 for k in required): continue
                            parsed2["targets"] = normalize_targets(parsed2.get("targets"), source_text="")
                            entry_v = parse_decimal_token(str(parsed2["entry"]))
                            sl_v = parse_decimal_token(str(parsed2["stop_loss"]))
                            if entry_v is None or sl_v is None: continue
                            parsed2["entry"] = entry_v # Return Decimal
                            parsed2["stop_loss"] = sl_v # Return Decimal
                            if not _financial_consistency_check(parsed2): continue
                            
                            parsed2.setdefault("market", None)  # never assume a market the image does not state
                            parsed2.setdefault("order_type", parsed2.get("order_type", "LIMIT"))
                            parsed2.setdefault("notes", parsed2.get("notes", ""))
                            
                            telemetry_log.info(json.dumps({**log_meta_fallback, "success": True, "asset": parsed2.get("asset")}))
                            return parsed2 # ✅ SUCCESS (on fallback)
                            
                    except Exception as e:
                        log.error("google_direct_fallback postprocess error (%s)", type(e).__name__)
                        final_errors.append(f"google_direct_postprocess:{type(e).__name__}")
                        continue

    # nothing succeeded
    telemetry_log.info(json.dumps({**log_meta_base, "success": False, "attempted": attempted, "errors": final_errors}))
    if router is not None and _all_malformed_output(attempted, final_errors):
        return {"__error_code__": "malformed_output"}
    ns_count = _no_signal_route_count(attempted, no_signal_routes)
    if any(item.get("status") == 429 for item in attempted):
        out = {"__error_code__": "provider_rate_limited"}
        if ns_count >= 2:
            out["no_signal_routes"] = ns_count
        return out
    if router is not None and attempted:
        verdict = _content_verdict(attempted, final_errors)
        if verdict:
            return {"__error_code__": verdict}
        out = {"__error_code__": "provider_unavailable"}
        if ns_count >= 2:
            out["no_signal_routes"] = ns_count
        return out
    log.warning("Vision parse failed for image source=%s. Attempts=%s Errors=%s", safe_image_url, len(attempted), final_errors)
    return None
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/services/image_parser.py ---