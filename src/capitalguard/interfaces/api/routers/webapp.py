#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/api/routers/webapp.py ---
# File: src/capitalguard/interfaces/api/routers/webapp.py
# Version: v2.4.0-ANALYTICS-FIX
# ✅ THE FIX: Restored and implemented 'get_signal_details' endpoint.
# 🎯 IMPACT: Fixes the "Open Analytics" button error in Telegram.

import logging
import json
import hmac
import re
import time
import hashlib
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import List, NoReturn, Optional, Dict, Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request, HTTPException, BackgroundTasks, Header, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import exists, func, select, text, tuple_
from sqlalchemy.orm import selectinload

from capitalguard.application.display_presentation import (
    arabic_event_label, arabic_mode_label, is_owner_only_event, is_plan_event,
    plan_event_clock, qualified_display_ref,
)
from capitalguard.domain.scalar_crossing import scalar_event_clock
from capitalguard.config import get_r5_observation_status, settings
from capitalguard.interfaces.api.workspace_worker import (
    WorkspaceReadBusy, run_historical_outcome_db_read, run_workspace_db_read, workspace_db_command, workspace_db_read,
)
from capitalguard.infrastructure.db.uow import independent_read_session, session_scope
from capitalguard.infrastructure.db.repository import UserRepository, ChannelRepository, RecommendationRepository, user_trade_market
from capitalguard.interfaces.telegram.parsers import parse_targets_list
from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.channel_post_edit_audit import ALERT as POST_EDIT_ALERT
from capitalguard.application.services.personal_alert_receipts import mark_personal_alert_read, read_personal_alert_receipts
from capitalguard.application.services.recommendation_record import (
    REFUSAL_AR as RECORD_REFUSAL_AR, RecordLayerRefused, read_recommendation_record,
    record_access_plan,
)
from capitalguard.application.services.analyst_workspace_read import read_analyst_workspace
from capitalguard.application.services.closed_results_archive import (ArchiveUnavailable, read_closed_results_archive,
    read_closed_result_evidence)
from capitalguard.application.services.recorded_trade_chart_result import recorded_trade_chart_result
from capitalguard.application.services.user_trade_command_outcome import TradeCommandAction, read_user_trade_command_outcome
from capitalguard.application.services.channel_following import StaleChannelFollowing, list_channel_following, set_channel_following
from capitalguard.application.services.price_service import PriceService
from capitalguard.application.services.trade_service import TradeService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
from capitalguard.application.services.authorized_analyst_dossier import DOSSIER_PROOF_REF, _actual_publication
from capitalguard.application.services.summary_contract import _record_result, classify_record
from capitalguard.infrastructure.db.models.channel_catalog import ChannelCatalog
from capitalguard.infrastructure.db.plan_projection import (
    is_scalar_recommendation_projection, owned_personal_scalar_user_trade, scalar_recommendation_projection, scalar_user_trade_projection,
)
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX, is_native_spot_paper_revision
from capitalguard.application.services import owner_controls
from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
from capitalguard.application.services.historical_signal_query_service import HistoricalSignalQueryService
from capitalguard.application.services.historical_web_intake_identity import is_historical_web_intake_key
from capitalguard.application.services.historical_web_intake_service import HistoricalWebIntakeError, HistoricalWebIntakeService
from capitalguard.application.services.historical_trust_release_service import HistoricalTrustReleaseService
from capitalguard.application.services.creation_service import RecommendationValidationError
from capitalguard.application.services.market_data_service import (
    CURRENT_RECOMMENDATION_VENUE, RecommendationVenueSymbolRejected, require_recommendation_venue_symbol,
)
from capitalguard.application.services.web_venue_quote import resolve_web_venue_quote
from capitalguard.application.services.web_command_service import WebCommandError, WebCommandService, WebConfirmationPending, WebMarketPreviewAlreadyUsed, WebMarketReviewChanged, WebTradeAttemptConflict, WebTradeAttemptRefused, WebTradeAttemptUnconfirmed
from capitalguard.interfaces.telegram.helpers import _to_decimal
from capitalguard.domain.entities import UserType
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.domain.recommendation_chart import chart_plan
from capitalguard.application.services.recommendation_chart_market import chart_market
from capitalguard.infrastructure.db.models import AnalystProfile, Channel, HistoricalImportBatch, HistoricalSignalEvent, PublicationDelivery, PublishedMessage, Recommendation, RecommendationEvent, RecommendationStatusEnum, User, UserTrade, WebCommandAudit
from capitalguard.infrastructure.market.symbol_catalog import SymbolCatalog
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webapp", tags=["WebApp"])

def _safe_validation_message(exc: BaseException) -> str:
    """Only this service's own static validation texts reach the client.

    A bare ValueError/KeyError/RuntimeError may carry upstream text and is not
    an allowlist; it becomes a static message and a typed log.
    """
    if isinstance(exc, RecommendationValidationError):
        return str(exc)
    log.warning("Web validation error mapped to static (%s)", type(exc).__name__)
    return "Invalid recommendation request"


TRADER_RECOMMENDATION_SCHEMA_VERSION = "2026-08-21.2"
ANALYST_ASSET_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT")

# --- Models ---
class MarketEntryBand(BaseModel):
    min: str = Field(pattern=r"^[0-9]{1,24}(?:\.[0-9]{1,24})?$")
    max: str = Field(pattern=r"^[0-9]{1,24}(?:\.[0-9]{1,24})?$")


class WebEntryPlanLeg(BaseModel):
    price: str = Field(pattern=r"^[0-9]{1,24}(?:\.[0-9]{1,24})?$")
    # Stated share literal at 0.01% precision; null = never stated, kept
    # distinct from an explicit written 0 all the way to Core refusal.
    share: str | None = Field(default=None, pattern=r"^[0-9]{1,3}(?:\.[0-9]{1,2})?$")


class WebEntryPlan(BaseModel):
    mode: str = Field(pattern=r"^(zone|weighted)$")
    price: str | None = Field(default=None, pattern=r"^[0-9]{1,24}(?:\.[0-9]{1,24})?$")
    price_to: str | None = Field(default=None, pattern=r"^[0-9]{1,24}(?:\.[0-9]{1,24})?$")
    rows: List[WebEntryPlanLeg] | None = None


class WebAppSignal(BaseModel):
    initData: Optional[str] = None
    actor_telegram_id: Optional[int] = None
    asset: str
    side: str
    market: str
    order_type: str
    entry: float
    reviewed_market_entry: str | None = None
    market_entry_band: MarketEntryBand | None = None  # deprecated; rejected rather than silently reinterpreted
    market_slippage_pct: str | None = None
    stop_loss: Decimal
    targets_raw: str
    notes: Optional[str] = None
    valid_until: Optional[str] = None  # analyst pending validity, ISO with timezone
    leverage: Optional[str] = None  # no silent default: Futures only, explicit integer 1..125, else none
    channel_ids: List[int] = []
    entry_plan: WebEntryPlan | None = None
    paper_only: bool | None = None  # Input claim is explicitly refused; Core decides the mode.


class AnalystRecommendationConfirm(WebAppSignal):
    idempotency_key: str | None = None  # accepted for older clients; Core keys the write by preview
    preview_token: str | None = Field(default=None, max_length=1024)


class RecommendationAttemptRequest(BaseModel):
    initData: str | None = None
    actor_telegram_id: int | None = None
    attempt_ref: str = Field(pattern=r"^preview-v1-[0-9a-f]{64}$")


class LegacyWebAppSignal(AnalystRecommendationConfirm):
    pass


class UserTradeCloseCommand(BaseModel):
    actor_telegram_id: int
    idempotency_key: str


class UserTradePartialCloseCommand(UserTradeCloseCommand):
    close_percent: Decimal


class UserTradeEntryUpdateCommand(UserTradeCloseCommand):
    entry: Decimal


class UserTradeOutcomeRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    actor_telegram_id: int = Field(gt=0)
    public_ref: str = Field(min_length=1, max_length=80)
    action: TradeCommandAction
    review_value: Decimal | None = Field(default=None, gt=0)
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$")

    @model_validator(mode="after")
    def require_applicable_review_value(self):
        if (self.action in ("partial", "entry")) != (self.review_value is not None):
            raise ValueError("Supply the exact review value only for partial close or pending entry")
        return self


class UserTradeCancelCommand(BaseModel):
    actor_telegram_id: int
    idempotency_key: str


class TelegramSessionVerification(BaseModel):
    init_data: str


class OwnerReviewCommand(BaseModel):
    actor_telegram_id: int
    batch_id: int
    approved: bool
    note: Optional[str] = None
    reviewed_snapshot: str | None = Field(default=None, max_length=64)
    idempotency_key: str


class EvidenceIngestCommand(BaseModel):
    actor_telegram_id: int
    batch_id: int
    idempotency_key: str


class HistoricalBinanceReplayCommand(BaseModel):
    actor_telegram_id: int
    signal_id: int
    start: datetime
    end: datetime
    interval: str = "1m"
    limit: int = 1500
    idempotency_key: str


class HistoricalBatchBinanceReplayCommand(BaseModel):
    actor_telegram_id: int
    batch_id: int
    idempotency_key: str


class HistoricalG6ReplayCommand(BaseModel):
    actor_telegram_id: int
    signal_id: int
    idempotency_key: str

class HistoricalReplayRetryCommand(BaseModel):
    actor_telegram_id: int
    receipt_id: int
    idempotency_key: str


class ContinuumHandoffDecisionCommand(BaseModel):
    actor_telegram_id: int
    signal_id: int
    consent_given: bool
    idempotency_key: str


class ContinuumHandoffExecuteCommand(ContinuumHandoffDecisionCommand):
    pass


class ContinuumActivationCommand(BaseModel):
    actor_telegram_id: int
    idempotency_key: str


class HistoricalDraftMaterializationCommand(BaseModel):
    actor_telegram_id: int
    draft_id: int
    idempotency_key: str


class HistoricalWebIntakeItem(BaseModel):
    item_key: Optional[str] = None
    raw_text: Optional[str] = None
    source_chat_id: Optional[int] = None
    source_message_id: Optional[int] = None
    source_message_revision: int = 0
    source_message_timestamp: Optional[datetime] = None
    source_reply_to_message_id: Optional[int] = None
    source_uri: Optional[str] = None
    source_origin_type: Optional[str] = None
    related_item_key: Optional[str] = None
    media: Optional[Dict[str, Any]] = None


class HistoricalWebIntakeCommand(BaseModel):
    actor_telegram_id: int
    source_kind: str = "MANUAL_ADMIN_IMPORT"
    input_mode: str = "PASTE"
    items: List[HistoricalWebIntakeItem]
    is_partial: bool = False
    batch_label: Optional[str] = None
    idempotency_key: Optional[str] = None


class ChannelFollowingCommand(BaseModel):
    actor_telegram_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    following: bool = Field(strict=True)
    expected_version: str = Field(min_length=1, max_length=64)


class HistoricalIntakeOutcomeRequest(BaseModel):
    actor_telegram_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    operation_key: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class HistoricalItemCorrectionCommand(BaseModel):
    note: str | None = Field(default=None, max_length=240)
    actor_telegram_id: int
    item_id: int
    fields: Dict[str, Any]
    idempotency_key: str

# --- Helpers ---
class TelegramAuthRejectReason(str, Enum):
    """Bounded diagnostic codes for initData rejection logs.

    These fixed values are the only rejection detail ever logged: no raw
    exception text, initData, bot token or user payload may reach a record.
    """
    MISSING_HASH = "missing_hash"
    SIGNATURE_MISMATCH = "signature_mismatch"
    EXPIRED_INIT_DATA = "expired_init_data"
    MALFORMED_INIT_DATA = "malformed_init_data"


def _reject_telegram_auth(reason: TelegramAuthRejectReason) -> NoReturn:
    log.warning("Auth Error (%s)", reason.value)
    raise HTTPException(status_code=403, detail="Authentication Failed")


_TELEGRAM_HASH_FORMAT = re.compile(r"[0-9a-f]{64}")


