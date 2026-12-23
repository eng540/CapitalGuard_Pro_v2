#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/services/parsing_manager.py ---
# File: ai_service/services/parsing_manager.py
# Version: 3.1.0 (v5.1 Engine Refactor)
# ✅ THE FIX: (Protocol 1) تم تحديث هذا الملف ليتوافق مع v5.1.
#    - 1. (MAINTAIN) الحفاظ على منطق "الفصل" (Decoupled) - لا يوجد اتصال بقاعدة البيانات.
#    - 2. (NEW) هذا الملف يستدعي الآن `llm_parser` (v5.1) و `image_parser` (v5.1)
#       اللذين تم إصلاحهما بالكامل.
# 🎯 IMPACT: هذا يكمل ترقية `ai-service` إلى v5.1 Engine.

import logging
import time
from typing import Dict, Any, Optional
from decimal import Decimal

# ❌ REMOVED DB IMPORTS
# from database import session_scope
# from models import ParsingAttempt, ParsingTemplate, User

# استيراد المحللات (الآن v5.1)
from services import llm_parser
from services import image_parser
from services import chart_levels_parser

log = logging.getLogger(__name__)

# --- الخدمة الأساسية ---

class ParsingManager:
    """
    (v3.1.0 - Decoupled)
    يدير دورة حياة تحليل التوصية (بدون اتصال بقاعدة البيانات).
    """

    def __init__(self, user_id: int, text: Optional[str] = None, image_url: Optional[str] = None, ai_only: bool = False,
                 caption: Optional[str] = None, historical_study: bool = False, direct_historical_text: bool = False):
        self.text = text or ""
        self.image_url = image_url or ""
        self.caption = (caption or "").strip()
        self.user_id = user_id
        self.ai_only = bool(ai_only)
        self.historical_study = bool(historical_study and ai_only)
        self.direct_historical_text = bool(direct_historical_text and ai_only and not image_url)
        self.model_info: Optional[Dict[str, str]] = None
        self.start_time = time.monotonic()
        self.parser_path_used: str = "failed"
        self.template_id_used: Optional[int] = None
        self.parsed_data: Optional[Dict[str, Any]] = None
        self.error_code: Optional[str] = None
        self.no_signal_routes: int = 0  # vision: distinct routes that answered 2xx "no complete signal" (429/503 the rest)
        self.chart_levels: Optional[Dict[str, Any]] = None  # design v5 Part 3: chart-image level read, image-only, never a trade
        self.chart_model_info: Optional[Dict[str, str]] = None

    # ❌ REMOVED: _create_initial_attempt (DB logic)
    # ❌ REMOVED: _update_final_attempt (DB logic)

    async def analyze(self) -> Dict[str, Any]:
        """
        التنفيذ الكامل لعملية تحليل *النص*.
        Returns a dictionary with parsing results or error info.
        """
        
        required_keys = ['asset', 'side', 'entry', 'stop_loss', 'targets']

        # Stage 8 (owner 2026-12-22 19:52): no local interpreter decides a
        # reading. The regex parser is deleted; every text read is the AI
        # reader, and a provider failure is declared, never locally filled.
        self.ai_only = True
        self.parsed_data = None

        # --- الخطوة 2: المسار الذكي (LLM) ---
        if not self.parsed_data:
            log.info(f"User {self.user_id}: AI reader (ai_only, no local parser).")
            try:
                reader_context = {}
                if self.historical_study:
                    reader_context["historical_study"] = True
                if self.direct_historical_text:
                    reader_context["direct_historical_text"] = True
                llm_result = await llm_parser.parse_with_llm(self.text, **reader_context)
                if isinstance(llm_result, dict):
                    # Measured provider usage + the provider's own wait hint
                    # travel with every outcome; dropping them here left
                    # Core with unknown cost and a fixed 5s Retry-After.
                    self.provider_usage = llm_result.pop("__provider_usage__", None)
                    self.retry_after_seconds = llm_result.get("retry_after_seconds")
                if self.historical_study and isinstance(llm_result, dict) and "__historical_target_observation__" in llm_result:
                    return {"status": "error", "error_code": "historical_target_observation", "parser_path_used": "llm",
                            "provider_usage": getattr(self, "provider_usage", None),
                            "historical_target_observation": llm_result["__historical_target_observation__"]}
                if llm_result and llm_result.get("__error_code__"):
                    self.error_code = llm_result["__error_code__"]
                    self.analysis = llm_result.get("__analysis__")
                    self.parser_path_used = self.error_code
                    self.parsed_data = None
                elif llm_result:
                    _mi = llm_result.pop("__model_info__", None)
                    if isinstance(_mi, dict):
                        self.model_info = {str(k): str(v) for k, v in _mi.items()}
                    if any(llm_result.get(k) not in (None, "", []) for k in required_keys):
                        # A partial reading is saved as partial (missing fields stay null and are named
                        # downstream); it is never discarded whole for lacking one element.
                        self.parser_path_used = "llm"
                        self.parsed_data = llm_result
                    else:
                         log.error(f"LLM result for user {self.user_id} carried no plan fields. Failing.")
                         self.parser_path_used = "failed"
                         self.parsed_data = None
                else:
                    self.parser_path_used = "failed"
                    self.parsed_data = None
            except Exception as e:
                # An unexpected exception is a service failure, not "no signal": give it a code (type-only log).
                if getattr(e, "provider_usage", None) is not None:
                    self.provider_usage = e.provider_usage
                log.error("LLM parser failed unexpectedly (%s)", type(e).__name__)
                self.error_code = "llm_unexpected"
                self.parser_path_used = "failed"
                self.parsed_data = None

        if not self.parsed_data:
            self.parser_path_used = "failed"

        # --- الخطوة 3: التحديث النهائي والرد ---
        latency_ms = int((time.monotonic() - self.start_time) * 1000)

        if self.parsed_data:
            return {
                "status": "success",
                "data": self.parsed_data, # (يحتوي على Decimals)
                "parser_path_used": self.parser_path_used,
                "latency_ms": latency_ms,
                "error_code": self.error_code,
                "analysis": getattr(self, "analysis", None),
                "model_info": self.model_info,
                "provider_usage": getattr(self, "provider_usage", None),
            }
        else:
            return {
                "status": "error",
                "error": (
                    "AI provider is temporarily rate-limited; retry later."
                    if self.error_code == "provider_rate_limited"
                    else "AI provider routes are unavailable; retry later."
                    if self.error_code == "provider_unavailable"
                    else "Could not recognize a valid trade signal."
                ),
                "parser_path_used": self.parser_path_used,
                "latency_ms": latency_ms,
                "error_code": self.error_code,
                "analysis": getattr(self, "analysis", None),
                "provider_usage": getattr(self, "provider_usage", None),
                "retry_after_seconds": getattr(self, "retry_after_seconds", None),
            }

    async def analyze_image(self) -> Dict[str, Any]:
        """
        التنفيذ الكامل لعملية تحليل *الصورة*.
        """
        required_keys = ['asset', 'side', 'entry', 'stop_loss', 'targets']

        # --- الخطوة 1: المسار الذكي (Vision) ---
        log.info(f"User {self.user_id}: Starting Vision model parse.")
        try:
            vision_result = await image_parser.parse_with_vision(self.image_url, caption=self.caption)
            
            if vision_result and vision_result.get("__error_code__"):
                self.error_code = vision_result["__error_code__"]
                self.analysis = vision_result.get("__analysis__")
                self.parser_path_used = self.error_code
                self.parsed_data = None
                try:
                    self.no_signal_routes = int(vision_result.get("no_signal_routes") or 0)
                except (TypeError, ValueError):
                    self.no_signal_routes = 0
            elif vision_result:
                if all(k in vision_result for k in required_keys) and vision_result.get("targets"):
                    self.parser_path_used = "vision"
                    self.parsed_data = vision_result # (يحتوي على Decimals)
                else:
                    log.error(f"Vision result for user {self.user_id} was incomplete. Failing.")
                    self.parser_path_used = "failed"
                    self.parsed_data = None
            else:
                self.parser_path_used = "failed"
                self.parsed_data = None
        except Exception as e:
            log.error("Vision parser failed unexpectedly (%s)", type(e).__name__)
            self.parser_path_used = "failed"
            self.parsed_data = None

        # --- Chart-levels second pass (design v5 Part 3) ---
        # Deterministic trigger: the strict parse ended in the structured `no_signal` content verdict.
        if not self.parsed_data and self.error_code in ("no_signal", "non_trade_analysis") and chart_levels_parser.chart_reading_enabled():
            try:
                chart = await chart_levels_parser.parse_chart_levels(self.image_url)
            except Exception as exc:
                log.warning("chart-levels pass failed unexpectedly (%s)", type(exc).__name__)
                chart = {}
            if chart.get("status") == "success":
                self.chart_levels = chart.get("chart_levels")
                self.chart_model_info = chart.get("model_info")
                self.parser_path_used = "chart_levels"

        if not self.parsed_data and not self.chart_levels:
            self.parser_path_used = "failed"

        # --- الخطوة 2: التحديث النهائي والرد ---
        latency_ms = int((time.monotonic() - self.start_time) * 1000)

        if self.parsed_data:
            return {
                "status": "success",
                "data": self.parsed_data, # (يحتوي على Decimals)
                "parser_path_used": self.parser_path_used,
                "latency_ms": latency_ms,
                "error_code": self.error_code,
            }
        elif self.chart_levels:
            # Image-only chart levels: never ParsedData, never a trade. The bot keeps this needs-review.
            return {
                "status": "success",
                "data": None,
                "chart_levels": self.chart_levels,
                "model_info": self.chart_model_info,
                "parser_path_used": self.parser_path_used,
                "latency_ms": latency_ms,
                "error_code": self.error_code,
                # A conditional-analysis verdict must survive a successful
                # chart-levels pass, or the review card disappears exactly
                # when levels were read (reviewer blocker, phase 10).
                "analysis": getattr(self, "analysis", None),
            }
        else:
            return {
                "status": "error",
                "error": (
                    "AI provider is temporarily rate-limited; retry later."
                    if self.error_code == "provider_rate_limited"
                    else "AI provider routes are unavailable; retry later."
                    if self.error_code == "provider_unavailable"
                    else "Could not recognize a valid trade signal from the image."
                ),
                "parser_path_used": self.parser_path_used,
                "latency_ms": latency_ms,
                "error_code": self.error_code,
                "analysis": getattr(self, "analysis", None),
                "no_signal_routes": self.no_signal_routes,
            }
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/services/parsing_manager.py ---