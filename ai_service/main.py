#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/main.py ---
# File: ai_service/main.py
# Version: 3.1.0 (v5.1 Engine Refactor)
# ✅ THE FIX: (Protocol 1) تحديث للتعامل مع Decimals من v5.1 Engine.
#    - 1. (MAINTAIN) الحفاظ على "الفصل" (Decoupled) - لا يوجد اتصال بقاعدة البيانات.
#    - 2. (NEW) إضافة دالة `_serialize_data_for_response` لتحويل `Decimals`
#       التي يتم إرجاعها من `ParsingManager` إلى `strings` لـ JSON.
# 🎯 IMPACT: هذا الملف الآن يتوافق تمامًا مع مخرجات v5.1 Engine.

import logging
import os
import re
import json
from typing import Dict, Any, Optional, List # ✅ ADDED
from decimal import Decimal # ✅ ADDED
from fastapi import FastAPI, Request, HTTPException, status
from pydantic import ValidationError

# إعداد التسجيل
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
# httpx/httpcore INFO logs can include full Telegram file URLs. Keep only
# warnings/errors; application telemetry performs its own redaction.
for _http_logger_name in ("httpx", "httpcore"):
    logging.getLogger(_http_logger_name).setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# استيراد النماذج (Schemas) والمنسق (Manager)
from schemas import (
    ParseRequest, ParseResponse,
    ImageParseRequest,
    ParsedDataResponse,
    ChartLevelsData,
)
from services.parsing_manager import ParsingManager
from services.parsing_utils import redact_sensitive_url
from services.provider_router import get_provider_router, router_enabled
from services.llm_parser import _side_verdict
from services.auth_guard import assert_boot_auth_policy, request_authorized
# ❌ REMOVED DB IMPORTS

# --- تهيئة التطبيق ---
app = FastAPI(
    title="CapitalGuard AI Parsing Service (Decoupled)",
    version="3.1.0", # ✅ Version bump
    description="خدمة مستقلة لتحليل وتفسير توصيات التداول (نص وصور) - بدون حالة DB."
)

@app.middleware("http")
async def _shared_secret_guard(request: Request, call_next):
    if not request_authorized(request.url.path, request.headers):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=401, content={"detail": "unauthorized"})
    return await call_next(request)


@app.on_event("startup")
async def startup_event():
    assert_boot_auth_policy()
    log.info("AI Parsing Service (Decoupled) is starting up...")
    if not os.getenv("LLM_API_KEY"):
        log.warning("LLM_API_KEY is not set. Legacy LLM/Vision fallback will be disabled.")
    if router_enabled():
        log.info("AI provider router enabled routes=%s", get_provider_router().public_status())
    log.info("AI Service startup complete.")

# --- نقاط النهاية (Endpoints) ---

def _declared_build_identity() -> Dict[str, Any]:
    # Same contract as Core build_identity (separate deployable, no shared
    # package): validated 40-hex commit or a named missing/invalid state;
    # the raw value is never echoed when invalid.
    raw = os.environ.get("RAILWAY_GIT_COMMIT_SHA")
    if raw is None or raw == "":
        return {"build_commit": None, "build_commit_state": "missing"}
    value = raw.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        return {"build_commit": None, "build_commit_state": "invalid"}
    return {"build_commit": value, "build_commit_state": "declared"}


@app.get("/health", status_code=status.HTTP_200_OK)
async def health_check():
    """نقطة نهاية للتحقق من صحة الخدمة."""
    return {"status": "ok", **_declared_build_identity()}


@app.get("/live", status_code=status.HTTP_200_OK)
async def liveness_check():
    """Liveness مستقل لا يفحص مزودًا خارجيًا ولا يسرّب إعدادات حساسة."""
    return {"status": "ok", "service": "ai-parsing", **_declared_build_identity()}


@app.get("/ready", status_code=status.HTTP_200_OK)
async def readiness_check():
    """Readiness يصف جاهزية الراوتر المحلي دون ادعاء ضمان مزود خارجي."""
    return {"status": "ok", "router_enabled": router_enabled(), **_declared_build_identity()}

# --- ✅ NEW (v3.1): Helper function to serialize Decimals ---
_VALUES_BASIS = frozenset({"STATED", "CHART"})
_MESSAGE_KINDS = frozenset({"SIGNAL", "ANALYSIS", "UPDATE", "CLOSED_REPORT", "TEST", "SHOWCASE", "TARGET_HIT"})
_ENTRY_KINDS = frozenset({"MARKET", "LIMIT", "ZONE", "LADDER"})
_EVENT_KINDS = frozenset({"INITIAL", "LIVE_UPDATE", "TARGET_HIT", "CLOSED"})