def validate_telegram_data(init_data: str, bot_token: str) -> dict:
    if not bot_token:
        raise HTTPException(status_code=500, detail="Server Config Error")
    parsed_data = parse_qs(init_data)
    if 'hash' not in parsed_data:
        _reject_telegram_auth(TelegramAuthRejectReason.MISSING_HASH)
    hash_value = parsed_data.pop('hash')[0]
    data_check_string = "\n".join(f"{k}={v[0]}" for k, v in sorted(parsed_data.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    # Format gate: a hash that is not 64 lowercase hex could never match, and
    # compare_digest only accepts ASCII str. Verification itself is unchanged:
    # compare_digest remains the sole comparator for every in-format value.
    if not _TELEGRAM_HASH_FORMAT.fullmatch(hash_value):
        _reject_telegram_auth(TelegramAuthRejectReason.SIGNATURE_MISMATCH)
    if not hmac.compare_digest(calc_hash, hash_value):
        _reject_telegram_auth(TelegramAuthRejectReason.SIGNATURE_MISMATCH)
    try:
        _auth = int(parsed_data.get('auth_date', ['0'])[0])
    except (TypeError, ValueError):
        _reject_telegram_auth(TelegramAuthRejectReason.MALFORMED_INIT_DATA)
    # Extreme magnitudes are rejected by comparison alone (int/float compares
    # are exact and never overflow); the real-valued threshold is unchanged.
    _now = time.time()
    if _auth <= 0 or _auth > _now + 86400 or _now - _auth > 86400:   # replay window: Telegram issues fresh initData at each launch
        _reject_telegram_auth(TelegramAuthRejectReason.EXPIRED_INIT_DATA)
    try:
        user_data = json.loads(parsed_data['user'][0])
    except (KeyError, IndexError, TypeError, ValueError):
        _reject_telegram_auth(TelegramAuthRejectReason.MALFORMED_INIT_DATA)
    # The decoded user must be an object carrying a strict positive-integer
    # identity before any caller reads fields or the verifier reports success.
    if not isinstance(user_data, dict):
        _reject_telegram_auth(TelegramAuthRejectReason.MALFORMED_INIT_DATA)
    telegram_id = user_data.get("id")
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        _reject_telegram_auth(TelegramAuthRejectReason.MALFORMED_INIT_DATA)
    return user_data


def require_core_service_key(authorization: str | None = Header(default=None)) -> None:
    """Authorize server-to-server Web reads; never expose this key to a browser."""
    configured_key = settings.API_KEY
    if not configured_key:
        raise HTTPException(status_code=503, detail="Core service API key is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Core service authorization required")
    supplied_key = authorization.removeprefix("Bearer ").strip()
    if not supplied_key or not hmac.compare_digest(supplied_key, configured_key):
        raise HTTPException(status_code=403, detail="Core service authorization rejected")


def resolve_webapp_actor(payload: WebAppSignal, request: Request) -> int:
    """Resolve a Mini App actor or a server-authenticated Web actor inside Core."""
    init_data = (payload.initData or "").strip()
    if init_data:
        return int(validate_telegram_data(init_data, settings.TELEGRAM_BOT_TOKEN)["id"])
    require_core_service_key(request.headers.get("authorization"))
    if not isinstance(payload.actor_telegram_id, int) or payload.actor_telegram_id <= 0:
        raise HTTPException(status_code=422, detail="Authenticated Web actor is required")
    return payload.actor_telegram_id


class AnalystRoleAssignment(BaseModel):
    actor_telegram_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    target_telegram_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    idempotency_key: str


@router.post("/identity/analyst-assignment")
@workspace_db_command
def assign_web_analyst(command: AnalystRoleAssignment, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            return WebCommandService().assign_analyst(session, **command.model_dump())
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


class OwnerControlChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor_telegram_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    surface: str = Field(min_length=1, max_length=64)
    state: str = Field(pattern="^(open|restricted|paused)$")
    reason: str = Field(default="", max_length=500)


def _require_owner(session, telegram_id: int):
    user = UserRepository(session).find_by_telegram_id(telegram_id)
    if _workspace_role(user, telegram_id) != "admin":
        raise HTTPException(status_code=403, detail="Owner role required")
    return user


def _owner_control_unavailable(exc) -> HTTPException:
    return HTTPException(status_code=503, detail={
        "code": exc.code, "message": exc.message})


@router.get("/admin/owner-controls")
@workspace_db_read
def read_owner_controls(actor_telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        _require_owner(session, actor_telegram_id)
        try:
            return {"ok": True, "controls": owner_controls.list_controls(session)}
        except owner_controls.OwnerControlUnavailable as exc:
            raise _owner_control_unavailable(exc) from None


@router.post("/admin/owner-controls")
@workspace_db_command
def change_owner_control(command: OwnerControlChange, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        _require_owner(session, command.actor_telegram_id)
        try:
            control = owner_controls.set_control(
                session, command.surface, command.state, command.reason, command.actor_telegram_id)
        except owner_controls.OwnerControlUnavailable as exc:
            raise _owner_control_unavailable(exc) from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return {"ok": True, "control": control}


def _workspace_role(user, telegram_id: int) -> str:
    if user is None or not user.is_active:
        return "user"  # Existing Web identity tier: login only, no workspace.
    if str(telegram_id) == str(settings.TELEGRAM_ADMIN_CHAT_ID or ""):
        return "admin"
    return "analyst" if user.user_type == UserType.ANALYST else "trader"


def _require_workspace_actor(session, telegram_id: int, *, audit: bool = False, surface: str | None = None):
    """Authenticated workspace actor; identity/isolation unchanged.

    ``surface`` (or legacy ``audit=True`` = channel audit) checks the owner
    control for that surface: open to every workspace role by default, or
    restricted by the owner from the admin panel with a declared reason.
    """
    user = UserRepository(session).find_by_telegram_id(telegram_id)
    role = _workspace_role(user, telegram_id)
    if role == "user":
        raise HTTPException(status_code=403, detail="Workspace role required")
    key = surface or ("channel_audit" if audit else None)
    if key:
        try:
            control = owner_controls.effective(key, session)
        except owner_controls.OwnerControlUnavailable as exc:
            raise HTTPException(status_code=503, detail={
                "code": exc.code, "surface": key,
                "message": exc.message}) from None
        allowed = control["state"] == owner_controls.OPEN or (
            control["state"] == owner_controls.RESTRICTED
            and role in control["restricted_roles"])
        if not allowed:
            raise HTTPException(status_code=403, detail={
                "code": "SURFACE_RESTRICTED_BY_OWNER", "surface": key,
                "message": f"{control['label']} مقيد حالياً بقرار المالك: {control['reason']}"})
    return user


@router.get("/identity/workspace-role")
@workspace_db_read
def read_workspace_role(actor_telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        user = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        return {"ok": True, "role": _workspace_role(user, actor_telegram_id),
                "can_create_recommendation": bool(user and user.is_active and user.user_type == UserType.ANALYST)}


@router.post("/telegram/verify")
@workspace_db_read
def verify_telegram_session(payload: TelegramSessionVerification, request: Request):
    """Verify Mini App initData for the Web server without putting it in a URL."""
    require_core_service_key(request.headers.get("authorization"))
    init_data = payload.init_data.strip()
    if not init_data or len(init_data) > 10_000:
        raise HTTPException(status_code=422, detail="Telegram initData is required")
    user_data = validate_telegram_data(init_data, settings.TELEGRAM_BOT_TOKEN)
    telegram_id = user_data.get("id")
    if not isinstance(telegram_id, int) or telegram_id <= 0:
        raise HTTPException(status_code=403, detail="Telegram identity is invalid")
    with independent_read_session() as session:
        user = UserRepository(session).find_by_telegram_id(telegram_id)
        return {"ok": True, "telegram_id": telegram_id, "role": _workspace_role(user, telegram_id)}


def _qualified_ref(value: Any) -> str | None:
    """A stored qualified reference, or explicit absence (null).

    The one Arabic presenter decides: a manufactured stored value such as
    ``REC-42``/``legacy-42``/``#42`` is not a reference and becomes ``None``,
    never a weaker strip-only pass-through.
    """
    return qualified_display_ref(value)


def _serialize_live_position(entity: Any, live_price: float | None,
                             live_price_as_of: str | None = None,
                             live_price_source: str | None = None) -> dict[str, Any]:
    asset = getattr(getattr(entity, "asset", None), "value", getattr(entity, "asset", ""))
    side = getattr(getattr(entity, "side", None), "value", getattr(entity, "side", ""))
    _eff = effective_entry(entity)
    entry = _to_decimal(getattr(_eff, "value", _eff) or 0)
    stop_loss = _to_decimal(getattr(getattr(entity, "stop_loss", None), "value", 0))
    targets = []
    for target in getattr(getattr(entity, "targets", None), "values", []) or []:
        target_price = _to_decimal(getattr(target, "price", 0))
        targets.append({
            "price": float(target_price),
            "percent": getattr(target, "close_percent", 0),
            "hit": (side == "LONG" and live_price is not None and live_price >= float(target_price))
            or (side == "SHORT" and live_price is not None and live_price <= float(target_price)),
        })
    created_at = getattr(entity, "created_at", None)
    public_ref = _qualified_ref(getattr(entity, "public_ref", None))
    return {
        "id": int(getattr(entity, "id")),
        "public_ref": public_ref,
        "display_ref": public_ref,
        "asset": str(asset),
        "side": str(side),
        "market": str(getattr(entity, "market", "Futures")),
        "entry": float(entry),
        "stop_loss": float(stop_loss),
        "open_size_percent": float(getattr(entity, "open_size_percent", 100) or 100),
        "live_price": live_price,
        # The stamp of the observed price itself, never the wrapper's:
        # a fresh account snapshot must not rebase an old price.
        "live_price_as_of": live_price_as_of if live_price is not None else None,
        "live_price_source": live_price_source if live_price is not None else None,
        "pnl_live_pct": float(price_return_pct(entry, live_price, side)) if live_price is not None else 0.0,
        "status": str(getattr(entity, "unified_status", "WATCHLIST")),
        "source_type": "TRADER_LOG" if getattr(entity, "is_user_trade", False) else "ANALYST_RECOMMENDATION",
        "targets": targets,
        "protection": {
            "mode": getattr(entity, "profit_stop_mode", "NONE"),
            "active": bool(getattr(entity, "profit_stop_active", False)),
            "trailing_value": float(getattr(entity, "profit_stop_trailing_value", 0) or 0) if getattr(entity, "profit_stop_trailing_value", None) is not None else None,
            "break_even_after_profit_pct": float(getattr(entity, "break_even_after_profit_pct", 0) or 0) if getattr(entity, "break_even_after_profit_pct", None) is not None else None,
        },
        "created_at": created_at.isoformat() if created_at else None,
    }


def _serialize_trade_read_model(trade: UserTrade, *, is_admin: bool = False) -> dict[str, Any]:
    # Owner-only system events (2026-12-30 08:04) are dropped before
    # the timeline limit and serialization for a non-owner trader.
    visible = [event for event in (getattr(trade, "events", []) or [])
               if is_admin or not is_owner_only_event(event.event_type)]
    events = sorted(visible, key=lambda item: (item.event_timestamp, item.id), reverse=True)[:8]
    source = getattr(trade, "source_recommendation", None)
    public_ref = _qualified_ref(trade.public_ref)
    return {
        # `id` remains only as a temporary compatibility field for the existing
        # read-only Web client. New clients must use public_ref/display_ref.
        "id": int(trade.id),
        "entity_type": "USER_TRADE",
        "public_ref": public_ref,
        "display_ref": public_ref,
        "asset": trade.asset,
        "side": trade.side,
        "market": user_trade_market(trade),
        "entry": float(trade.entry),
        "stop_loss": float(trade.stop_loss),
        "open_size_percent": float(trade.open_size_percent),
        "targets": trade.targets or [],
        "status": getattr(trade.status, "value", str(trade.status)),
        "source_type": trade.source_type,
        "source": {
            "entity_type": "RECOMMENDATION",
            "public_ref": _qualified_ref(getattr(source, "public_ref", None)),
            "analyst_id": getattr(source, "analyst_id", None),
        } if source else None,
        "created_at": trade.created_at.isoformat() if trade.created_at else None,
        "activated_at": trade.activated_at.isoformat() if trade.activated_at else None,
        "closed_at": trade.closed_at.isoformat() if trade.closed_at else None,
        "timeline": [
            {"event_type": event.event_type, "event_timestamp": event.event_timestamp.isoformat()}
            for event in events
        ],
        "protection": {
            "mode": getattr(trade, "profit_stop_mode", "NONE"),
            "active": bool(getattr(trade, "profit_stop_active", False)),
            "trailing_value": float(trade.profit_stop_trailing_value) if trade.profit_stop_trailing_value is not None else None,
            "break_even_after_profit_pct": float(trade.break_even_after_profit_pct) if trade.break_even_after_profit_pct is not None else None,
        },
    }


def _find_owned_user_trade_by_public_ref(session: Any, user_id: int, public_ref: str) -> UserTrade | None:
    """Resolve a trader-owned read model without exposing numeric-ID lookups."""
    return session.execute(owned_personal_scalar_user_trade(user_id, public_ref)).scalar_one_or_none()


def _serialize_signal_health(value: Any) -> dict[str, Any]:
    value = value or {}
    return {
        "avg_minutes_to_first_target": float(value["avg_minutes_to_first_target"]) if value.get("avg_minutes_to_first_target") is not None else None,
        "target_observation_count": int(value.get("target_observation_count", 0)),
        "reversed_before_entry_count": int(value.get("reversed_before_entry_count", 0)),
        "most_profitable_pairs": [{"asset": item["asset"], "pnl_pct": float(item["pnl_pct"])} for item in value.get("most_profitable_pairs", [])],
    }


def _serialize_historical_signal_read_model(signal: Any) -> dict[str, Any]:
    return {
        "public_ref": signal.public_ref,
        "asset": signal.asset,
        "side": signal.side,
        "status": signal.status,
        "trust_tier": signal.trust_tier,
        "eligible_for_ranking": bool(signal.eligible_for_ranking),
        "decision_timestamp": signal.decision_timestamp.isoformat() if signal.decision_timestamp else None,
    }

# --- Endpoints ---

@router.get("/price")
async def get_price(symbol: str, request: Request, response: Response, quote_scope: str | None = None, market: str | None = None):
    if quote_scope is None:
        # Preserve the existing path and scalar response for legacy consumers.
        price_svc = request.app.state.services.get("price_service")
        if not price_svc:
            return {"price": 0.0}
        price = await price_svc.get_cached_price(symbol.upper(), "Futures", False)
        return {"price": price or 0.0}

    import math
    import re
    from capitalguard.infrastructure.market.card_quotes import CARD_QUOTE_MAX_AGE
    from capitalguard.infrastructure.pricing.binance import SpotReceiptQuote

    if quote_scope != 'venue' or market not in ('Spot', 'Futures') or not re.fullmatch(r'[A-Z0-9]{3,24}', symbol):
        raise HTTPException(status_code=422, detail='A valid symbol, quote scope and explicit market are required.')
    response.headers['Cache-Control'] = 'no-store'
    unavailable = {'symbol': symbol, 'market': market, 'source': 'venue_only',
                   'status': 'unavailable', 'price': None, 'remaining_ms': 0, 'observed_at': None}
    services = request.app.state.services or {}
    normalized = PriceService()._normalize_symbol(symbol)
    quote, remaining_ms = await resolve_web_venue_quote(services.get('price_service'), services.get('alert_service'),
        normalized, market, cached_only=False, clock=lambda: datetime.now(timezone.utc))
    if not remaining_ms and market == 'Spot':
        receipt_reader = getattr(services.get('price_service'), 'get_spot_display_quote', None)
        display = await receipt_reader(normalized) if callable(receipt_reader) else None
        if (isinstance(display, SpotReceiptQuote) and display.symbol == normalized
                and isinstance(display.received_at, datetime) and display.received_at.utcoffset() is not None
                and isinstance(display.price, Decimal) and display.price.is_finite() and display.price > 0
                and math.isfinite(float(display.price))):
            age = (datetime.now(timezone.utc) - display.received_at).total_seconds()
            if 0 <= age < CARD_QUOTE_MAX_AGE:
                return {**unavailable, 'status': 'display_only', 'clock_basis': 'local_receipt',
                        'display_price': float(display.price), 'received_at': display.received_at.isoformat(),
                        'remaining_ms': int(1000 * (CARD_QUOTE_MAX_AGE - age))}
    if not remaining_ms:
        return unavailable
    return {**unavailable, 'status': 'available', 'price': float(quote.price),
            'price_exact': format(quote.price, 'f'), 'observed_at': quote.observed_at.isoformat(),
            'remaining_ms': remaining_ms, 'clock_basis': 'venue'}


@router.get("/channels")
@workspace_db_read
def get_analyst_channels(initData: str, request: Request):
    try:
        user_data = validate_telegram_data(initData, settings.TELEGRAM_BOT_TOKEN)
        with session_scope() as session:
            repo = UserRepository(session)
            user = repo.find_by_telegram_id(user_data['id'])
            if not user or not user.is_active or user.user_type != UserType.ANALYST:
                return {"ok": False, "error": "Analyst role required"}
            channels = ChannelRepository(session).list_by_analyst(user.id, only_active=False)
            # Internal armed state for the paper-breakout panel, disclosed
            # only to the initData-authenticated analyst (stage 4.3: it was
            # previously read from the public /ready checks).
            services = getattr(request.app.state, "services", None) or {}
            native_spot = services.get("native_spot_evidence_owner")
            paper_breakout_armed = bool(
                native_spot is not None and getattr(native_spot, "_on_verified_page", None)
            )
            return {"ok": True, "actor_telegram_id": user.telegram_user_id, "paper_breakout_armed": paper_breakout_armed, "channels": [{"id": ch.telegram_channel_id, "title": ch.title, "is_active": ch.is_active} for ch in channels]}
    except Exception as e:
        log.error("Analyst Channels Error (%s)", type(e).__name__)
        return {"ok": False, "error": "Unable to load this data now"}


@router.get("/recommendation-chart/market")
async def read_recommendation_chart_market(asset: str, market: str, request: Request):
    """Read public, venue-specific market data through the authenticated Web service only."""
    require_core_service_key(request.headers.get("authorization"))
    if market not in ('Spot', 'Futures') or not re.fullmatch(r'[A-Z0-9]{3,24}', asset):
        raise HTTPException(status_code=422, detail='A valid symbol and explicit market are required.')
    result = await chart_market(asset, market, request.app.state.services or {})
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


@router.get("/recommendations/channels")
@workspace_db_read
def get_analyst_recommendation_channels(actor_telegram_id: int, request: Request):
    """Return only the authenticated analyst's active publication channels for Web selection."""
    require_core_service_key(request.headers.get("authorization"))
    if actor_telegram_id <= 0:
        raise HTTPException(status_code=422, detail="Authenticated Web actor is required")
    with session_scope() as session:
        analyst = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if not analyst or not analyst.is_active or analyst.user_type != UserType.ANALYST:
            raise HTTPException(status_code=403, detail="Analyst role required")
        channels = ChannelRepository(session).list_by_analyst(analyst.id, only_active=True)
        return {
            "ok": True,
            "items": [
                {"id": channel.telegram_channel_id, "title": channel.title or str(channel.telegram_channel_id), "username": channel.username}
                for channel in channels
            ],
        }


@router.get("/recommendations/assets")
async def get_analyst_recommendation_assets(market: str, request: Request):
    """Return Core-owned explicit assets for the selected display market only."""
    require_core_service_key(request.headers.get("authorization"))
    normalized_market = market.strip().upper()
    if normalized_market not in {"SPOT", "FUTURES"}:
        raise HTTPException(status_code=422, detail="Market must be Spot or Futures")
    catalog = SymbolCatalog.binance(
        list(ANALYST_ASSET_SYMBOLS),
        market="spot" if normalized_market == "SPOT" else "Futures-USD-M",
    )
    return {
        "ok": True,
        "market": "Spot" if normalized_market == "SPOT" else "Futures",
        "items": [
            {"symbol": entry.canonical, "venue": entry.venue.value, "provider_symbol": entry.provider_symbol, "market": entry.market}
            for entry in catalog.entries()
        ],
    }


@router.get("/recommendations/{public_ref:path}/publication")
@workspace_db_read
def get_analyst_recommendation_publication(public_ref: str, actor_telegram_id: int, request: Request,
                                          include_link_evidence: bool = False, include_post_audit: bool = False):
    """Return Core-owned, analyst-scoped Outbox delivery state without promising Telegram delivery early."""
    require_core_service_key(request.headers.get("authorization"))
    if actor_telegram_id <= 0:
        raise HTTPException(status_code=422, detail="Authenticated Web actor is required")
    with session_scope() as session:
        analyst = UserRepository(session).find_by_telegram_id(actor_telegram_id)
        if not analyst or not analyst.is_active or analyst.user_type != UserType.ANALYST:
            raise HTTPException(status_code=403, detail="Analyst role required")
        recommendation = session.query(Recommendation).filter(
            Recommendation.public_ref == public_ref.strip(),
            Recommendation.analyst_id == analyst.id,
        ).first()
        if recommendation is None:
            raise HTTPException(status_code=404, detail="Recommendation was not found")
        deliveries = session.execute(
            select(PublicationDelivery)
            .where(
                PublicationDelivery.recommendation_id == recommendation.id,
                PublicationDelivery.operation == "CREATE",
            )
            .order_by(PublicationDelivery.telegram_channel_id.asc())
        ).scalars().all()
        link_evidence = None
        if include_link_evidence or include_post_audit:
            saved_by_channel = {}
            for channel_id, message_id in session.execute(
                select(PublishedMessage.telegram_channel_id, PublishedMessage.telegram_message_id)
                .where(PublishedMessage.recommendation_id == recommendation.id)
            ):
                saved_by_channel.setdefault(channel_id, []).append(message_id)
            sent_by_channel = {}
            for delivery in deliveries:
                if delivery.status == "SENT":
                    sent_by_channel.setdefault(delivery.telegram_channel_id, []).append(delivery)
            matched = []
            conflicts = []
            for channel_id, sent_rows in sorted(sent_by_channel.items()):
                saved_ids = saved_by_channel.get(channel_id)
                if not saved_ids:
                    continue
                # Row identity matters even when two receipts name the same message.
                if len(sent_rows) != 1 or len(saved_ids) != 1:
                    conflicts.append(str(channel_id))
                    continue
                receipt = sent_rows[0]
                if not receipt.sent_at or (receipt.telegram_message_id or 0) <= 0:
                    continue
                if receipt.telegram_message_id == saved_ids[0]:
                    matched.append({"channel_id": str(channel_id), "message_id": str(saved_ids[0])})
                else:
                    conflicts.append(str(channel_id))
            link_evidence = {"matched": matched, "conflicting_channel_ids": conflicts}
            if include_post_audit:
                # #935 writes one alert key per private recipient for the same observed event.
                # Read only its coded identity, never message text or recipient delivery state.
                edit_pairs = set()
                for (key,) in session.execute(select(PublicationDelivery.idempotency_key).where(
                    PublicationDelivery.recommendation_id == recommendation.id,
                    PublicationDelivery.operation == POST_EDIT_ALERT,
                )):
                    event_key = key.partition(":event:")[2]
                    edit = re.fullmatch(r"post-edit:(-100[1-9][0-9]*):([1-9][0-9]*):[1-9][0-9]*:[0-9a-f]{64}", event_key)
                    if edit:
                        edit_pairs.add(edit.groups())  # Excludes the distinct no-baseline warning.
                known_channels = set(saved_by_channel) | {delivery.telegram_channel_id for delivery in deliveries}
                link_evidence["post_audit"] = {
                    "edited": [pair for pair in matched if (pair["channel_id"], pair["message_id"]) in edit_pairs],
                    "complete": bool(matched) and len(matched) == len(known_channels) and all(
                        delivery.status == "SENT" and delivery.sent_at and (delivery.telegram_message_id or 0) > 0
                        for delivery in deliveries
                    ),
                }
        channel_titles = {
            channel.telegram_channel_id: channel.title or channel.username or str(channel.telegram_channel_id)
            for channel in session.execute(
                select(Channel).where(Channel.analyst_id == analyst.id)
            ).scalars().all()
        }
        state_map = {
            "PENDING": "QUEUED",
            "PROCESSING": "PUBLISHING",
            "SENT": "DELIVERED",
            "RETRY": "RETRYING",
            "FAILED": "FAILED",
        }
        items = [
            {
                "channel_id": delivery.telegram_channel_id,
                "channel_title": channel_titles.get(delivery.telegram_channel_id, str(delivery.telegram_channel_id)),
                "state": state_map.get(delivery.status, "QUEUED"),
                "attempts": delivery.attempts,
                "next_attempt_at": delivery.next_attempt_at.isoformat() if delivery.next_attempt_at else None,
                "sent_at": delivery.sent_at.isoformat() if delivery.sent_at else None,
                "failure_code": "DELIVERY_FAILED" if delivery.status == "FAILED" else "RETRY_SCHEDULED" if delivery.status == "RETRY" else None,
            }
            for delivery in deliveries
        ]
        states = {item["state"] for item in items}
        if not items:
            state = "SAVED"
        elif states == {"DELIVERED"}:
            state = "DELIVERED"
        elif "FAILED" in states:
            state = "FAILED"
        elif "RETRYING" in states:
            state = "RETRYING"
        elif "PUBLISHING" in states:
            state = "PUBLISHING"
        else:
            state = "QUEUED"
        return {
            "ok": True,
            "schema_version": "2026-08-22.1",
            "public_ref": recommendation.public_ref,
            "publication": {
                "state": state,
                "delivery_count": len(items),
                "delivered_count": sum(item["state"] == "DELIVERED" for item in items),
                "retrying_count": sum(item["state"] == "RETRYING" for item in items),
                "failed_count": sum(item["state"] == "FAILED" for item in items),
                "channels": items,
                **({"link_evidence": link_evidence} if link_evidence is not None else {}),
            },
        }

def _submitted_web_targets(raw: str):
    try:
        return parse_targets_list(raw.split(), strict=True)
    except ValueError as exc:
        raise RecommendationValidationError(str(exc)) from None


@router.post("/recommendations/preview")
async def preview_recommendation_webapp(payload: WebAppSignal, request: Request):
    """Validate an analyst recommendation without persisting any financial record."""
    try:
        actor_telegram_id = resolve_webapp_actor(payload, request)
        service = request.app.state.services.get("creation_service") if request.app.state.services else None
        if not service:
            return {"ok": False, "error": {"code": "SERVICE_UNAVAILABLE", "message": "Recommendation service unavailable"}}
        recommendation = _web_recommendation_from_payload(payload)
        if not recommendation['targets']:
            return {"ok": False, "error": {"code": "INVALID_TARGETS", "message": "At least one valid target is required"}}
        require_recommendation_venue_symbol(getattr(service, "market_data_service", None),
                                            venue=CURRENT_RECOMMENDATION_VENUE,
                                            asset=recommendation['asset'], market=recommendation['market'])
        with session_scope() as session:
            preview = await service.preview_recommendation_async(
                user_id=str(actor_telegram_id), db_session=session,
                explicit_channel_selection=True, **recommendation,
            )
        if all(key in preview for key in ('entry', 'stop_loss', 'side', 'targets')):
            preview['chart'] = chart_plan(entry=preview['entry'], stop=preview['stop_loss'],
                                         side=preview['side'], targets=preview['targets'],
                                         entry_legs=(preview.get('entry_plan_terms') or {}).get('legs'))
        # W4: the confirmation will have to prove it matches THIS previewed content.
        from capitalguard.domain.preview_binding import bind_analyst_preview
        return {"ok": True, **bind_analyst_preview(settings.API_KEY or settings.TELEGRAM_BOT_TOKEN,
                                                 actor_telegram_id, recommendation, preview)}
    except HTTPException:
        raise
    except RecommendationVenueSymbolRejected as exc:
        return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    except (KeyError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": {"code": "VALIDATION_ERROR", "message": _safe_validation_message(exc)}}
    except Exception as _e:
        log.error("Analyst recommendation preview failed (%s)", type(_e).__name__)
        return {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "Unable to preview recommendation"}}


@router.post("/recommendations/attempt")
@workspace_db_read
def read_recommendation_attempt(payload: RecommendationAttemptRequest, request: Request):
    actor = resolve_webapp_actor(payload, request)
    try:
        with independent_read_session() as session:
            return WebCommandService().recommendation_attempt(session, actor_telegram_id=actor, attempt_ref=payload.attempt_ref)
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Recommendation attempt unavailable") from exc


@router.post("/recommendations/confirm")
async def confirm_recommendation_webapp(payload: AnalystRecommendationConfirm, request: Request):
    """Persist one already-reviewed recommendation through the idempotent Core command boundary."""
    try:
        actor_telegram_id = resolve_webapp_actor(payload, request)
        if not payload.preview_token:
            return {"ok": False, "error": {"code": "PREVIEW_REQUIRED", "message": "Review the recommendation before confirming. Nothing was saved."}}
        creation_service = request.app.state.services.get("creation_service") if request.app.state.services else None
        if not creation_service:
            return {"ok": False, "error": {"code": "SERVICE_UNAVAILABLE", "message": "Recommendation service unavailable"}}
        recommendation = _web_recommendation_from_payload(payload)
        if not recommendation["targets"]:
            return {"ok": False, "error": {"code": "INVALID_TARGETS", "message": "At least one valid target is required"}}
        reviewed_market_entry = getattr(payload, "reviewed_market_entry", None)
        with session_scope() as session:
            return await WebCommandService().confirm_analyst_recommendation(
                session,
                actor_telegram_id=actor_telegram_id,
                idempotency_key="core-derives-preview-ref",
                creation_service=creation_service,
                recommendation=recommendation,
                preview_token=payload.preview_token,
                **({"reviewed_market_entry": reviewed_market_entry} if reviewed_market_entry is not None else {}),
            )
    except HTTPException:
        raise
    except RecommendationVenueSymbolRejected as exc:
        return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    except WebMarketReviewChanged as exc:
        return {"ok": False, "error": {"code": "MARKET_REVIEW_CHANGED", "message": str(exc)}}
    except WebMarketPreviewAlreadyUsed as exc:
        return {"ok": False, "error": {"code": "MARKET_PREVIEW_ALREADY_USED", "message": str(exc)}}
    except WebConfirmationPending as exc:
        return {"ok": False, "error": {"code": "CONFIRMATION_PENDING", "message": str(exc)}}
    except WebCommandError as exc:
        return {"ok": False, "error": {"code": "COMMAND_REJECTED", "message": str(exc)}}
    except (KeyError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": {"code": "VALIDATION_ERROR", "message": _safe_validation_message(exc)}}
    except Exception as _e:
        log.error("Analyst recommendation confirmation failed (%s)", type(_e).__name__)
        return {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": "Unable to confirm recommendation"}}


def _display_leverage(item) -> Optional[int]:
    """Leverage shown to a reader: only the stored explicit leverage of a Futures record. Spot and
    records without one carry none - never a placeholder."""
    raw_market = getattr(item, "market", "")
    market = str(getattr(raw_market, "value", raw_market) or "").strip().upper()
    value = getattr(item, "leverage_x", None)
    return value if market == "FUTURES" and isinstance(value, int) and not isinstance(value, bool) else None


def _web_leverage_x(payload) -> Optional[int]:
    """The explicit leverage the analyst typed, validated by the Core rule (integer 1..125, Futures
    only; Spot carries none). An absent value stays absent: the Web path never invents one and no
    longer writes a fabricated 'Lev: 20x' note."""
    raw = getattr(payload, "leverage", None)
    if raw is None or not str(raw).strip():
        return None
    from capitalguard.application.services.creation_service import _validate_leverage_x
    return _validate_leverage_x(str(raw).strip(), payload.market)


def _web_recommendation_from_payload(payload: WebAppSignal) -> dict:
    """Convert either Web create payload into the one canonical command payload."""
    if 'paper_only' in payload.model_fields_set:
        raise RecommendationValidationError('لا يمكن تحديد الوضع الورقي من الطلب؛ يحدده النظام من نوع المسار.')
    targets = _submitted_web_targets(payload.targets_raw)
    band = getattr(payload, "market_entry_band", None)
    plan_terms = None
    raw_plan = getattr(payload, "entry_plan", None)
    if raw_plan is not None:
        if str(payload.order_type).upper() != "LIMIT":
            raise RecommendationValidationError('منطقة الدخول والدخول الموزون لأوامر LIMIT فقط.')
        from capitalguard.domain.entry_plan import EntryPlan
        try:
            if raw_plan.mode == "zone":
                if not raw_plan.price or not raw_plan.price_to or raw_plan.rows:
                    raise ValueError('zone edges')
                legs = [{"kind": "LIMIT", "price": raw_plan.price, "weight": "100",
                         "price_to": raw_plan.price_to}]
            else:
                rows = raw_plan.rows or []
                if not 2 <= len(rows) <= 12 or raw_plan.price or raw_plan.price_to:
                    raise ValueError('weighted rows')
                legs = [{"kind": "LIMIT", "price": row.price, "weight": row.share,
                         "price_to": None} for row in rows]
            plan_terms = EntryPlan.from_terms(legs, None, True).as_terms()
        except (ArithmeticError, TypeError, ValueError) as exc:
            raise RecommendationValidationError(
                'خطة الدخول غير صالحة: منطقة واحدة 100% عند أول حافة، أو مستويات موزونة '
                'بحصص مذكورة بدقة 0.01% ومجموعها لا يتجاوز 100% والباقي معلن غير ممول.') from exc
    return {
        "asset": payload.asset,
        "side": payload.side,
        "market": payload.market,
        "order_type": payload.order_type,
        "entry": Decimal(plan_terms["legs"][0]["price"]) if plan_terms else Decimal(str(payload.entry)),
        **({"entry_plan_terms": plan_terms} if plan_terms else {}),
        "stop_loss": Decimal(str(payload.stop_loss)),
        "targets": targets,
        "notes": payload.notes or '',
        **({"market_entry_band": band.model_dump()} if band else {}),
        **({"market_slippage_pct": value} if (value := getattr(payload, "market_slippage_pct", None)) is not None else {}),
        **({"leverage_x": _lx} if (_lx := _web_leverage_x(payload)) is not None else {}),
        **({"valid_until": payload.valid_until} if getattr(payload, "valid_until", None) else {}),
        "target_channel_ids": {
            int(channel_id) for channel_id in (payload.channel_ids or [])
        },
    }


@router.post("/create", deprecated=True)
async def create_trade_webapp(
    payload: LegacyWebAppSignal,
    request: Request,
    response: Response,
):
    """Deprecated compatibility adapter; it owns no creation logic."""
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = (
        '</api/webapp/recommendations/confirm; rel="successor-version"'
    )
    return await confirm_recommendation_webapp(payload, request)


def require_web_personal_reads(session, telegram_id: int) -> None:
    """Personal-reads gate, decided from the persisted owner policy.

    Open by default (owner decision 2026-12-20). A restriction pauses
    personal reads for everyone except the owner (the surface's declared
    restricted role); a global pause pauses the owner too. The decision
    is read from the database in ``session`` on every request -- never
    from process memory -- and WEB_PERSONAL_READS_ENABLED no longer
    blocks silently.
    """
    try:
        control = owner_controls.effective("web_personal_reads", session)
    except owner_controls.OwnerControlUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": exc.code, "surface": "web_personal_reads",
                    "message": exc.message},
            headers={"Cache-Control": "private, no-store"},
        ) from None
    if control["state"] == owner_controls.OPEN:
        return
    role = _workspace_role(UserRepository(session).find_by_telegram_id(telegram_id), telegram_id)
    if control["state"] == owner_controls.RESTRICTED and role in control["restricted_roles"]:
        return  # Declared owner exception.
    raise HTTPException(
        status_code=503,
        detail={"code": "WEB_PERSONAL_READS_PAUSED",
                "message": f"عرض بيانات الحساب الخاصة مقيد حالياً بقرار المالك: {control['reason']}"},
        headers={"Cache-Control": "private, no-store"},
    )


def require_web_personal_reads_for_actor(telegram_id: int) -> None:
    """Gate for endpoints without an open session yet; still one fresh
    database decision per request, in its own read session."""
    with independent_read_session() as session:
        require_web_personal_reads(session, telegram_id)


@router.get("/portfolio")
async def read_legacy_portfolio(request: Request, initData: str | None = None):
    proof = request.headers.get("x-capitalguard-portfolio-init-data") or initData
    return JSONResponse(await get_user_portfolio(proof, request), headers={"Cache-Control": "private, no-store"})


async def get_user_portfolio(initData: str | None, request: Request):
    try:
        if not initData or len(initData) > 10_000:
            return {"ok": False, "error": "Unable to load this data now"}
        user_data = validate_telegram_data(initData, settings.TELEGRAM_BOT_TOKEN)
        telegram_id = user_data['id']
        trade_service = request.app.state.services.get("trade_service")
        price_service = request.app.state.services.get("price_service")
        
        if not trade_service or not price_service:
             return {"ok": False, "error": "System unavailable"}

        def load_positions():
            with session_scope() as session:
                require_web_personal_reads(session, telegram_id)
                _require_workspace_actor(session, telegram_id)
                return trade_service.get_open_positions_for_user(session, str(telegram_id), scalar_web_only=True)

        items = await run_workspace_db_read(request, load_positions)
        assets = set((getattr(i.asset, 'value'), getattr(i, 'market', 'Futures')) for i in items)
        tasks = [price_service.get_cached_price(a, m) for a, m in assets]
        prices = await asyncio.gather(*tasks, return_exceptions=True)
        price_map = {a: p for (a, _), p in zip(assets, prices) if isinstance(p, (int, float))}

        out_items = []
        for i in items:
            asset_val = getattr(i.asset, 'value')
            live = price_map.get(asset_val)
            side_val = getattr(i.side, 'value')
            _eff = effective_entry(i)
            entry_val = _to_decimal(getattr(_eff, 'value', _eff))
            pnl = float(price_return_pct(entry_val, live, side_val)) if live else 0.0

            targets_ui = []
            raw_targets = getattr(i.targets, 'values', [])
            for t in raw_targets:
                t_price = _to_decimal(getattr(t, 'price'))
                is_hit = (side_val == "LONG" and live and live >= t_price) or \
                         (side_val == "SHORT" and live and live <= t_price)
                targets_ui.append({"price": float(t_price), "percent": getattr(t, 'close_percent', 0), "hit": is_hit})

            out_items.append({
                "id": i.id, "asset": asset_val, "side": side_val, "market": getattr(i, 'market', 'Futures'),
                "entry": float(entry_val), "stop_loss": float(_to_decimal(getattr(i.stop_loss, 'value'))),
                "live_price": live, "pnl_live": pnl,
                "unified_status": getattr(i, 'unified_status', 'WATCHLIST'),
                "is_user_trade": getattr(i, 'is_user_trade', False),
                "leverage": _display_leverage(i),
                "targets": targets_ui
            })
        return {"ok": True, "portfolio": {"items": out_items}}
    except HTTPException:
        raise
    except Exception as e:
        log.error("Portfolio Error (%s)", type(e).__name__)
        return {"ok": False, "error": "Unable to load this data now"}


@router.get("/read-models/trader/{telegram_id}")
async def get_trader_read_model(telegram_id: int, request: Request):
    """Return a versioned, Core-owned read model for one authenticated Web user.

    The actual service authorization is evaluated explicitly to keep the endpoint
    inaccessible from browsers while allowing Web to keep its own session model.
    """
    require_core_service_key(request.headers.get("authorization"))
    trade_service = request.app.state.services.get("trade_service") if request.app.state.services else None
    price_service = request.app.state.services.get("price_service") if request.app.state.services else None
    performance_service = request.app.state.services.get("performance_service") if request.app.state.services else None
    if not trade_service or not price_service or not performance_service:
        raise HTTPException(status_code=503, detail="Core read model is unavailable")

    def read_snapshot():
        with session_scope() as session:
            require_web_personal_reads(session, telegram_id)
            user = _require_workspace_actor(session, telegram_id)
            positions = trade_service.get_open_positions_for_user(session, str(telegram_id), scalar_web_only=True)
            performance = performance_service.get_trader_performance_report(session, user.id)
            funnel = performance_service.get_trader_funnel_metrics(session, user.id)
            role = getattr(getattr(user, "user_type", None), "value", "TRADER")
            return positions, performance, funnel, role

    positions, performance, funnel, workspace_role = await run_workspace_db_read(request, read_snapshot)
    # Per-price freshness: only a venue-timed observed quote (the existing
    # web venue quote path, age-gated in Core) may stand as a position's
    # live price, carrying its own observed stamp. The untimed scalar
    # cache — whose copies renew their TTL without the price's stamp —
    # never supplies this read, so an old price is unavailable here
    # rather than announced under the wrapper's fresh as_of.
    alert_service = request.app.state.services.get("alert_service")
    normalize = getattr(price_service, "_normalize_symbol", None)
    quote_keys = []
    for position in positions:
        raw_symbol = str(getattr(getattr(position, "asset", None), "value", "") or "")
        symbol = normalize(raw_symbol) if callable(normalize) else raw_symbol.strip().upper()
        raw_market = str(getattr(position, "market", "Futures") or "")
        market = "Spot" if raw_market.lower().startswith("spot") else (
            "Futures" if raw_market.lower().startswith("futures") else None)
        quote_keys.append((symbol, market))
    unique_keys = list(dict.fromkeys(key for key in quote_keys if key[0] and key[1]))
    resolved = await asyncio.gather(*[
        resolve_web_venue_quote(price_service, alert_service, symbol, market,
                                cached_only=False)
        for symbol, market in unique_keys
    ], return_exceptions=True)
    quotes = {}
    for key, result in zip(unique_keys, resolved):
        quote = result[0] if isinstance(result, tuple) and result else None
        quotes[key] = quote
    serialized_positions = []
    for position, key in zip(positions, quote_keys):
        quote = quotes.get(key)
        serialized_positions.append(_serialize_live_position(
            position,
            float(quote.price) if quote is not None else None,
            quote.observed_at.isoformat() if quote is not None else None,
            quote.source if quote is not None else None,
        ))
    return {
        "ok": True,
        "schema_version": "2026-08-20.1",
        "as_of": datetime.utcnow().isoformat() + "Z",
        "user": {
            "telegram_id": telegram_id,
            "role": workspace_role,
        },
        "portfolio": {
            "open_position_count": len(serialized_positions),
            "positions": serialized_positions,
        },
        "performance": performance,
        "funnel": funnel,
    }


@router.get("/read-models/trader/{telegram_id}/recommendations")
@workspace_db_read
def get_trader_recommendation_read_model(telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, telegram_id)
        user = _require_workspace_actor(session, telegram_id)
        trades = session.execute(
            select(UserTrade).where(UserTrade.user_id == user.id, UserTrade.is_personal, scalar_user_trade_projection()).order_by(UserTrade.created_at.desc(), UserTrade.id.desc()).limit(100)
        ).scalars().all()
        return {
            "ok": True,
            "schema_version": TRADER_RECOMMENDATION_SCHEMA_VERSION,
            "as_of": datetime.utcnow().isoformat() + "Z",
            "items": [_serialize_trade_read_model(
                trade, is_admin=str(telegram_id) == str(
                    settings.TELEGRAM_ADMIN_CHAT_ID or "")) for trade in trades],
        }


@router.get("/read-models/trader/{telegram_id}/alerts")
@workspace_db_read
def get_trader_alert_receipts(telegram_id: str, request: Request):
    """The trusted Web adapter binds its signed actor independently of the path."""
    require_core_service_key(request.headers.get("authorization"))
    private = {"Cache-Control": "private, no-store"}
    refusal = HTTPException(status_code=403, headers=private, detail={
        "code": "ALERT_ACTOR_REQUIRED",
        "message": "تعذر التحقق من هوية حساب التنبيهات. أعد فتح التطبيق من حسابك الموثق.",
    })
    if (re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id) is None
            or int(telegram_id) > 2**53 - 1
            or request.headers.getlist("x-capitalguard-alert-actor") != [telegram_id]):
        raise refusal
    with independent_read_session() as session:
        if session.get_bind().dialect.name == 'postgresql':
            session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            # This is an on-demand workspace projection, not a new Outbox polling lane.
            session.execute(text("SET LOCAL statement_timeout = '2s'"))
        require_web_personal_reads(session, int(telegram_id))
        try:
            actor = _require_workspace_actor(session, int(telegram_id))
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise refusal from None
        return JSONResponse(read_personal_alert_receipts(session, actor), headers=private)



@router.get("/record/{public_ref}")
async def get_recommendation_record(public_ref: str, request: Request, layer: str = "follower",
                                    actor_telegram_id: int = 0):
    """Outputs E layered record, authorized like the working bot
    destination: matched active identity for every layer, plus fresh
    verified membership of an actual publication channel for the
    follower layer (owner/admin excepted). Unknown, shadow, unpublished
    and unauthorized references share one neutral 404 — existence is
    never distinguished by status, code or message."""
    from capitalguard.application.services.authorized_analyst_dossier import (
        DossierUnavailable, verified_memberships,
    )
    require_core_service_key(request.headers.get("authorization"))
    private = {"Cache-Control": "private, no-store"}
    neutral = HTTPException(status_code=404, headers=private, detail={
        "code": "RECORD_NOT_AVAILABLE", "message": RECORD_REFUSAL_AR})
    if type(actor_telegram_id) is not int or actor_telegram_id <= 0:
        raise neutral
    is_admin = str(actor_telegram_id) == str(settings.TELEGRAM_ADMIN_CHAT_ID or "")

    def planning():
        with independent_read_session() as session:
            require_web_personal_reads(session, actor_telegram_id)
            actor = UserRepository(session).find_by_telegram_id(actor_telegram_id)
            if actor is None or not actor.is_active:
                return None
            return record_access_plan(session, public_ref, actor, is_admin=is_admin, layer=layer)

    def materialize(authorized_channels):
        with independent_read_session() as session:
            actor = UserRepository(session).find_by_telegram_id(actor_telegram_id)
            if actor is None or not actor.is_active:
                return None
            try:
                return read_recommendation_record(
                    session, public_ref, layer=layer, actor=actor,
                    is_admin=is_admin, authorized_channels=authorized_channels)
            except RecordLayerRefused:
                return None

    targets = await run_workspace_db_read(request, planning)
    if targets is None:
        raise neutral
    authorized = frozenset()
    if targets:
        bot = getattr(getattr(request.app.state, "ptb_app", None), "bot", None)
        try:
            authorized = await verified_memberships(bot, actor_telegram_id, targets)
        except DossierUnavailable:
            # Membership unprovable (bot down, private channel unreachable):
            # same neutral answer, never a wider or distinguishing one.
            raise neutral from None
    record = await run_workspace_db_read(request, materialize, authorized)
    if record is None:
        raise neutral
    return JSONResponse(record, headers=private)


@router.post("/read-models/trader/{telegram_id}/alerts/{alert_id}/read")
@workspace_db_command
def mark_alert_read(telegram_id: str, alert_id: int, request: Request):
    """The recipient's read action stamps read_at in their own scope only."""
    require_core_service_key(request.headers.get("authorization"))
    private = {"Cache-Control": "private, no-store"}
    refusal = HTTPException(status_code=403, headers=private, detail={
        "code": "ALERT_ACTOR_REQUIRED",
        "message": "تعذر التحقق من هوية حساب التنبيهات. أعد فتح التطبيق من حسابك الموثق.",
    })
    if (re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id) is None
            or int(telegram_id) > 2**53 - 1
            or request.headers.getlist("x-capitalguard-alert-actor") != [telegram_id]):
        raise refusal
    with session_scope() as session:
        require_web_personal_reads(session, int(telegram_id))
        try:
            actor = _require_workspace_actor(session, int(telegram_id))
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise refusal from None
        marked = mark_personal_alert_read(session, actor, alert_id)
        if marked is None:
            raise HTTPException(status_code=404, headers=private, detail="NOT_FOUND")
        return JSONResponse({"ok": True, **marked}, headers=private)


@router.get("/read-models/analyst/{telegram_id}/workspace")
@workspace_db_read
def get_analyst_workspace_read_model(telegram_id: int, request: Request):
    """Outputs E: the analyst's drafts/reviews and individual publications."""
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, telegram_id)
        analyst = UserRepository(session).find_by_telegram_id(telegram_id)
        if not analyst or not analyst.is_active or analyst.user_type != UserType.ANALYST:
            raise HTTPException(status_code=403, detail={
                "code": "ANALYST_ROLE_REQUIRED",
                "message": "مسودات ومنشورات المحلل للمحللين المفعّلين. حسابك ليس محللاً مفعّلاً؛ يمكنك متابعة التوصيات من مراكزك."})
        return read_analyst_workspace(session, analyst)


@router.get("/read-models/trader/{telegram_id}/closed-results")
@workspace_db_read
def get_closed_results_archive(telegram_id: str, request: Request):
    """One read, no browser-supplied subject and no cross-account access."""
    require_core_service_key(request.headers.get("authorization"))
    private = {"Cache-Control": "private, no-store"}
    refusal = HTTPException(status_code=403, headers=private, detail={
        "code": "CLOSED_RESULTS_ACTOR_REQUIRED",
        "message": "تعذر التحقق من هوية حساب الأرشيف. أعد فتح التطبيق من حسابك الموثق.",
    })
    if (re.fullmatch(r"[1-9][0-9]{0,15}", telegram_id) is None
            or int(telegram_id) > 2**53 - 1
            or request.headers.getlist("x-capitalguard-archive-actor") != [telegram_id]):
        raise refusal
    scopes = request.query_params.getlist("scope")
    refs = request.query_params.getlist("ref")
    if (scopes or refs) and (len(scopes) != 1 or len(refs) != 1):
        raise HTTPException(status_code=404, headers=private, detail="NOT_FOUND")
    with independent_read_session() as session:
        if session.get_bind().dialect.name == 'postgresql':
            session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            session.execute(text("SET LOCAL statement_timeout = '2s'"))
        require_web_personal_reads(session, int(telegram_id))
        try:
            actor = _require_workspace_actor(session, int(telegram_id))
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            raise refusal from None
        try:
            archive = (read_closed_result_evidence(
                           session, actor, scopes[0], refs[0],
                           is_admin=str(telegram_id) == str(
                               settings.TELEGRAM_ADMIN_CHAT_ID or ""))
                       if scopes else read_closed_results_archive(session, actor))
        except ArchiveUnavailable:
            raise HTTPException(status_code=503, headers=private, detail={
                "code": "CLOSED_RESULTS_UNAVAILABLE", "message": "تعذرت قراءة أرشيف النتائج المتسق من Core.",
            }) from None
        if archive is None:
            raise HTTPException(status_code=404, headers=private, detail="NOT_FOUND")
        return JSONResponse(archive, headers=private)


_PAPER_EVENT_TYPES = {'CREATED_PENDING', 'ACTIVATED', 'PARTIAL', 'FINAL_CLOSE'}
_PAPER_NUMERIC_FIELDS = (
    'contract_price', 'observation_price', 'entry_basis', 'original_close_percent',
    'remaining_close_percent', 'weighted_price_return_pct', 'last_exit_price_return_pct',
)


def _serialize_paper_event_evidence(event):
    kind = event['type']
    if kind not in _PAPER_EVENT_TYPES and re.fullmatch(r'TP[1-9][0-9]?_HIT', kind) is None:
        return None
    item = {'event_type': kind, 'event_timestamp': event['timestamp_utc']}
    data = event['data']
    if not isinstance(data, dict) or data.get('mode') != 'NATIVE_BREAKOUT':
        return item  # report the stored milestone, never fabricate native evidence
    for key in ('sequence', 'venue_ts_ms'):
        value = data.get(key)
        if type(value) is int and 0 < value <= 2**63 - 1:
            item[key] = value
    for key in _PAPER_NUMERIC_FIELDS:
        value = data.get(key)
        if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]{1,24}(?:\.[0-9]{1,12})?', value):
            continue
        item[key] = value
    if data.get('result_basis') == 'WEIGHTED_EXITS':
        item['result_basis'] = 'WEIGHTED_EXITS'
    if data.get('reason') in ('SL_HIT', 'AUTO_FINAL'):
        item['reason'] = data['reason']
    return item


def _paper_activation_unavailability_reason(rec, proof, committed_events):
    if proof['stage'] != 'UNAVAILABLE':
        return None
    progress = rec.native_entry_progress
    event_types = [event['event_type'] for event in committed_events]
    if (rec.status.value == 'CLOSED' and event_types.count('ACTIVATED') == 1
            and event_types.count('FINAL_CLOSE') == 1 and event_types[-1] == 'FINAL_CLOSE'
            and isinstance(progress, dict) and 'spot_activation_receipt' not in progress):
        marker = progress.get('acceptance_order')
        effect = marker.get('effect') if isinstance(marker, dict) else None
        if isinstance(effect, dict) and effect.get('event') == 'EXIT_BATCH':
            return 'ORIGINAL_ACTIVATION_RECEIPT_MISSING_AFTER_EXIT'
    return 'ORIGINAL_ACTIVATION_EVIDENCE_NOT_VERIFIED'


def _read_owned_paper_proof(telegram_id, public_ref, request):
    not_found = HTTPException(status_code=404, detail="Recommendation was not found")
    if (telegram_id != settings.NATIVE_SPOT_PAPER_ANALYST_TELEGRAM_ID
            or re.fullmatch(r'REC-[0-9A-F]{26}', public_ref) is None):
        raise not_found
    with independent_read_session() as session:
        if session.get_bind().dialect.name == 'postgresql':
            # Read proof and lifecycle events from one committed snapshot.
            session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
        analyst = UserRepository(session).find_by_telegram_id(telegram_id)
        if not analyst or not analyst.is_active or analyst.user_type.value != 'ANALYST':
            raise not_found
        require_web_personal_reads(session, telegram_id)
        rec = session.execute(select(Recommendation).where(
            Recommendation.analyst_id == analyst.id, Recommendation.public_ref == public_ref,
            Recommendation.asset == 'BTCUSDT', Recommendation.market == 'Spot',
            Recommendation.native_order_kind == 'BREAKOUT', Recommendation.native_price_policy == 'WRITTEN_FIXED',
            Recommendation.is_shadow.is_(False),
        )).scalar_one_or_none()
        if rec is None or not is_native_spot_paper_revision(rec.native_acceptance_revision):
            raise not_found
        audit = (request.app.state.services or {}).get('audit_service')
        if not isinstance(audit, AuditService):
            raise HTTPException(status_code=503, detail='Core paper evidence is unavailable')
        events, flags = audit.get_recommendation_events_with_basis_for_user(
            rec.id, str(telegram_id), session=session, paper_proof=True,
        )
        committed_events = [item for event in events if (item := _serialize_paper_event_evidence(event)) is not None]
        proof = flags.get('paper_proof') or {'stage': 'UNAVAILABLE'}
        reason = _paper_activation_unavailability_reason(rec, proof, committed_events)
        return {
            'ok': True, 'schema_version': 'paper-event-proof.1', 'public_ref': public_ref,
            'status': rec.status.value, 'open_size_percent': str(rec.open_size_percent),
            'committed_lifecycle': {
                'latest_event': committed_events[-1]['event_type'] if committed_events else None,
                'event_count': len(committed_events),
            },
            'paper_proof': {**proof, 'unavailable_reason': reason} if reason else proof,
            'events': committed_events,
        }


@router.post("/read-models/trader/{telegram_id}/trade-command-outcome")
@workspace_db_read
def read_owned_user_trade_command_outcome(telegram_id: int, body: UserTradeOutcomeRequest, request: Request):
    """Authenticated read-only recovery; the attempt key is never put in a URL."""
    require_core_service_key(request.headers.get("authorization"))
    private = {"Cache-Control": "private, no-store"}
    if body.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope", headers=private)
    with independent_read_session() as session:
        if session.get_bind().dialect.name == 'postgresql':
            session.execute(text("SET TRANSACTION READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '2s'"))
        require_web_personal_reads(session, telegram_id)
        actor = _require_workspace_actor(session, telegram_id)
        trade = _find_owned_user_trade_by_public_ref(session, actor.id, body.public_ref.strip())
        if trade is None:
            raise HTTPException(status_code=404, detail="Recommendation was not found", headers=private)
        outcome = read_user_trade_command_outcome(session, actor_id=actor.id, actor_telegram_id=telegram_id, trade=trade,
            action=body.action, idempotency_key=body.idempotency_key, review_value=body.review_value)
        return JSONResponse(outcome, headers=private)


@router.get("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}")
@workspace_db_read
def get_owned_trader_recommendation_detail(
    telegram_id: int, public_ref: str, request: Request, paper_proof: bool = False,
):
    """Return one trader-owned UserTrade by public reference.

    The Web service derives telegram_id from its signed session; Core enforces the
    server key and row ownership before returning the detail.
    """
    require_core_service_key(request.headers.get("authorization"))
    normalized_ref = public_ref.strip()
    if not normalized_ref or len(normalized_ref) > 80:
        raise HTTPException(status_code=404, detail="Recommendation was not found")
    if paper_proof:
        return JSONResponse(_read_owned_paper_proof(telegram_id, normalized_ref, request),
                            headers={'Cache-Control': 'no-store'})
    with session_scope() as session:
        require_web_personal_reads(session, telegram_id)
        user = _require_workspace_actor(session, telegram_id)
        trade = _find_owned_user_trade_by_public_ref(session, user.id, normalized_ref)
        if not trade:
            # Do not reveal that a reference exists for another trader.
            raise HTTPException(status_code=404, detail="Recommendation was not found")
        item = _serialize_trade_read_model(
            trade, is_admin=str(telegram_id) == str(
                settings.TELEGRAM_ADMIN_CHAT_ID or ""))
        item['chart'] = chart_plan(entry=trade.entry, stop=trade.stop_loss, side=trade.side,
                                   targets=trade.targets, events=item.get('timeline', ()))
        result = recorded_trade_chart_result(session, owner_id=user.id, trade=trade)
        if result is not None:
            item['recorded_result'] = result
        return {
            "ok": True,
            "schema_version": TRADER_RECOMMENDATION_SCHEMA_VERSION,
            "as_of": datetime.utcnow().isoformat() + "Z",
            "item": item,
        }


@router.get("/read-models/trader/{telegram_id}/historical")
@workspace_db_read
def get_trader_historical_read_model(telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, telegram_id)
        # Own records only (scoped to this actor); the audit flag below
        # reports the owner control state for the audit entry surface.
        user = _require_workspace_actor(session, telegram_id)
        records = HistoricalSignalQueryService().search(session, trader_user_id=user.id, limit=100)
        audit_allowed = owner_controls.role_allowed(
            "channel_audit", _workspace_role(user, telegram_id), session)
        # The declared owner reason must reach the trader screen on a
        # fresh entry, not only as a refusal after pressing start.
        audit_reason = None if audit_allowed else (
            owner_controls.effective("channel_audit", session)["reason"] or None)
        return {"ok": True, "as_of": datetime.utcnow().isoformat() + "Z", "items": [_serialize_historical_signal_read_model(signal) for signal in records],
                "channel_audit_enabled": audit_allowed,
                "channel_audit_restriction_reason": audit_reason}


@router.get("/read-models/private-ledger-summary")
@workspace_db_read
def private_ledger_summary(actor_telegram_id: int, request: Request):
    """The authenticated Web adapter supplies its verified actor, never a requested subject."""
    require_core_service_key(request.headers.get("authorization"))
    require_web_personal_reads_for_actor(actor_telegram_id)
    from capitalguard.application.services.private_ledger_export import ExportNotAvailable, read_private_ledger_snapshot

    try:
        snapshot = read_private_ledger_snapshot(actor_telegram_id)
    except ExportNotAvailable as exc:
        status = {"ACTOR_NOT_ACTIVE": 403, "SCOPE_TOO_LARGE": 413,
                  "INCONSISTENT_SNAPSHOT": 409, "PERFORMANCE_READ_FAILED": 503}.get(exc.code, 503)
        raise HTTPException(status_code=status, detail=exc.code) from None
    return JSONResponse(content={"ok": True, **{k: v for k, v in snapshot.items() if k != "rows"}},
                        headers={"Cache-Control": "private, no-store"})


@router.get("/read-models/analysts")
@workspace_db_read
def get_analyst_read_model(request: Request, actor_telegram_id: int = 0):
    require_core_service_key(request.headers.get("authorization"))
    from capitalguard.application.services.authorized_analyst_dossier import DossierUnavailable, directory

    try:
        with independent_read_session() as session:
            items = directory(session, actor_telegram_id)
    except DossierUnavailable as exc:
        raise _dossier_error(exc.code) from None
    return _private_dossier_response({"items": items})


def _dossier_error(code: str):
    status = {"ACTOR_NOT_ACTIVE": 403, "ANALYST_NOT_FOUND": 404, "PROOF_NOT_FOUND": 404,
              "DUPLICATE_ANALYST": 422, "SCOPE_TOO_LARGE": 413, "MEMBERSHIP_UNAVAILABLE": 503,
              "COMPARISON_FRAME_CHANGED": 409}.get(code, 503)
    # Unknown, mismatched and forbidden subjects/references are intentionally indistinguishable.
    return HTTPException(status_code=status, detail="NOT_FOUND" if status == 404 else code)


def _private_dossier_response(body: dict):
    return JSONResponse({"ok": True, **body}, headers={"Cache-Control": "private, no-store"})


_DOSSIER_CODE = re.compile(r"[A-Z0-9-]{1,40}")


def _dossier_code(raw: str) -> str:
    code = raw.strip().upper()
    if not _DOSSIER_CODE.fullmatch(code):
        raise HTTPException(status_code=404, detail="NOT_FOUND")
    return code


def _comparison_stamp(label: str, value) -> str:
    # An opaque equality marker, not an access grant. Never expose the source
    # row identities or authorize based on the marker alone.
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True, default=str)
    key = settings.API_KEY.encode('utf-8')  # prevalidated by require_core_service_key
    message = f"capitalguard/analyst-comparison/{label}/1\0{encoded}".encode('utf-8')
    return hmac.new(key, message, hashlib.sha256).hexdigest()


async def _read_authorized_dossier(request, actor_telegram_id, codes, market, days, *, comparison=False, ref=None,
                                   include_evidence=False, explain_code=None, frame_through=None, frame_token=None):
    from capitalguard.application.services.authorized_analyst_dossier import (
        DossierScope, DossierUnavailable, membership_targets, read_authorized, verified_memberships,
    )
    require_core_service_key(request.headers.get("authorization"))
    if market not in ("Spot", "Futures") or days not in (7, 30, 90, 365):
        raise HTTPException(status_code=422, detail="INVALID_PERIOD_OR_MARKET")
    normalized = [_dossier_code(code) for code in codes]
    if len(set(normalized)) != len(normalized):
        raise HTTPException(status_code=422, detail="DUPLICATE_ANALYST")
    scope = DossierScope.current(market, days)
    explaining = any(value is not None for value in (explain_code, frame_through, frame_token))
    if explaining:
        if (not comparison or not include_evidence or not all((explain_code, frame_through, frame_token))
                or len(frame_through) > 35 or not re.fullmatch(r"[0-9a-f]{64}", frame_token)):
            raise _dossier_error('PROOF_NOT_FOUND')
        explain_code = _dossier_code(explain_code)
        if explain_code not in normalized:
            raise _dossier_error('PROOF_NOT_FOUND')
        try:
            through = datetime.fromisoformat(frame_through.replace('Z', '+00:00'))
        except ValueError:
            raise _dossier_error('PROOF_NOT_FOUND') from None
        if through.utcoffset() != timedelta(0) or through > scope.until or scope.until - through > timedelta(minutes=15):
            raise _dossier_error('COMPARISON_FRAME_CHANGED')
        scope = DossierScope(market, through - timedelta(days=days), through, days)
    if ref is not None:
        if not DOSSIER_PROOF_REF.fullmatch(ref):
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        # A record proof is durable rather than disappearing when a comparison window rolls.
        scope = DossierScope(market, datetime(1970, 1, 1, tzinfo=timezone.utc), scope.until, None)

    def planning():
        with independent_read_session() as session:
            return membership_targets(session, actor_telegram_id, normalized, scope, published_only=comparison, ref=ref)

    def materialize(channels):
        with independent_read_session() as session:
            return read_authorized(session, actor_telegram_id, normalized, scope, channels=channels,
                                   published_only=comparison, ref=ref,
                                   comparison_context=include_evidence, explain_code=explain_code)

    try:
        targets = await run_workspace_db_read(request, planning)
        bot = getattr(getattr(request.app.state, "ptb_app", None), "bot", None)
        approved_channels = await verified_memberships(bot, actor_telegram_id, targets)
        reports = await run_workspace_db_read(request, materialize, approved_channels)
    except DossierUnavailable as exc:
        raise _dossier_error(exc.code) from None
    if not comparison:
        return _private_dossier_response({"report": reports[0]})
    response = {"reports": reports}
    if include_evidence:
        members = [report.pop('_comparison_population') for report in reports]
        evidence = None
        if explaining:
            for report in reports:
                row = report.pop('_comparison_evidence', None)
                if row is not None:
                    evidence = {"code": report['analyst']['code'], "row": row}
        metrics = [{key: value for key, value in report.items() if key != 'scope'} for report in reports]
        revision = _comparison_stamp('population', [actor_telegram_id, normalized, market, days, members, metrics])
        token = _comparison_stamp('frame', [revision, scope.since.isoformat(), scope.until.isoformat()])
        if explaining and not hmac.compare_digest(frame_token, token):
            raise _dossier_error('COMPARISON_FRAME_CHANGED')
        response.update(comparison_revision=revision, comparison_frame=token)
        if explaining:
            response['comparison_evidence'] = evidence
    return _private_dossier_response(response)


@router.get("/read-models/analyst-comparison")
async def scoped_analyst_comparison(request: Request, actor_telegram_id: int, codes: str,
                                     market: str, days: int, include_evidence: bool = False,
                                     explain_code: str | None = None, frame_through: str | None = None,
                                     frame_token: str | None = None):
    require_core_service_key(request.headers.get("authorization"))
    selected = codes.split(",")
    if not 2 <= len(selected) <= 3:
        raise HTTPException(status_code=422, detail="SELECT_TWO_OR_THREE_ANALYSTS")
    if any(len(request.query_params.getlist(name)) > 1 for name in
           ('actor_telegram_id', 'codes', 'market', 'days', 'include_evidence', 'explain_code', 'frame_through', 'frame_token')):
        raise _dossier_error('PROOF_NOT_FOUND')
    return await _read_authorized_dossier(request, actor_telegram_id, selected, market, days, comparison=True,
                                          include_evidence=include_evidence, explain_code=explain_code,
                                          frame_through=frame_through, frame_token=frame_token)


@router.get("/read-models/analysts/{code}/dossier")
async def authorized_analyst_dossier(code: str, request: Request, actor_telegram_id: int, market: str, days: int):
    return await _read_authorized_dossier(request, actor_telegram_id, [code], market, days)


@router.get("/read-models/analysts/{code}/proof/{ref}")
async def authorized_analyst_proof(code: str, ref: str, request: Request, actor_telegram_id: int, market: str):
    return await _read_authorized_dossier(request, actor_telegram_id, [code], market, 30, ref=ref)


@router.get("/read-models/analyst/{telegram_id}/dashboard")
@workspace_db_read
def get_analyst_dashboard_read_model(telegram_id: int, request: Request):
    """Return an analyst-owned, read-only dashboard using the canonical discovery metrics."""
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, telegram_id)
        analyst = UserRepository(session).find_by_telegram_id(telegram_id)
        if not analyst or not analyst.is_active or analyst.user_type != UserType.ANALYST:
            raise HTTPException(status_code=403, detail="Analyst role required")
        record = AnalystDiscoveryService().get_analyst(session, analyst.id)
        if record is None:
            raise HTTPException(status_code=404, detail="Analyst profile was not found")
        return {
            "ok": True,
            "schema_version": "2026-08-24.1",
            "as_of": datetime.utcnow().isoformat() + "Z",
            "profile": {
                "analyst_code": record["analyst_code"],
                "public_ref": record["public_ref"],
                "public_name": record["public_name"],
                "bio": record["bio"],
                "specialty_market": record["specialty_market"],
                "strategy_style": record["strategy_style"],
            },
            "health": {
                "sample_size": int(record["sample_size"]),
                "win_rate_pct": float(record["win_rate_pct"]),
                "total_pnl_pct": float(record["total_pnl_pct"]),
                "profit_factor": None if str(record.get("profit_factor")) == "Infinity" else float(record["profit_factor"]),
                "profit_factor_infinite": str(record.get("profit_factor")) == "Infinity",
                "max_drawdown_pct": float(record["max_drawdown_pct"]),
                "active_recommendations": int(record["active_recommendations"]),
                "risk_exposure_pct": float(record["risk_exposure_pct"]),
                "freshness_days": float(record["freshness_days"]) if record["freshness_days"] is not None else None,
                "eligible_for_ranking": bool(record["eligible_for_ranking"]),
                "minimum_sample_size": int(record["minimum_sample_size"]),
                "signal_health": _serialize_signal_health(record.get("signal_health")),
            },
        }


