#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/schemas.py ---
# File: ai_service/schemas.py
# Version: 2.1.0 (v5.1 Engine Compatible)
# ✅ THE FIX: (Protocol 1) لا توجد تغييرات. هذا الملف متوافق بالفعل.
#    - `ParsedDataResponse` يتوقع `strings` للأسعار، وهو ما
#      تقوم دالة `_serialize_data_for_response` (في main.py) بإنشائه.
# 🎯 IMPACT: هذا الملف جاهز.

from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from typing import List, Optional, Dict, Any, Union, Literal

# --- نماذج الإدخال (Request Bodies) ---

class ParseRequest(BaseModel):
    """
    النموذج المتوقع للطلب القادم إلى /ai/parse (تحليل نصي)
    """
    text: str = Field(..., min_length=10, description="النص الخام للتوصية المعاد توجيهها")
    user_id: int = Field(..., description="المعرف الداخلي (DB ID) للمستخدم الذي قام بإعادة التوجيه")
    ai_only: bool = Field(True, description="Stage 8: the AI model is the only reader; the local regex parser is deleted and this flag can no longer select one")
    historical_study: bool = False
    direct_historical_text: bool = False  # reader context only; never source verification or action authority

class ImageParseRequest(BaseModel):
    """
    النموذج المتوقع للطلب القادم إلى /ai/parse_image (تحليل صور)
    """
    user_id: int = Field(..., description="المعرف الداخلي (DB ID) للمستخدم الذي قام بالرفع")
    image_url: HttpUrl = Field(..., description="رابط URL العام والمؤقت لصورة التوصية")
    caption: Optional[str] = Field(None, max_length=4000, description="Text posted with the image (same post); read together with it")

# ❌ REMOVED: CorrectionRequest
# ❌ REMOVED: TemplateSuggestRequest

# --- نماذج المخرجات (Response Bodies) ---

class TargetResponse(BaseModel):
    """
    نموذج الهدف (Target) في الرد.
    يتم إرجاع الأسعار كنصوص (strings) لضمان الدقة عند عبور JSON.
    """
    price: Optional[str] = None  # explicitly absent target price: never an invented zero, position kept
    close_percent: Optional[float] = None  # null = share not stated, never 0

class EntryLevelResponse(BaseModel):
    """One AI-carried entry level as written; weight_pct null = not stated, never completed locally."""
    price: str
    weight_pct: Optional[str] = None

class ParsedDataResponse(BaseModel):
    """
    البيانات المهيكلة التي يتم إرجاعها عند نجاح التحليل.
    """
    asset: Optional[str] = None  # partial reading: absent stays absent, named in partial_reasons
    side: Optional[str] = None
    entry: Optional[str] = None   # null only for a market entry (entry_kind MARKET): the bot fills the post-time candle price
    stop_loss: Optional[str] = None  # genuine direct historical reading may explicitly lack a stop
    entry_high: Optional[str] = None
    entry_levels: Optional[List[EntryLevelResponse]] = None  # LADDER levels as the AI reading carries them
    targets: List[TargetResponse]
    leverage: Optional[str] = None
    market: Optional[str] = None
    order_type: Optional[str] = None
    order_type_evidence: Optional[str] = None  # exact source words naming order_type; consumer validates
    notes: Optional[str] = None
    hold_target: Optional[dict] = None
    stop_close: Optional[str] = None
    # Meaning fields read by the model (additive; consumers validate them against the text, never trust them blindly).
    message_kind: Optional[str] = None   # SIGNAL | ANALYSIS | UPDATE | CLOSED_REPORT | TEST | SHOWCASE | TARGET_HIT
    entry_kind: Optional[str] = None     # MARKET | LIMIT | ZONE | LADDER
    event_kind: Optional[str] = None     # INITIAL | LIVE_UPDATE | TARGET_HIT | CLOSED
    values_basis: Optional[str] = None   # STATED (numbers written in the post) | CHART (levels read off a chart the post shows)
    partial_reasons: List[str] = []  # direction_missing | direction_conflicting | asset_missing | target_price_missing
    side_conflict: bool = False

class ChartLevelItem(BaseModel):
    """مستوى سعري مقروء من صورة شارت (تصميم v5 الجزء 3). مصدره صورة دائمًا ولا يبني صفقة."""
    price: str
    role: str  # entry | stop_loss | target | unknown
    level_class: str  # LABELED | PRICE_TAGGED

class ChartLevelsData(BaseModel):
    kind: str = "chart_levels"
    asset: Optional[str] = None
    levels: List[ChartLevelItem] = []
    source: str = "image"
    dual_read: bool = True
    independent_routes: bool = False  # True only when the two reads used different routes

class HistoricalStudyTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unit: Literal["PRICE", "PRICE_MOVE_PCT"]
    value: str = Field(max_length=40)


class HistoricalTargetObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset: str = Field(max_length=24)
    side: Literal["LONG", "SHORT"]
    market: Literal["SPOT", "FUTURES"]
    entry: str = Field(max_length=40)
    stop_state: Literal["ABSENT", "STATED"]
    stop_loss: Optional[str] = Field(default=None, max_length=40)
    targets: List[HistoricalStudyTarget] = Field(min_length=1, max_length=16)


class ParseResponse(BaseModel):
    """
    الرد القياسي لنقطة النهاية /ai/parse أو /ai/parse_image
    """
    status: str # "success" or "error"
    data: Optional[ParsedDataResponse] = None
    # ❌ REMOVED: attempt_id
    parser_path_used: Optional[str] = None # 'regex', 'llm', 'vision', 'failed'
    error: Optional[str] = None
    error_code: Optional[str] = None
    model_info: Optional[Dict[str, Any]] = None  # {provider, model, route} when flat; nested {first, second, independent} for chart dual-reads
    historical_target_observation: Optional[HistoricalTargetObservation] = None
    chart_levels: Optional[ChartLevelsData] = None  # image-only levels read; present only when data is None
    analysis: Optional[Dict[str, Any]] = None  # conditional-analysis understanding (asset/condition/summary); never a trade input
    # Measured provider usage for this request: {provider_calls,
    # prompt/completion/total_tokens, cost, currency, usage_complete,
    # cost_complete, unavailable_reason}; unreported parts are null with a
    # named reason, never estimated. Present on success and error alike.
    provider_usage: Optional[Dict[str, Any]] = None

# ❌ REMOVED: CorrectionResponse
# ❌ REMOVED: TemplateSuggestResponse
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: ai_service/schemas.py ---