def _enum_or_none(value, allowed):
    v = str(value).strip().upper() if value not in (None, "", False) else None
    return v if v in allowed else None


def _serialize_data_for_response(data: Dict[str, Any]) -> Dict[str, Any]:
    """
    يحول البيانات المهيكلة (التي قد تحتوي على Decimal) إلى تنسيق الاستجابة (API Response).
    """
    if not data:
        return {}
    
    entry = data.get("entry")
    stop_loss = data.get("stop_loss")
    targets = data.get("targets", [])
    if targets is None:
        targets = []
    if not isinstance(targets, list) or any(not isinstance(t, dict) for t in targets):
        raise ValueError("targets must be a list of objects")

    # Same side contract as _classify_llm_output/_hydrate: a stated conflict
    # serializes as direction_conflicting, a malformed side is a validation
    # error -- neither is ever serialized as direction_missing.
    _kind, _side = _side_verdict(data.get("side"))
    _flag = data.get("side_conflict", False)
    if _kind == "malformed" or not isinstance(_flag, bool) or (_kind == "ok" and _flag):
        raise ValueError("side must be LONG/SHORT, a stated conflict, or absent")
    _side_conflict = _kind == "conflict" or (_kind == "missing" and _flag)
    _asset = str(data.get("asset")).strip() if data.get("asset") not in (None, "", False) else None
    _reasons = [r for r in (data.get("partial_reasons") or [])
                if r not in ("direction_missing", "direction_conflicting")]
    if _asset is None and "asset_missing" not in _reasons:
        _reasons.append("asset_missing")
    if _side is None:
        _reasons.append("direction_conflicting" if _side_conflict else "direction_missing")
    if any(isinstance(t, dict) and t.get("price") is None for t in targets) and "target_price_missing" not in _reasons:
        _reasons.append("target_price_missing")
    return {
        "asset": _asset,
        "side": _side,
        "partial_reasons": _reasons,
        "side_conflict": _side_conflict,
        "entry": str(entry) if entry is not None else None,
        "stop_loss": str(stop_loss) if stop_loss is not None else None,
        "entry_high": str(data.get("entry_high")) if data.get("entry_high") is not None else None,
        "entry_levels": [
            {"price": str(lv.get("price")),
             "weight_pct": str(lv.get("weight_pct")) if lv.get("weight_pct") is not None else None}
            for lv in (data.get("entry_levels") or []) if isinstance(lv, dict) and lv.get("price") is not None
        ] or None,
        "targets": [
            {
                "price": str(t.get("price")) if t.get("price") is not None else None,  # absent price stays absent, never "0"
                "close_percent": t.get("close_percent")
            } for t in targets
        ],
        "leverage": str(data.get("leverage")) if data.get("leverage") is not None else None,
        "market": _enum_or_none(data.get("market"), {"SPOT", "FUTURES"}),  # None when the source does not state it
        "order_type": data.get("order_type"),  # None unless the source states it: never a default (owner direction 2026-12-07)
        "order_type_evidence": (str(data.get("order_type_evidence")).strip() or None) if data.get("order_type_evidence") else None,
        "notes": data.get("notes"),
        "hold_target": data.get("hold_target") if isinstance(data.get("hold_target"), dict) else None,
        # Close-conditioned stop timeframe as the model read it ("1d", "4h", ...). The consumer verifies it against the post.
        "stop_close": str(data.get("stop_close")).strip().lower() if data.get("stop_close") not in (None, "", False) else None,
        "message_kind": _enum_or_none(data.get("message_kind"), _MESSAGE_KINDS),
        "entry_kind": _enum_or_none(data.get("entry_kind"), _ENTRY_KINDS),
        "event_kind": _enum_or_none(data.get("event_kind"), _EVENT_KINDS),
        "values_basis": _enum_or_none(data.get("values_basis"), _VALUES_BASIS),
    }