@router.get("/channel-following")
@workspace_db_read
def read_channel_following(actor_telegram_id: int, request: Request, after_id: int = 0):
    require_core_service_key(request.headers.get("authorization"))
    with independent_read_session() as session:
        require_web_personal_reads(session, actor_telegram_id)
        user = _require_workspace_actor(session, actor_telegram_id)
        return {"ok": True, **list_channel_following(session, user.id, after_id=max(0, after_id))}


@router.post("/channel-following/{watch_id}")
@workspace_db_command
def change_channel_following(watch_id: int, body: ChannelFollowingCommand, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            user = _require_workspace_actor(session, body.actor_telegram_id)
            row = set_channel_following(session, user.id, watch_id, body.following, body.expected_version)
            if row is None:
                raise HTTPException(status_code=404, detail="Channel following not found")
            return {"ok": True, "item": row}
    except StaleChannelFollowing:
        raise HTTPException(status_code=409, detail="Channel following changed; reload before trying again") from None


@router.get("/read-models/signals")
@workspace_db_read
def get_public_signal_discovery(request: Request, asset: Optional[str] = None, window_days: int = 30,
                                min_pnl_pct: Optional[float] = None, approved_scope_only: bool = False):
    require_core_service_key(request.headers.get("authorization"))
    if window_days < 1 or window_days > 3650:
        raise HTTPException(status_code=422, detail="window_days must be between 1 and 3650")
    normalized_asset = asset.strip().upper() if asset else None
    scope_pairs = [(analyst, code) for analyst, codes in settings.PUBLIC_EVIDENCE_FILE_APPROVALS.items()
                   for code in codes] if approved_scope_only else []
    limit = 200
    def unavailable():
        return {"ok": True, "as_of": datetime.utcnow().isoformat() + "Z", "window_days": window_days,
                "items": [], "coverage": {"scope": "UNAVAILABLE", "examined_count": None, "limit": limit}}

    if approved_scope_only and not scope_pairs:
        return unavailable()
    with session_scope() as session:
        if approved_scope_only:
            eligible = (select(User.id).join(AnalystProfile, AnalystProfile.user_id == User.id)
                .join(ChannelCatalog, tuple_(User.analyst_code, ChannelCatalog.channel_code).in_(scope_pairs))
                .where(User.is_active.is_(True), User.user_type == "ANALYST", AnalystProfile.is_public.is_(True),
                       ChannelCatalog.is_active.is_(True)).limit(1))
            if session.scalar(eligible) is None:
                return unavailable()
        query = select(Recommendation, User).join(User, User.id == Recommendation.analyst_id).outerjoin(AnalystProfile, AnalystProfile.user_id == User.id).where(
            Recommendation.is_shadow.is_(False),
            scalar_recommendation_projection(),
            (Recommendation.native_acceptance_revision.is_(None)
             | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
            User.user_type == "ANALYST",
            (AnalystProfile.is_public.is_(True)) | (AnalystProfile.id.is_(None)),
            Recommendation.created_at >= datetime.utcnow() - timedelta(days=window_days),
        ).order_by(Recommendation.created_at.desc(), Recommendation.id.desc()).limit(limit)
        if normalized_asset:
            query = query.where(Recommendation.asset == normalized_asset)
        if approved_scope_only:
            published = (_actual_publication().join(ChannelCatalog,
                ChannelCatalog.telegram_channel_id == PublicationDelivery.telegram_channel_id).where(
                PublicationDelivery.recommendation_id == Recommendation.id,
                PublicationDelivery.sent_at.is_not(None), ChannelCatalog.is_active.is_(True),
                tuple_(User.analyst_code, ChannelCatalog.channel_code).in_(scope_pairs)).correlate(Recommendation, User))
            query = query.where(User.is_active.is_(True), AnalystProfile.is_public.is_(True), exists(published)).add_columns(
                AnalystProfile.public_name).options(selectinload(Recommendation.events))
        rows = session.execute(query).all()
        items = []
        for recommendation, analyst, *public_names in rows:
            pnl = (_record_result(recommendation, classify_record(recommendation))[0] if approved_scope_only
                   else AnalystDiscoveryService._pnl_pct(recommendation))
            if min_pnl_pct is not None and (pnl is None or float(pnl) < min_pnl_pct):
                continue
            # Approved discovery already proves an exact sent publication. This
            # coordinate is not membership; opening the existing proof must
            # still check the requesting viewer and exact post again.
            proof_market = None
            if (approved_scope_only and _DOSSIER_CODE.fullmatch(analyst.analyst_code or "")
                    and DOSSIER_PROOF_REF.fullmatch(recommendation.public_ref or "")):
                proof_market = {"spot": "Spot", "futures": "Futures"}.get(str(recommendation.market).lower())
            items.append({
                "public_ref": recommendation.public_ref,
                "analyst_code": analyst.analyst_code,
                "analyst_name": (public_names[0] if approved_scope_only else analyst.first_name or analyst.username or analyst.analyst_code),
                "asset": recommendation.asset,
                "side": recommendation.side,
                "status": getattr(recommendation.status, "value", str(recommendation.status)),
                "pnl_pct": float(pnl) if pnl is not None else None,
                "created_at": recommendation.created_at.isoformat() if recommendation.created_at else None,
                "closed_at": recommendation.closed_at.isoformat() if recommendation.closed_at else None,
                **({"proof_market": proof_market} if proof_market else {}),
            })
        result = {"ok": True, "as_of": datetime.utcnow().isoformat() + "Z", "window_days": window_days, "items": items}
        if approved_scope_only:
            result["coverage"] = {"scope": "APPROVED_PUBLISHED_ONLY", "examined_count": len(rows), "limit": limit}
        return result


@router.post("/historical/intake")
@workspace_db_command
def create_historical_web_intake(command: HistoricalWebIntakeCommand, request: Request):
    """Stage Web paste/upload items through the existing historical batch/receipt model."""
    require_core_service_key(request.headers.get("authorization"))
    if not command.items or len(command.items) > HistoricalWebIntakeService.MAX_ITEMS:
        raise HTTPException(status_code=422, detail="Historical intake requires between 1 and 5000 items")
    key = command.idempotency_key
    if not is_historical_web_intake_key(key):
        raise HTTPException(status_code=422, detail=(
            "Historical intake requires a valid operation key. Update or reload the client, check your recent "
            "batches before retrying an uncertain submission, then reuse the same key for retries. "
            "This request did not create a batch."
        ))
    try:
        with session_scope() as session:
            user = _require_workspace_actor(session, command.actor_telegram_id, surface="historical_intake")
            return HistoricalWebIntakeService().create_batch_once(
                session, actor_id=user.id, operation_key=key,
                payload=command.model_dump(mode="json", exclude={"actor_telegram_id", "idempotency_key"}),
            )
    except HistoricalWebIntakeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/historical/intake/outcome")
async def read_historical_intake_outcome(body: HistoricalIntakeOutcomeRequest, request: Request):
    """Authenticated read-only recovery. Keep the opaque attempt key out of URLs."""
    require_core_service_key(request.headers.get("authorization"))

    def read():
        with independent_read_session() as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET LOCAL statement_timeout = 2000"))
                session.execute(text("SET LOCAL lock_timeout = 500"))
            require_web_personal_reads(session, body.actor_telegram_id)
            user = _require_workspace_actor(session, body.actor_telegram_id, surface="historical_intake")
            return HistoricalWebIntakeService().read_intake_outcome(session, actor_id=user.id, operation_key=body.operation_key)

    try:
        outcome = await run_historical_outcome_db_read(request, read)
    except WorkspaceReadBusy:
        raise HTTPException(status_code=503, detail={"code": "HISTORICAL_OUTCOME_BUSY"},
                            headers={"Retry-After": "1", "Cache-Control": "no-store"}) from None
    return JSONResponse(outcome, headers={"Cache-Control": "no-store"})


@router.get("/historical/intake")
@workspace_db_read
def list_historical_web_intake(actor_telegram_id: int, request: Request, limit: int = 25):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, actor_telegram_id)
        user = _require_workspace_actor(session, actor_telegram_id, surface="historical_intake")
        try:
            return HistoricalWebIntakeService().list_batches(
                session,
                requested_by_user_id=user.id,
                limit=limit,
            )
        except HistoricalWebIntakeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/historical/intake/{batch_id}/report")
@workspace_db_read
def get_historical_web_intake_report(batch_id: int, actor_telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, actor_telegram_id)
        user = _require_workspace_actor(session, actor_telegram_id, surface="historical_intake")
        try:
            return HistoricalWebIntakeService().batch_report(
                session,
                batch_id=batch_id,
                requested_by_user_id=user.id,
            )
        except HistoricalWebIntakeError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/historical/intake/{batch_id}/items/{item_id}/correction")
@workspace_db_command
def correct_historical_web_intake_item(batch_id: int, item_id: int, command: HistoricalItemCorrectionCommand, request: Request):
    """Save a user's explicit extraction correction through the historical Core chain."""
    require_core_service_key(request.headers.get("authorization"))
    if item_id != command.item_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid historical correction command")
    with session_scope() as session:
        user = _require_workspace_actor(session, command.actor_telegram_id, surface="historical_intake")
        try:
            return HistoricalWebIntakeService().correct_item(
                session,
                batch_id=batch_id,
                item_id=item_id,
                requested_by_user_id=user.id,
                fields=command.fields,
                idempotency_key=command.idempotency_key,
                note=command.note,
            )
        except HistoricalWebIntakeError as exc:
            detail = str(exc)
            status_code = 404 if detail == "Historical batch not found" else 409
            raise HTTPException(status_code=status_code, detail=detail) from exc


@router.get("/historical/intake/{batch_id}")
@workspace_db_read
def get_historical_web_intake(batch_id: int, actor_telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    with session_scope() as session:
        require_web_personal_reads(session, actor_telegram_id)
        user = _require_workspace_actor(session, actor_telegram_id, surface="historical_intake")
        try:
            return HistoricalWebIntakeService().get_batch(
                session,
                batch_id=batch_id,
                requested_by_user_id=user.id,
            )
        except HistoricalWebIntakeError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/owner/review-batches")
@workspace_db_read
def list_owner_review_batches(actor_telegram_id: int, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            _require_workspace_actor(session, actor_telegram_id)
            batches = WebCommandService().list_reviewable_batches(session, actor_telegram_id=actor_telegram_id)
            return {"ok": True, "batches": batches}
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.get("/owner/review-batches/{batch_id}/preview")
@workspace_db_read
def preview_owner_batch_review(batch_id: int, actor_telegram_id: int, request: Request, page: int = 0):
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            return WebCommandService().preview_batch_review(session, actor_telegram_id=actor_telegram_id, batch_id=batch_id, page=page)
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner batch preview unavailable") from exc


@router.post("/owner/review-batches")
@workspace_db_command
def execute_owner_review(command: OwnerReviewCommand, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    if len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Idempotency key is required")
    try:
        with session_scope() as session:
            return WebCommandService().review_batch(
                session,
                actor_telegram_id=command.actor_telegram_id,
                batch_id=command.batch_id,
                approved=command.approved,
                note=command.note,
                idempotency_key=command.idempotency_key,
                reviewed_snapshot=command.reviewed_snapshot,
            )
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.post("/owner/review-batches/{batch_id}/ingest-evidence")
@workspace_db_command
def execute_evidence_ingestion(batch_id: int, command: EvidenceIngestCommand, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    if batch_id != command.batch_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid evidence ingestion command")
    try:
        with session_scope() as session:
            return WebCommandService().ingest_evidence(
                session,
                actor_telegram_id=command.actor_telegram_id,
                batch_id=command.batch_id,
                idempotency_key=command.idempotency_key,
            )
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.post("/owner/historical-signals/{signal_id}/replay-binance")
async def execute_historical_binance_replay(signal_id: int, command: HistoricalBinanceReplayCommand, request: Request):
    # Retired deliberately: the user-facing operation is now batch-derived, so
    # Core alone chooses the reviewed signals and bounded historical time range.
    raise HTTPException(status_code=410, detail="Manual historical replay retired; replay the EVIDENCE_INGESTED batch instead")


@router.post("/owner/historical-drafts/{draft_id}/materialize")
@workspace_db_command
def execute_historical_draft_materialization(draft_id: int, command: HistoricalDraftMaterializationCommand, request: Request):
    """G5 owner command: materialize an accepted historical draft only, never replay."""
    require_core_service_key(request.headers.get("authorization"))
    if draft_id != command.draft_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid historical draft materialization command")
    try:
        with session_scope() as session:
            return WebCommandService().materialize_accepted_historical_draft(
                session,
                actor_telegram_id=command.actor_telegram_id,
                draft_id=draft_id,
                idempotency_key=command.idempotency_key,
            )
    except WebCommandError as exc:
        detail = str(exc)
        raise HTTPException(status_code=409 if detail.startswith("MATERIALIZATION_BLOCKED") else 403, detail=detail) from exc


@router.post("/owner/review-batches/{batch_id}/replay-binance")
@workspace_db_command
def execute_reviewed_batch_binance_replay(batch_id: int, command: HistoricalBatchBinanceReplayCommand, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    if batch_id != command.batch_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid historical batch replay command")
    try:
        with session_scope() as session:
            _require_workspace_actor(session, command.actor_telegram_id)
            return WebCommandService().replay_reviewed_batch_from_binance(
                session,
                actor_telegram_id=command.actor_telegram_id,
                batch_id=batch_id,
                idempotency_key=command.idempotency_key,
            )
    except WebCommandError as exc:
        detail = str(exc)
        if "no reviewed signals" in detail.lower():
            error_code = "HISTORICAL_REPLAY_NOT_READY"
        elif "source unavailable" in detail.lower():
            error_code = "HISTORICAL_SOURCE_UNAVAILABLE"
        elif "requires evidence" in detail.lower():
            error_code = "HISTORICAL_EVIDENCE_REQUIRED"
        else:
            error_code = "HISTORICAL_REPLAY_REJECTED"
        raise HTTPException(
            status_code=409,
            detail={"code": error_code, "message": "Historical batch replay is not currently eligible"},
        ) from exc


@router.post("/owner/historical-signals/{signal_id}/continuum-handoff/decision")
@workspace_db_command
def execute_continuum_handoff_decision(signal_id: int, command: ContinuumHandoffDecisionCommand, request: Request):
    """Evaluate replay-to-live readiness only; no live entity or subscription is created."""
    require_core_service_key(request.headers.get("authorization"))
    if signal_id != command.signal_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid Continuum Handoff decision command")
    try:
        with session_scope() as session:
            return WebCommandService().assess_continuum_handoff(
                session,
                actor_telegram_id=command.actor_telegram_id,
                signal_id=signal_id,
                consent_given=command.consent_given,
                idempotency_key=command.idempotency_key,
            )
    except WebCommandError as exc:
        detail = str(exc)
        status_code = 409 if "requires" in detail.lower() else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/owner/historical-signals/{signal_id}/continuum-handoff/execute")
async def execute_continuum_handoff(signal_id: int, command: ContinuumHandoffExecuteCommand, request: Request):
    """Create pending tracking only after a fresh guarded decision; never activate live."""
    require_core_service_key(request.headers.get("authorization"))
    if signal_id != command.signal_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid Continuum Handoff execute command")
    creation_service = request.app.state.services.get("creation_service") if request.app.state.services else None
    if creation_service is None:
        raise HTTPException(status_code=503, detail="Continuum tracking service unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().execute_continuum_handoff(
                session,
                actor_telegram_id=command.actor_telegram_id,
                signal_id=signal_id,
                consent_given=command.consent_given,
                idempotency_key=command.idempotency_key,
                creation_service=creation_service,
            )
    except WebCommandError as exc:
        detail = str(exc)
        status_code = 409 if "requires" in detail.lower() or "blocked" in detail.lower() else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/owner/continuum-trades/{public_ref}/activate")
async def activate_continuum_trade(public_ref: str, command: ContinuumActivationCommand, request: Request):
    """Activate a pending Continuum trade only when Core confirms entry is reached."""
    require_core_service_key(request.headers.get("authorization"))
    if len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid Continuum activation command")
    services = request.app.state.services or {}
    lifecycle_service = services.get("lifecycle_service")
    price_service = services.get("price_service")
    if lifecycle_service is None or price_service is None:
        raise HTTPException(status_code=503, detail="Continuum activation services unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().activate_continuum_user_trade(
                session,
                actor_telegram_id=command.actor_telegram_id,
                public_ref=public_ref,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle_service,
                price_service=price_service,
            )
    except WebCommandError as exc:
        detail = str(exc)
        status_code = 409 if "price" in detail.lower() or "pending" in detail.lower() or "reached" in detail.lower() else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/owner/historical-signals/{signal_id}/g6-replay")
@workspace_db_command
def execute_g6_historical_replay(signal_id: int, command: HistoricalG6ReplayCommand, request: Request):
    """Run G6 from a G5 materialized HistoricalSignal with Core-derived bounds."""
    require_core_service_key(request.headers.get("authorization"))
    if signal_id != command.signal_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid G6 historical replay command")
    try:
        with session_scope() as session:
            return WebCommandService().replay_g6_historical_signal(
                session,
                actor_telegram_id=command.actor_telegram_id,
                signal_id=signal_id,
                idempotency_key=command.idempotency_key,
            )
    except WebCommandError as exc:
        detail = str(exc)
        status_code = 409 if detail.startswith("G6 replay") else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.post("/owner/historical-receipts/{receipt_id}/replay-retry")
@workspace_db_command
def execute_historical_replay_retry(receipt_id: int, command: HistoricalReplayRetryCommand, request: Request):
    require_core_service_key(request.headers.get("authorization"))
    if receipt_id != command.receipt_id or len(command.idempotency_key.strip()) < 16:
        raise HTTPException(status_code=422, detail="Invalid historical replay retry command")
    try:
        with session_scope() as session:
            return WebCommandService().retry_g6_historical_receipt(session, actor_telegram_id=command.actor_telegram_id, receipt_id=receipt_id, idempotency_key=command.idempotency_key)
    except WebCommandError as exc:
        detail = str(exc)
        status_code = 409 if "does not exist" in detail.lower() else 403
        raise HTTPException(status_code=status_code, detail=detail) from exc


@router.get("/owner/operations-feed")
@workspace_db_read
def get_operations_feed(actor_telegram_id: int, request: Request):
    """Owner-only merged operations feed; financial payloads stay inside Core."""
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            WebCommandService().require_active_owner(session, actor_telegram_id)
            deliveries = session.execute(select(PublicationDelivery).order_by(PublicationDelivery.updated_at.desc()).limit(50)).scalars().all()
            lifecycle_events = session.execute(select(RecommendationEvent).order_by(RecommendationEvent.event_timestamp.desc()).limit(50)).scalars().all()
            commands = session.execute(select(WebCommandAudit).order_by(WebCommandAudit.created_at.desc()).limit(50)).scalars().all()
            rec_ids = {row.recommendation_id for row in (*deliveries, *lifecycle_events) if row.recommendation_id}
            rec_ids |= {row.target_id for row in commands if row.target_type == "RECOMMENDATION" and row.target_id}
            batch_ids = {row.target_id for row in commands if row.target_type == "HISTORICAL_IMPORT_BATCH" and row.target_id}
            trade_ids = {row.target_id for row in commands if row.target_type == "USER_TRADE" and row.target_id}
            rec_refs = dict(session.execute(select(Recommendation.id, Recommendation.public_ref).where(Recommendation.id.in_(rec_ids))).all()) if rec_ids else {}
            batch_refs = dict(session.execute(select(HistoricalImportBatch.id, HistoricalImportBatch.batch_ref).where(HistoricalImportBatch.id.in_(batch_ids))).all()) if batch_ids else {}
            trade_refs = dict(session.execute(select(UserTrade.id, UserTrade.public_ref).where(UserTrade.id.in_(trade_ids))).all()) if trade_ids else {}

            def command_ref(row: WebCommandAudit) -> str | None:
                refs = {"RECOMMENDATION": rec_refs, "HISTORICAL_IMPORT_BATCH": batch_refs, "USER_TRADE": trade_refs}.get(row.target_type, {})
                return _qualified_ref(refs.get(row.target_id))

            events = []
            for delivery in deliveries:
                severity = "critical" if delivery.status == "FAILED" else "warning" if delivery.status == "RETRY" else "info"
                events.append({"id": f"delivery:{delivery.id}", "category": "PUBLICATION", "code": f"{delivery.operation}:{delivery.status}", "severity": severity, "record_ref": _qualified_ref(rec_refs.get(delivery.recommendation_id)), "occurred_at": (delivery.updated_at or delivery.created_at).isoformat()})
            for event in lifecycle_events:
                events.append({"id": f"recommendation:{event.id}", "category": "LIFECYCLE", "code": event.event_type, "severity": "info", "record_ref": _qualified_ref(rec_refs.get(event.recommendation_id)), "occurred_at": event.event_timestamp.isoformat()})
            for command_audit in commands:
                events.append({"id": f"command:{command_audit.id}", "category": "AUDIT", "code": command_audit.command_type, "severity": "info", "record_ref": command_ref(command_audit), "occurred_at": command_audit.created_at.isoformat()})
            events.sort(key=lambda event: event["occurred_at"], reverse=True)
            trimmed = events[:100]
            return {"ok": True, "events": trimmed, "summary": {"critical": sum(event["severity"] == "critical" for event in trimmed), "warning": sum(event["severity"] == "warning" for event in trimmed), "total": len(trimmed)}}
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.get("/owner/r5-readiness")
@workspace_db_read
def get_r5_readiness(actor_telegram_id: int, request: Request):
    """Owner-only operational R5 snapshot; this endpoint can never enable commerce."""
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            WebCommandService().require_active_owner(session, actor_telegram_id)
            outbox_backlog = session.execute(
                select(func.count()).select_from(PublicationDelivery).where(PublicationDelivery.status.in_(["PENDING", "PROCESSING", "RETRY", "FAILED"]))
            ).scalar_one()
            review_backlog = session.execute(
                select(func.count()).select_from(HistoricalImportBatch).where(HistoricalImportBatch.status.in_(["DRY_RUN", "OWNER_REVIEW_REQUIRED"]))
            ).scalar_one()
            replay_backlog = session.execute(
                select(func.count()).select_from(HistoricalSignalEvent).where(HistoricalSignalEvent.replay_status == "REPLAY_PENDING")
            ).scalar_one()
            observation = get_r5_observation_status()
            reasons = ["RESTORE_DRILL_DEFERRED"]
            if observation["started_at"] is None:
                reasons.append("NO_R5_OBSERVATION_WINDOW")
            elif not observation["complete"]:
                reasons.append("R5_OBSERVATION_WINDOW_INCOMPLETE")
            if outbox_backlog:
                reasons.append("OUTBOX_NOT_DRAINED")
            if review_backlog:
                reasons.append("OWNER_REVIEW_BACKLOG")
            if replay_backlog:
                reasons.append("REPLAY_PENDING_BACKLOG")
            return {
                "ok": True,
                "status": "HOLD",
                "reasons": reasons,
                "commercial_enabled": False,
                "copy_trading_enabled": False,
                "execution_controls": {
                    "auto_trade_enabled": settings.AUTO_TRADE_ENABLED,
                    "trade_live_enabled": settings.TRADE_LIVE_ENABLED,
                },
                "observation": observation,
                "snapshot": {
                    "outbox_backlog": int(outbox_backlog),
                    "owner_review_backlog": int(review_backlog),
                    "replay_backlog": int(replay_backlog),
                },
                "as_of": datetime.utcnow().isoformat() + "Z",
            }
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.get("/owner/historical-quality")
@workspace_db_read
def get_historical_trust_quality(actor_telegram_id: int, request: Request, analyst_id: int | None = None, channel_id: int | None = None):
    """Owner-only, non-financial quality gate for historical trust evidence."""
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            WebCommandService().require_active_owner(session, actor_telegram_id)
            report = HistoricalReputationService.quality_report(session, analyst_id=analyst_id, channel_id=channel_id)
            return {
                "ok": True,
                "status": "HOLD" if report.rank_eligible_signals == 0 else "EVIDENCE_READY",
                "quality": {
                    "analyst_id": report.analyst_id,
                    "channel_id": report.channel_id,
                    "total_signals": report.total_signals,
                    "verified_signals": report.verified_signals,
                    "rank_eligible_signals": report.rank_eligible_signals,
                    "excluded_signals": report.excluded_signals,
                    "unfilled_signals": report.unfilled_signals,
                    "verified_replay_events": report.verified_replay_events,
                    "market_evidence_artifacts": report.market_evidence_artifacts,
                    "replay_coverage_percent": float(report.replay_coverage_percent),
                    "reviewed_attributions": report.reviewed_attributions,
                    "pending_attributions": report.pending_attributions,
                    "confidence_weighted_sample": float(report.confidence_weighted_sample),
                    "descriptive_divergence_signals": report.descriptive_divergence_signals,
                },
                "commercial_enabled": False,
            }
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc


@router.get("/owner/historical-trust-readiness")
@workspace_db_read
def get_historical_trust_readiness(actor_telegram_id: int, request: Request, analyst_id: int | None = None, channel_id: int | None = None):
    """Owner-only fail-closed release gate for public historical ranking."""
    require_core_service_key(request.headers.get("authorization"))
    try:
        with session_scope() as session:
            WebCommandService().require_active_owner(session, actor_telegram_id)
            readiness = HistoricalTrustReleaseService.evaluate(session, analyst_id=analyst_id, channel_id=channel_id)
            return {
                "ok": True,
                "status": readiness.status,
                "reasons": readiness.reasons,
                "public_ranking_enabled": readiness.public_ranking_enabled,
                "commercial_enabled": readiness.commercial_enabled,
                "snapshot": {
                    "sample_size": readiness.sample_size,
                    "replay_coverage_percent": float(readiness.replay_coverage_percent),
                    "reviewed_attributions": readiness.reviewed_attributions,
                    "pending_attributions": readiness.pending_attributions,
                },
            }
    except WebCommandError as exc:
        raise HTTPException(status_code=403, detail="Owner command rejected") from exc

@router.get("/performance")
@workspace_db_read
def get_user_performance(initData: str, request: Request):
    """Return Activated-only closed-trade performance for the authenticated user."""
    try:
        user_data = validate_telegram_data(initData, settings.TELEGRAM_BOT_TOKEN)
        service = request.app.state.services.get("performance_service")
        if not service:
            return {"ok": False, "error": "Performance service unavailable"}
        with session_scope() as session:
            require_web_personal_reads(session, user_data["id"])
            user = _require_workspace_actor(session, user_data["id"])
            report = service.get_trader_performance_report(session, user.id)
            return {"ok": "error" not in report, "report": report}
    except HTTPException:
        raise
    except Exception as e:
        log.error("Performance Error (%s)", type(e).__name__)
        return {"ok": False, "error": "Unable to load this data now"}


@router.get("/funnel")
@workspace_db_read
def get_user_funnel(initData: str, request: Request):
    """Return lifecycle conversion metrics for the authenticated user."""
    try:
        user_data = validate_telegram_data(initData, settings.TELEGRAM_BOT_TOKEN)
        service = request.app.state.services.get("performance_service")
        if not service:
            return {"ok": False, "error": "Performance service unavailable"}
        with session_scope() as session:
            require_web_personal_reads(session, user_data["id"])
            user = _require_workspace_actor(session, user_data["id"])
            metrics = service.get_trader_funnel_metrics(session, user.id)
            return {"ok": "error" not in metrics, "metrics": metrics}
    except HTTPException:
        raise
    except Exception as e:
        log.error("Funnel Error (%s)", type(e).__name__)
        return {"ok": False, "error": "Unable to load this data now"}


@router.post("/action", status_code=410)
async def retired_legacy_trade_action():
    """Block the unsafe numeric-ID action surface; use typed command endpoints."""
    raise HTTPException(status_code=410, detail="Legacy trade action endpoint is retired")


def _owned_trade_command_error(error: WebCommandError) -> HTTPException:
    for error_type, code in (
        (WebTradeAttemptUnconfirmed, "OWNED_TRADE_ATTEMPT_UNCONFIRMED"),
        (WebTradeAttemptConflict, "OWNED_TRADE_ATTEMPT_CONFLICT"),
        (WebTradeAttemptRefused, "OWNED_TRADE_ATTEMPT_REFUSED"),
    ):
        if isinstance(error, error_type):
            return HTTPException(status_code=409, detail={"code": code})
    return HTTPException(status_code=409, detail=str(error))


@router.post("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/close")
async def close_owned_user_trade(
    telegram_id: int,
    public_ref: str,
    command: UserTradeCloseCommand,
    request: Request,
):
    require_core_service_key(request.headers.get("authorization"))
    if command.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope")
    services = request.app.state.services or {}
    lifecycle = services.get("lifecycle_service")
    price_service = services.get("price_service")
    if not lifecycle or not price_service:
        raise HTTPException(status_code=503, detail="UserTrade command services are unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().close_user_trade(
                session,
                actor_telegram_id=telegram_id,
                public_ref=public_ref,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle,
                price_service=price_service,
            )
    except WebCommandError as error:
        raise _owned_trade_command_error(error) from error


@router.post("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/cancel")
async def cancel_owned_pending_user_trade(
    telegram_id: int,
    public_ref: str,
    command: UserTradeCancelCommand,
    request: Request,
):
    require_core_service_key(request.headers.get("authorization"))
    if command.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope")
    lifecycle = (request.app.state.services or {}).get("lifecycle_service")
    if not lifecycle:
        raise HTTPException(status_code=503, detail="UserTrade command services are unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().cancel_pending_user_trade(
                session,
                actor_telegram_id=telegram_id,
                public_ref=public_ref,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle,
            )
    except WebCommandError as error:
        raise _owned_trade_command_error(error) from error


@router.post("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/partial-close")
async def partial_close_owned_user_trade(
    telegram_id: int,
    public_ref: str,
    command: UserTradePartialCloseCommand,
    request: Request,
):
    require_core_service_key(request.headers.get("authorization"))
    if command.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope")
    services = request.app.state.services or {}
    lifecycle = services.get("lifecycle_service")
    price_service = services.get("price_service")
    if not lifecycle or not price_service:
        raise HTTPException(status_code=503, detail="UserTrade command services are unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().partial_close_user_trade(
                session,
                actor_telegram_id=telegram_id,
                public_ref=public_ref,
                close_percent=command.close_percent,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle,
                price_service=price_service,
            )
    except WebCommandError as error:
        raise _owned_trade_command_error(error) from error


@router.post("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/move-stop-to-breakeven")
async def move_owned_user_trade_stop_to_breakeven(
    telegram_id: int,
    public_ref: str,
    command: UserTradeCloseCommand,
    request: Request,
):
    require_core_service_key(request.headers.get("authorization"))
    if command.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope")
    lifecycle = (request.app.state.services or {}).get("lifecycle_service")
    if not lifecycle:
        raise HTTPException(status_code=503, detail="UserTrade command services are unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().move_user_trade_stop_to_breakeven(
                session,
                actor_telegram_id=telegram_id,
                public_ref=public_ref,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle,
            )
    except WebCommandError as error:
        raise _owned_trade_command_error(error) from error


@router.post("/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/update-entry")
async def update_owned_pending_user_trade_entry(
    telegram_id: int,
    public_ref: str,
    command: UserTradeEntryUpdateCommand,
    request: Request,
):
    require_core_service_key(request.headers.get("authorization"))
    if command.actor_telegram_id != telegram_id:
        raise HTTPException(status_code=403, detail="Command actor does not match the trader scope")
    lifecycle = (request.app.state.services or {}).get("lifecycle_service")
    if not lifecycle:
        raise HTTPException(status_code=503, detail="UserTrade command services are unavailable")
    try:
        with session_scope() as session:
            return await WebCommandService().update_pending_user_trade_entry(
                session,
                actor_telegram_id=telegram_id,
                public_ref=public_ref,
                entry=command.entry,
                idempotency_key=command.idempotency_key,
                lifecycle_service=lifecycle,
            )
    except WebCommandError as error:
        raise _owned_trade_command_error(error) from error

# ✅ RESTORED: Full Signal Analytics Endpoint
@router.get("/signal/{rec_id}")
async def read_owned_legacy_signal_details(rec_id: int, request: Request, actor_telegram_id: int | None = None):
    """A legacy numeric reference is not an access grant."""
    if actor_telegram_id is not None:
        require_core_service_key(request.headers.get("authorization"))
        actor = actor_telegram_id
    else:
        proof = request.headers.get("x-capitalguard-dashboard-init-data", "").strip()
        if not proof or len(proof) > 10_000:
            raise HTTPException(status_code=403, detail="افتح التحليل في Telegram من حسابك الموثق.")
        try:
            actor = validate_telegram_data(proof, settings.TELEGRAM_BOT_TOKEN)["id"]
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            raise HTTPException(status_code=403, detail="افتح التحليل في Telegram من حسابك الموثق.") from None
    result = await get_signal_details(rec_id, request, actor_telegram_id=actor)
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"})


async def get_signal_details(rec_id: int, request: Request, *, actor_telegram_id: int | None = None):
    """
    Provides detailed data for a single signal (for Open Analytics button).
    Includes Live Price, PnL, Targets status, and Event Timeline.
    """
    try:
        lifecycle = request.app.state.services.get("lifecycle_service")
        price_svc = request.app.state.services.get("price_service")

        def load_recommendation():
            with session_scope() as session:
                if actor_telegram_id is not None:
                    require_web_personal_reads(session, actor_telegram_id)
                user = _require_workspace_actor(session, actor_telegram_id) if actor_telegram_id is not None else None
                rec_orm = lifecycle.repo.get(session, rec_id)
                if (not rec_orm or (user is not None and rec_orm.analyst_id != user.id)
                        or not is_scalar_recommendation_projection(rec_orm)
                        or is_native_spot_paper_revision(getattr(rec_orm, 'native_acceptance_revision', None))):
                    return None
                rec = lifecycle.repo._to_entity(rec_orm)
                if rec is None:
                    # The repository can return None for an eligible row that
                    # it could not map. Preserve the legacy unavailable response.
                    raise RuntimeError("Eligible signal could not be mapped")
                return rec

        rec = await run_workspace_db_read(request, load_recommendation)
        if rec is None:
            return {"ok": False, "error": "Signal not found"}

        # Quotes show the current venue observation, not an execution or a
        # fallback to the planned entry/aggregated price from another source.
        import math
        from capitalguard.infrastructure.market.market_venue import venue_for_market

        market = venue_for_market(rec.market)
        quote = (await price_svc.get_cached_price(rec.asset.value, market, allow_coingecko=False)
                 if price_svc is not None and market is not None else None)
        try:
            candidate = float(quote) if not isinstance(quote, bool) else float('nan')
            live_price = candidate if math.isfinite(candidate) and candidate > 0 else None
        except (TypeError, ValueError, OverflowError):
            live_price = None

        _eff = effective_entry(rec)
        entry_val = _to_decimal(getattr(_eff, 'value', _eff))
        side_val = rec.side.value
        pnl = price_return_pct(entry_val, live_price, side_val, strict=True) if live_price is not None else None

        # A target is recorded as hit only by its persisted lifecycle event.
        hit_events = {e.event_type for e in rec.events}
        from capitalguard.domain.administrative_closure import EVENT, EXCLUSION, REASON, STATE, is_administratively_closed
        administrative = is_administratively_closed(rec)
        if administrative:
            pnl = None  # never let a subsequent quote imply a market result for a non-market closure
        targets_ui = []
        for i, t in enumerate(rec.targets.values, 1):
            t_price = _to_decimal(t.price.value)
            targets_ui.append({
                "price": float(t_price),
                "roi": round(float(price_return_pct(entry_val, t_price, side_val)), 1),
                "hit": f"TP{i}_HIT" in hit_events,
            })

        # Format Timeline
        timeline = []
        for e in rec.events:
            # Owner-only system events never reach the analyst's Web
            # timeline (2026-12-30 08:04); the durable row stays.
            if is_owner_only_event(e.event_type):
                continue
            ts_str = e.event_timestamp.strftime("%H:%M")
            # Arabic event name from the one dictionary, never a raw
            # title-cased internal type (items 20/18).
            desc = arabic_event_label(e.event_type)
            if e.event_data and "price" in e.event_data:
                desc += f" @ {e.event_data['price']}"
            event = {"time": ts_str, "description": desc,
                     "label_ar": arabic_event_label(e.event_type),
                     "recorded_at_utc": e.event_timestamp.astimezone(timezone.utc).isoformat()
                     if e.event_timestamp and e.event_timestamp.utcoffset() is not None else None}
            _data = e.event_data if isinstance(e.event_data, dict) else {}
            if _data.get("mode"):
                event["mode_label_ar"] = arabic_mode_label(_data["mode"])
            _clock = plan_event_clock(_data)
            if _clock is not None:
                event.update({"event_at_utc": _clock["utc"],
                              "event_time_basis": _clock["basis"],
                              "event_time_basis_ar": _clock["basis_ar"]})
            elif is_plan_event(_data):
                event.update({"event_at_utc": None, "event_time_basis": "UNPROVEN",
                              "event_time_basis_ar": "وقت الحدث غير مثبت"})
            crossing = scalar_event_clock(e.event_type, e.event_data or {})
            if crossing is not None:
                recorded_at = e.event_timestamp
                recorded_utc = recorded_at.astimezone(timezone.utc).isoformat() if recorded_at and recorded_at.utcoffset() is not None else None
                event.update({"time_basis": "PERSISTENCE", "recorded_at_utc": recorded_utc, "venue_crossing": crossing})
            if e.event_type == EVENT:
                event.update({"description": "Administrative closure: previous Spot feed outage (no market result)",
                              "time_basis": "PERSISTENCE", "recorded_at_utc": e.event_timestamp.isoformat()})
            timeline.append(event)

        # Construct Response
        signal_data = {
            "asset": rec.asset.value,
            "side": side_val,
            "entry": float(entry_val),
            "stop_loss": float(_to_decimal(rec.stop_loss.value)),
            "market": market,
            "live_price": live_price,
            "pnl": float(pnl) if pnl is not None else None,
            "leverage": _display_leverage(rec),
            "status": STATE if administrative else rec.status.value,
            "targets": targets_ui,
            "events": timeline[-5:] # Last 5 events
        }

        if administrative:
            signal_data["administrative_close"] = {"reason": REASON, "exit_price": None, "market_result": False,
                                                    "denominator_exclusion": EXCLUSION}
        return {"ok": True, "signal": signal_data}

    except HTTPException:
        raise
    except Exception as e:
        log.error("Signal Detail Error (%s)", type(e).__name__)
        return {"ok": False, "error": "Unable to load this data now"}

#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/interfaces/api/routers/webapp.py ---