@app.post("/ai/parse", response_model=ParseResponse)
async def parse_trade_text(request: ParseRequest):
    """
    نقطة النهاية الرئيسية لتحليل *النص*.
    """
    log.info("Received text parse request user_id=%s chars=%s", request.user_id, len(request.text))
    manager = None
    result_dict = {}
    try:
        manager = ParsingManager(user_id=request.user_id, text=request.text, ai_only=request.ai_only,
                                 historical_study=request.historical_study, direct_historical_text=request.direct_historical_text)
        result_dict = await manager.analyze()
        
        if result_dict.get("status") == "success":
            # ✅ (v3.1) Serialize Decimals to strings for the response
            serialized_data = _serialize_data_for_response(result_dict.get("data"))
            return ParseResponse(
                status="success",
                data=ParsedDataResponse(**serialized_data),
                parser_path_used=result_dict.get("parser_path_used"),
                model_info=result_dict.get("model_info"),
                provider_usage=result_dict.get("provider_usage"),
            )
        else:
            if result_dict.get("error_code") == "provider_rate_limited":
                # Text path: rate limiting is carried through as a real 429 with the provider's own wait hint
                # when one was seen (Retry-After / retryDelay), so the caller rests for the real window instead
                # of a fixed 5s. Unavailable routes stay a plain 503.
                hint = result_dict.get("retry_after_seconds")
                try:
                    hint = int(hint) if hint is not None and float(hint) > 0 else None
                except (TypeError, ValueError):
                    hint = None
                # The measured usage of the failed request rides the error
                # too: a 429 that consumed provider attempts is still cost
                # Core must account, never an unmeasured send.
                usage_headers = {"Retry-After": str(hint) if hint else "5"}
                if isinstance(result_dict.get("provider_usage"), dict):
                    usage_headers["X-Provider-Usage"] = json.dumps(result_dict["provider_usage"])
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="AI provider is temporarily rate-limited; retry later.",
                    headers=usage_headers,
                )
            if result_dict.get("error_code") == "provider_unavailable":
                usage_headers = {"Retry-After": "5"}
                if isinstance(result_dict.get("provider_usage"), dict):
                    usage_headers["X-Provider-Usage"] = json.dumps(result_dict["provider_usage"])
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="AI provider routes are unavailable; retry later.",
                    headers=usage_headers,
                )
            return ParseResponse(
                status="error",
                error=result_dict.get("error", "Unknown error"),
                parser_path_used=result_dict.get("parser_path_used"),
                error_code=result_dict.get("error_code"),
                historical_target_observation=(result_dict.get("historical_target_observation") if request.historical_study else None),
                analysis=result_dict.get("analysis"),
                provider_usage=result_dict.get("provider_usage"),
            )

    except HTTPException:
        raise
    except (ValidationError, ValueError):
        # Serialization/validation after the provider answered must not
        # drop the measured usage of attempts already spent.
        log.error("Validation error during text parsing")
        return ParseResponse(
            status="error",
            error="تعذر التحقق من نتيجة التحليل.",
            parser_path_used="failed",
            error_code="validation_error",
            provider_usage=(result_dict.get("provider_usage")
                            or getattr(manager, "provider_usage", None)),
        )
    except Exception as exc:
        log.error("Unexpected error in /ai/parse endpoint type=%s", type(exc).__name__)
        usage = (getattr(exc, "provider_usage", None)
                 or result_dict.get("provider_usage")
                 or getattr(manager, "provider_usage", None))
        headers = ({"X-Provider-Usage": json.dumps(usage)}
                   if isinstance(usage, dict) else None)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AI parsing is temporarily unavailable.",
            headers=headers,
        )

@app.post("/ai/read_signal")
async def read_signal(request: Request):
    """Single-truth reader (admin evaluation). Off unless SINGLE_TRUTH_READER_ENABLED=1; returns the model JSON as is."""
    from services import single_truth_reader as reader
    if not reader.enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="disabled")
    try:
        body = await request.json()
        text = str(body.get("text") or "")
        feedback = body.get("feedback")
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="bad request")
    if not text.strip() or len(text) > 6000:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="bad text")
    try:
        result = await reader.read_once(text, str(feedback)[:2000] if feedback else None)
    except Exception as exc:
        usage = getattr(exc, "provider_usage", None)
        headers = ({"X-Provider-Usage": json.dumps(usage)}
                   if isinstance(usage, dict) else None)
        raise HTTPException(status_code=500, detail="reader_unavailable",
                            headers=headers) from None
    if result.get("error_code") == "provider_rate_limited":
        hint = result.get("retry_after_seconds") or 45.0
        headers = {"Retry-After": str(hint)}
        if isinstance(result.get("provider_usage"), dict):
            headers["X-Provider-Usage"] = json.dumps(result["provider_usage"])
        raise HTTPException(status_code=429, detail="provider_rate_limited",
                            headers=headers)
    return result

@app.post("/ai/chart_levels", response_model=ParseResponse)
async def chart_levels_eval(request: ImageParseRequest):
    """Lab/eval only (design v5 Part 3): run the chart-levels pass directly, independent of
    CHART_READING_ENABLED, so prod /parse_image stays byte-identical while the lab measures.
    Gated by CHART_EVAL_ENDPOINT_ENABLED (default off = 404, prod exposure exactly as today) and
    accepts only Telegram file hosts. Read-only: nothing is stored, no trade is touched."""
    from urllib.parse import urlparse
    from services import chart_levels_parser
    if os.getenv("CHART_EVAL_ENDPOINT_ENABLED", "0").lower() not in {"1", "true", "yes"}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    if (urlparse(str(request.image_url)).hostname or "").lower() != "api.telegram.org":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only Telegram file URLs are accepted.")
    try:
        result = await chart_levels_parser.parse_chart_levels(str(request.image_url))
    except HTTPException:
        raise
    except Exception as exc:
        log.error("chart-levels eval failed type=%s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="chart levels eval failed")
    if result.get("status") == "success":
        return ParseResponse(
            status="success",
            data=None,
            chart_levels=ChartLevelsData(**result["chart_levels"]),
            model_info=result.get("model_info"),
            parser_path_used="chart_levels",
        )
    return ParseResponse(
        status="error",
        error="No chart levels could be read from the image.",
        error_code=result.get("__error_code__"),
        parser_path_used="chart_levels",
    )


@app.post("/ai/parse_image", response_model=ParseResponse)
async def parse_trade_image(request: ImageParseRequest):
    """
    نقطة النهاية الرئيسية لتحليل *الصورة*.
    """
    log.info("Received image parse request for user %s, source=%s", request.user_id, redact_sensitive_url(request.image_url).split("/file/")[0])
    try:
        manager = ParsingManager(user_id=request.user_id, image_url=str(request.image_url), caption=getattr(request, "caption", None))
        result_dict = await manager.analyze_image()
        if result_dict.get("error_code") in {"provider_rate_limited", "provider_unavailable"}:
            headers = {"Retry-After": "5"}
            try:
                nsr = int(result_dict.get("no_signal_routes") or 0)
            except (TypeError, ValueError):
                nsr = 0
            if nsr >= 2:
                # Evidence for the bot's shortened honest verdict: >=2 independent routes read the image and found
                # no complete signal while every other route only failed busy (429/503). A count, never model text.
                headers["X-No-Signal-Routes"] = str(nsr)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "AI provider is temporarily rate-limited; retry later."
                    if result_dict.get("error_code") == "provider_rate_limited"
                    else "AI provider routes are unavailable; retry later."
                ),
                headers=headers,
            )

        if result_dict.get("status") == "success" and result_dict.get("chart_levels"):
            return ParseResponse(
                status="success", data=None,
                chart_levels=ChartLevelsData(**result_dict["chart_levels"]),
                model_info=result_dict.get("model_info"),
                parser_path_used=result_dict.get("parser_path_used"),
                analysis=result_dict.get("analysis"),
            )
        if result_dict.get("status") == "success":
            # ✅ (v3.1) Serialize Decimals to strings for the response
            serialized_data = _serialize_data_for_response(result_dict.get("data"))
            return ParseResponse(
                status="success",
                data=ParsedDataResponse(**serialized_data),
                parser_path_used=result_dict.get("parser_path_used")
            )
        else:
            return ParseResponse(
                status="error",
                error=result_dict.get("error", "Unknown error"),
                parser_path_used=result_dict.get("parser_path_used"),
                error_code=result_dict.get("error_code"),
                analysis=result_dict.get("analysis"),
            )

    except HTTPException:
        raise
    except (ValidationError, ValueError):
        log.error("Validation error during image parsing")
        return ParseResponse(
            status="error",
            error="تعذر التحقق من نتيجة تحليل الصورة.",
            parser_path_used="failed",
            error_code="validation_error"
        )
    except Exception as exc:
        log.error("Unexpected error in /ai/parse_image endpoint type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AI image parsing is temporarily unavailable."
        )
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/main.py ---