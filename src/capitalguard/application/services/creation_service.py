# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/creation_service.py ---
# File: src/capitalguard/application/services/creation_service.py
# Version: v5.0.0-GOLD (Atomic Shadow Fix & Full Resilience)
# ✅ THE FIX: 
#    1. Forced SQL Update: Bypasses ORM session cache to ensure 'is_shadow=False' sticks.
#    2. Decoupled Fate: Telegram errors no longer kill the trade activation.
#    3. Immediate Commit: Data becomes real BEFORE indexing.

from __future__ import annotations
import hashlib
import html
import logging
import json
import asyncio
import inspect
from uuid import uuid4
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX, is_native_spot_paper_revision
from typing import TYPE_CHECKING, List, Optional, Tuple, Dict, Any, Set
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session
from sqlalchemy import event, select, text

# Infrastructure & Domain Imports
from capitalguard.infrastructure.db.uow import session_scope, independent_read_session
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, UserTradeEvent,
    Channel,
    RecommendationStatusEnum, UserTrade,
    OrderTypeEnum, ExitStrategyEnum,
    UserTradeStatusEnum,
    WatchedChannel,
    PublishedMessage
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, ChannelRepository, UserRepository
)
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.application.services.channel_following import get_channel_following
from capitalguard.application.services.scalar_source_access import ScalarSourceGrant, resolve_scalar_source
from capitalguard.application.services.telegram_market_entry import (
    VENUE, exact_storable_price,
)
from capitalguard.application.services.web_venue_quote import allowed_venue_quote_sources, remaining_web_venue_ms, resolve_web_venue_quote
from capitalguard.infrastructure.market.card_quotes import CardObservedQuote
from capitalguard.application.services.recommendation_audit_evidence import SCHEMA as REC_AUDIT_SCHEMA
from capitalguard.domain.value_objects import (
    close_percent_total_is_valid, declared_remainder_percent, targets_share_precision_error,
)
from capitalguard.domain.entities import (
    Recommendation as RecommendationEntity,
    UserType as UserTypeEntity
)
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed
# Type-only imports
if TYPE_CHECKING:
    from .alert_service import AlertService
    from .dedup_service import DedupLedgerService
    from .price_service import PriceService
    from .market_data_service import MarketDataService
    from .lifecycle_service import LifecycleService
    from .publication_outbox_service import PublicationOutboxService

logger = logging.getLogger(__name__)


def build_pin_success_message(asset, status_str, state_emoji, *, channel_title=None,
                              post_link=None, qualified_ref=None) -> str:
    """Saved-and-monitoring receipt (DB commit + monitoring index; no
    Telegram pin is performed here): asset, channel, state, link, ref."""
    label = {"ACTIVE": "مفعّلة", "PENDING": "بانتظار الدخول"}.get(str(status_str), "محفوظة")
    from capitalguard.interfaces.telegram.private_face import activation_receipt
    return activation_receipt(asset=str(asset), channel_title=channel_title, link=post_link,
                       status_label=f"{state_emoji} {label}", qualified_ref=qualified_ref)


def bounded_plan_revision(revision: str) -> str:
    """Fit a reviewed-plan revision inside native_acceptance_revision.

    The column is String(64) and every plan row stores the
    ``telegram-plan:`` prefix, leaving 50 characters. A Telegram review
    token (uuid, 36) fits unchanged; a Web signed-preview attempt
    reference (``preview-v1-`` + 64 hex = 75) overflowed PostgreSQL and
    failed confirmation generically while preview succeeded. Hash only
    over-long revisions, deterministically, so the same reviewed attempt
    always stores the same revision and short revisions keep their exact
    historical form.
    """
    if len(revision) <= 50:
        return revision
    return hashlib.sha256(revision.encode()).hexdigest()[:50]


class RecommendationValidationError(ValueError):
    """Static, user-safe validation text raised only by this service's own checks.

    Constructors pass static strings or bounded ints (target index). The Web
    boundary passes only this class (and WebCommandError) through to callers.
    """



# --- Helper Functions ---

def _to_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    if value is None:
        return default
    try:
        # Provider/formatted forms of the same value ("47,000", Arabic-Indic
        # digits) are that value, not zero; ambiguous punctuation ("0,47")
        # defaults to zero here so validation refuses it, never reads 47.
        from capitalguard.domain.value_objects import parse_grouped_decimal
        d = parse_grouped_decimal(value)
        return d if d.is_finite() else default
    except (InvalidOperation, TypeError, ValueError):
        return default

def _parse_int_user_id(user_id: Any) -> Optional[int]:
    try:
        if user_id is None: return None
        user_str = str(user_id).strip()
        return int(user_str) if len(user_str) <= 20 and user_str.lstrip('-').isdecimal() else None
    except: return None

def _validate_market_and_side(market: Any, side: Any) -> Tuple[str, str]:
    normalized_market = str(market or "Futures").strip().upper()
    normalized_side = str(side or "").strip().upper()
    if normalized_market not in {"SPOT", "FUTURES"}:
        raise RecommendationValidationError("Market must be Spot or Futures.")
    if normalized_side not in {"LONG", "SHORT"}:
        raise RecommendationValidationError("Side must be Long or Short.")
    if normalized_market == "SPOT" and normalized_side != "LONG":
        raise RecommendationValidationError("Spot recommendations support Long only.")
    return ("Spot" if normalized_market == "SPOT" else "Futures", normalized_side)

def _stored_market(value: Any) -> Optional[str]:
    """'Futures' or 'Spot' for a user trade's market column; anything unclear stays NULL (never guessed)."""
    from capitalguard.infrastructure.market.market_venue import canonical_market
    canon = canonical_market(value)
    return canon if canon in ("Futures", "Spot") else None


def _market_assumed(trade_data: Dict[str, Any]) -> bool:
    """True when the market was not stated (no market, or the caller marked it ASSUMED): Futures is pre-filled and the row
    says so. False only for a market the post or the user stated."""
    return _stored_market(trade_data.get('market')) is None or str(trade_data.get('market_source') or '').upper() == 'ASSUMED'


_WATCH_STATUS = "WATCHLIST"   # M3: the only status a WATCH item is ever created with
_WATCH_KIND = "WATCH"

_ARRIVAL_MIN = Decimal("0.00000001")
_ARRIVAL_MAX = Decimal("1000000000000")  # Numeric(20,8): 12 integer digits


async def _capture_arrival(asset, market, post_time):
    from capitalguard.application.services.market_entry import capture_arrival
    return await capture_arrival(asset, market, post_time)


_ARRIVAL_TASKS: Set["asyncio.Task"] = set()  # strong references: a fire-and-forget task can be garbage-collected mid-run


def _store_arrival_once(session, trade_id: int, fields: Dict[str, Any], market: str) -> int:
    """Write the arrival only where none is stored (WHERE arrival_price IS NULL: the set-once rule in the statement itself)
    AND only while the row's market (NULL = Futures) is still the market it was captured on, so a capture that was running
    when the owner flipped the market is a no-op instead of storing a Futures price on a Spot row. Returns rows written."""
    from sqlalchemy import update, func
    result = session.execute(
        update(UserTrade).where(UserTrade.id == trade_id, UserTrade.arrival_price.is_(None),
                                func.coalesce(UserTrade.market, "Futures") == market).values(**fields))
    return int(result.rowcount or 0)


async def _capture_and_store_arrival(trade_id, asset, market, post_time) -> None:
    try:
        found = await _capture_arrival(asset, market, post_time)
        fields = _arrival_fields({"arrival": found}) if found else {}
        if not fields:
            return
        from capitalguard.infrastructure.db.uow import independent_write_session
        with independent_write_session() as session:
            _store_arrival_once(session, trade_id, fields, _stored_market(market) or "Futures")
    except Exception as exc:  # NULL is an accepted state: a failed capture costs nothing
        logger.info("arrival capture skipped: error_type=%s", type(exc).__name__)


def _schedule_arrival_after_commit(db_session, trade_id, asset, market, post_time) -> None:
    """Capture the arrival in a background task AFTER the trade is committed, so the confirmation reply, the event loop
    and the open transaction never wait on the exchange. If the transaction rolls back the task finds no row to update."""
    def _fire(_session):
        try:
            task = asyncio.get_running_loop().create_task(_capture_and_store_arrival(trade_id, asset, market, post_time))
        except RuntimeError:
            return
        _ARRIVAL_TASKS.add(task)
        task.add_done_callback(_ARRIVAL_TASKS.discard)
    event.listen(db_session, "after_commit", _fire, once=True)


def confirm_user_trade_market(db_session, user_id: int, trade_id: int, market: Any, allow_watch: bool = False, allow_watch_flip: bool = False) -> Dict[str, Any]:
    """One-tap market confirm (M2): the owner of a personal trade whose market was ASSUMED says Futures or Spot.
    Same market: only market_assumed becomes False. A flip to Spot: the stored arrival was read from Futures candles, so it
    is dropped (the one declared exception to write-once, by a Core UPDATE) and re-captured on Spot candles at the SAME
    post time (the stored arrival_at) after the commit. A WATCH item (owner item 1b) is confirmed the same way but only to the market
    it already has; a flip or one no longer WATCHLIST is refused with a reason. Anything else (unknown market,
    other user's row) changes nothing. Returns {ok, changed, recapture}; the caller commits."""
    chosen = _stored_market(market)
    if chosen is None:
        return {"ok": False, "reason": "bad_market"}
    from sqlalchemy import update
    row = db_session.execute(select(UserTrade).where(UserTrade.id == trade_id, UserTrade.user_id == user_id)).scalar_one_or_none()
    if row is None:
        return {"ok": False, "reason": "not_found"}
    watch = not row.is_personal
    if watch and not allow_watch:   # the caller proves the follow batch (owner, trade, deferred) before a WATCH row may be confirmed
        return {"ok": False, "reason": "not_found"}
    if watch:   # owner item 1b: the owner of a WATCH item confirms its market (the only way an unconfirmed item starts to be tracked)
        # Owner 86489571: a WATCH item never expires by age — continuous tracking; only its status gates the confirmation.
        if row.status != UserTradeStatusEnum.WATCHLIST:
            return {"ok": False, "reason": "not_watching", "watch": True}
    if row.status == UserTradeStatusEnum.CLOSED:  # a stale button tapped after the trade closed must not rewrite its market
        return {"ok": False, "reason": "closed"}
    if row.market_assumed is not True:
        return {"ok": True, "changed": False, "recapture": False, **({"watch": True} if watch else {})}
    current = _stored_market(row.market) or "Futures"
    if watch and chosen != current and not allow_watch_flip:   # a flip needs the caller's Spot walk (item 1c): without it nothing is written
        return {"ok": False, "reason": "watch_flip_pending", "watch": True}
    values: Dict[str, Any] = {"market_assumed": False}
    post_time, recapture = row.original_published_at, False
    if chosen != current:
        values["market"] = chosen
        if row.arrival_price is not None:
            values.update(arrival_price=None, arrival_source=None, arrival_at=None)
        recapture = post_time is not None  # also when no arrival exists yet (capture still running or failed)
    # market_assumed IS TRUE in the WHERE is the only guard against two concurrent confirmations both scheduling a recapture.
    asset = row.asset
    written = db_session.execute(update(UserTrade).where(UserTrade.id == trade_id,
                                                         UserTrade.market_assumed.is_(True)).values(**values)).rowcount
    db_session.expire(row)
    if not written:  # a concurrent confirmation won: nothing changed here, nothing to recapture
        return {"ok": True, "changed": False, "recapture": False}
    if recapture:
        _schedule_arrival_after_commit(db_session, trade_id, asset, chosen, post_time)
    return {"ok": True, "changed": chosen != current, "recapture": recapture, "asset": asset, "old_market": current,
            **({"watch": True, "confirmed": True} if watch else {})}   # only a WATCH item needs the index refresh and the deferred start; personal results are unchanged


def _arrival_fields(trade_data: Dict[str, Any]) -> Dict[str, Any]:
    """The arrival price the caller captured at the post time ({price, source, at}). All three are required: a price
    without its source or a timezone-aware time is not stored. A bad arrival is dropped, never raised: it must not kill
    the forwarded trade. Never computed here."""
    arrival = trade_data.get('arrival')
    if not isinstance(arrival, dict):
        return {}
    at = arrival.get('at')
    source = str(arrival.get('source') or '').strip()[:24]
    if not source or not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        return {}
    try:
        price = Decimal(str(arrival.get('price')))
    except (InvalidOperation, ValueError):
        return {}
    if not (price.is_finite() and _ARRIVAL_MIN <= price < _ARRIVAL_MAX):
        return {}
    return {"arrival_price": price, "arrival_source": source, "arrival_at": at}


def _validate_leverage_x(value: Any, market: str) -> Optional[int]:
    """The one accepted leverage rule is the integer 1..125 rule, Futures only. Typed input is
    never adjusted (strict_leverage refuses a fractional value) and never guessed."""
    if value is None:
        return None
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    lev = strict_leverage(value)
    if lev is None:
        raise RecommendationValidationError("Leverage must be an integer between 1 and 125.")
    if str(market).upper() == "SPOT":
        raise RecommendationValidationError("Leverage applies to Futures only; Spot recommendations carry no leverage.")
    return lev

# --- Service Class ---

async def _publish_symbol_event(asset: str, market: str, action: str = "ADD", *, required: bool = False,
                                timeout_seconds: float = 10.0) -> None:
    """
    يُرسل حدث رمز جديد لـ PriceStreamer فوراً دون polling.

    Transport: in-process bus first (creation and streamer are the one
    Core process; that delivery is what a required native handoff
    proves), Redis Pub/Sub additionally when REDIS_URL answers, so a
    second process would still hear it. A dead/absent Redis no longer
    fails the required handoff while the streamer is alive in-process.
    A required handoff AWAITS the in-process handler's actual result:
    scheduling alone is not success, and neither is a socket send --
    the handler returns True only when Binance accepted the aggTrade
    subscription (its result reply bound to the request id, or a live
    tick), so a subscription that raises, reports not-accepted
    (disconnected, send failed, rejected, unacknowledged), or does
    not finish within the bound fails the handoff (indexing then
    reports failure and the native recommendation stays shadow for
    the existing retry). Named PLAN bound: a PLAN-only Spot symbol
    outside the watched kline scopes has no aggTrade subscription by
    design; its True claims only a connected socket with reconciled
    plan scopes, and it fails outright while disconnected -- the
    aggTrade-acceptance guarantee is never generalized to it, and
    kline acceptance is verified separately. A Redis
    subscriber count is NOT that acknowledgement: with no local
    handler result a required handoff fails even when Redis reports
    listeners, because none of them proved the subscription executed.
    """
    symbol = (asset or "").upper()
    market_name = market or "Futures"
    from capitalguard.infrastructure.sched import symbol_events
    if required:
        delivered = await symbol_events.publish_and_wait(
            action, symbol, market_name, timeout=timeout_seconds)
    else:
        delivered = symbol_events.publish(action, symbol, market_name)
    try:
        import os
        url = os.getenv("REDIS_URL")
        if url:
            import redis.asyncio as aioredis
            client = aioredis.from_url(
                url, decode_responses=True,
                socket_connect_timeout=2.0, socket_timeout=2.0)
            try:
                # Additional transport for a second process only; its
                # subscriber count never substitutes for the local
                # handler's acknowledgement above.
                await client.publish(
                    "cg:symbol_update",
                    json.dumps({"action": action, "symbol": symbol, "market": market_name}))
            finally:
                await client.aclose()
    except Exception as _exc:
        _log_swallowed(logger, "creation_service:104", _exc, level=logging.WARNING)
    if required and not delivered:
        raise RuntimeError(
            "No in-process listener acknowledged the native symbol "
            "follow-up (a Redis subscriber count is not an "
            "acknowledgement)")


class CreationService:
    """
    R2 Service - المسؤول عن الولادة الآمنة للصفقات وإنشائها.
    """
    def __init__(
        self,
        repo: RecommendationRepository,
        notifier: Any,
        market_data_service: "MarketDataService",
        price_service: "PriceService",
        dedup_service: Optional["DedupLedgerService"] = None,
        outbox_service: Optional["PublicationOutboxService"] = None,
    ):
        self.repo = repo
        self.notifier = notifier
        self.market_data_service = market_data_service
        self.price_service = price_service
        from .dedup_service import DedupLedgerService
        self.dedup_service = dedup_service or DedupLedgerService()
        # Serializes publication retries within the active process; the DB ledger
        # remains the source of truth for already published channel messages.
        self._publication_lock = asyncio.Lock()
        self.outbox_service = outbox_service
        # Explicit BREAKOUT is unavailable until the real evidence owner and the writer fence are approved.
        self.native_stage_b_acceptance_enabled = False
        # Circular dependencies injected later via boot.py
        self.alert_service: Optional["AlertService"] = None
        self.lifecycle_service: Optional["LifecycleService"] = None

    def _validate_recommendation_data(self, side: str, entry: Decimal, stop_loss: Decimal, targets: List[Dict[str, Any]]):
        """التحقق الصارم من صحة البيانات المالية قبل الحفظ."""
        side_upper = (str(side) or "").upper()
        
        # 1. التحقق من وجود الأرقام وصحتها
        if not all(v is not None and isinstance(v, Decimal) and v.is_finite() and v > 0 for v in [entry, stop_loss]):
            raise RecommendationValidationError("Entry and SL must be positive finite Decimals.")
        
        if not targets: 
            raise RecommendationValidationError("Targets must be a non-empty list.")
        
        target_prices = []
        for i, t in enumerate(targets):
            price = _to_decimal(t.get('price'))
            if price <= 0: 
                raise RecommendationValidationError(f"Target {i+1} price invalid (must be > 0).")
            target_prices.append(price)
        precision_error = targets_share_precision_error(targets)
        if precision_error:
            raise RecommendationValidationError(precision_error)
        if not close_percent_total_is_valid(targets):
            raise RecommendationValidationError("Targets close percentages must total at most 100.")

        # 2. التحقق من المنطق المالي (Long vs Short)
        if side_upper == "LONG":
            if stop_loss >= entry: raise RecommendationValidationError("LONG SL must be < Entry.")
            if any(p <= entry for p in target_prices): raise RecommendationValidationError("LONG targets must be > Entry.")
        elif side_upper == "SHORT":
            if stop_loss <= entry: raise RecommendationValidationError("SHORT SL must be > Entry.")
            if any(p >= entry for p in target_prices): raise RecommendationValidationError("SHORT targets must be < Entry.")
        else:
            raise RecommendationValidationError("Side must be LONG or SHORT.")
        
        risk = abs(entry - stop_loss)
        if risk.is_zero():
            raise RecommendationValidationError("Entry and SL cannot be equal.")

    def validate_recommendation_data(self, side: str, entry: Decimal, stop_loss: Decimal, targets: List[Dict[str, Any]]) -> None:
        """Public Core validation contract for analyst preview and confirmation."""
        self._validate_recommendation_data(side, entry, stop_loss, targets)

    async def _publish_recommendation(self, session: Session, rec_entity: RecommendationEntity, user_db_id: int, target_channel_ids: Optional[Set[int]] = None) -> Tuple[RecommendationEntity, Dict]:
        """Publish once per channel; retries skip channels with a saved message row."""
        report = {"success": [], "failed": [], "skipped": []}
        async with self._publication_lock:
            row = self.repo.get(session, rec_entity.id)
            if row is not None and (is_native_spot_paper_revision(getattr(row, 'native_acceptance_revision', None))
                    or getattr(row, 'native_order_kind', None) == 'PLAN'):
                return rec_entity, report
            channels = ChannelRepository(session).list_by_analyst(user_db_id, only_active=True)
            if target_channel_ids:
                channels = [c for c in channels if c.telegram_channel_id in target_channel_ids]

            published_channel_ids = {
                row[0]
                for row in session.query(PublishedMessage.telegram_channel_id)
                .filter(PublishedMessage.recommendation_id == rec_entity.id)
                .all()
            }
            if published_channel_ids:
                report["skipped"].extend(
                    {"channel_id": channel_id, "reason": "Already published"}
                    for channel_id in published_channel_ids
                )
            channels = [
                channel for channel in channels
                if channel.telegram_channel_id not in published_channel_ids
            ]

            if not channels:
                if not published_channel_ids:
                    report["failed"].append({"reason": "No active channels linked/selected."})
                return rec_entity, report

            if self.outbox_service:
                return rec_entity, await self.outbox_service.publish_for_recommendation(
                    session,
                    rec_entity,
                    [channel.telegram_channel_id for channel in channels],
                )

            try:
                from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard
            except ImportError:
                public_channel_keyboard = lambda *_: None

            keyboard = public_channel_keyboard(rec_entity.id, getattr(self.notifier, "bot_username", None), record_ref=getattr(rec_entity, 'public_ref', None))

            async def _send(ch_id):
                try:
                    return await self._call_notifier_maybe_async(
                        self.notifier.post_to_channel, ch_id, rec_entity, keyboard
                    )
                except Exception as e:
                    return e

            tasks = [asyncio.create_task(_send(ch.telegram_channel_id)) for ch in channels]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for i, ch in enumerate(channels):
                res = results[i]
                if isinstance(res, tuple) and len(res) == 2:
                    session.add(PublishedMessage(
                        recommendation_id=rec_entity.id,
                        telegram_channel_id=res[0],
                        telegram_message_id=res[1],
                    ))
                    report["success"].append({"channel_id": ch.telegram_channel_id})
                else:
                    report["failed"].append({"channel_id": ch.telegram_channel_id, "error": type(res).__name__})

            session.flush()
            return rec_entity, report

    async def _call_notifier_maybe_async(self, fn, *args, **kwargs):
        """استدعاء دالة الإشعار سواء كانت متزامنة أو غير متزامنة."""
        if inspect.iscoroutinefunction(fn): 
            return await fn(*args, **kwargs)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, fn, *args, **kwargs)

    async def _notify_user_trade_update(self, user_id: int, text: str):
        """إشعار المحلل بحالة النشر."""
        try:
            with independent_read_session() as session:
                user = UserRepository(session).find_by_id(user_id)
                if user: 
                    await self._call_notifier_maybe_async(self.notifier.send_private_text, chat_id=user.telegram_user_id, text=text)
        except Exception as _exc: _log_swallowed(logger, "creation_service:254", _exc, level=logging.WARNING)

    async def _require_valid_stop_entry(self, order_type: Any, side: str, asset: str, market: str, entry: Decimal) -> None:
        """Entry-side guard (H2 + plan stage 5): a STOP_MARKET entry must still
        be ahead of the current price, and a LIMIT entry must wait on the
        limit side (LONG at/below market, SHORT at/above) — a wrong-side
        LIMIT would otherwise activate without price ever touching it.
        STOP_MARKET without a current price is rejected (fail closed, as
        before); LIMIT without a verifiable price may be created only
        because the monitoring contract holds it until an actual touch."""
        if order_type not in (OrderTypeEnum.STOP_MARKET, OrderTypeEnum.LIMIT):
            return
        try:
            live = await self.price_service.get_cached_price(asset, market, True, allow_coingecko=False)
            live_d = _to_decimal(live) if live else None
        except Exception:
            live_d = None
        if not live_d or live_d <= 0:
            if order_type == OrderTypeEnum.STOP_MARKET:
                raise RecommendationValidationError("تعذر التحقق من السعر")
            return
        from capitalguard.application.services.activation_contract import entry_side_valid
        if entry_side_valid(side, order_type, entry, live_d):
            return
        if order_type == OrderTypeEnum.STOP_MARKET:
            raise RecommendationValidationError(
                "سعر الدخول لأمر STOP_MARKET في الجهة الخاطئة من السعر الحالي، وسيُفعَّل فوراً. استخدم MARKET."
            )
        raise RecommendationValidationError(
            "سعر الدخول لأمر LIMIT في الجهة الخاطئة من السعر الحالي "
            f"({live_d}): شراء LONG ينتظر عند السعر أو دونه، وبيع SHORT عند السعر أو فوقه. "
            "استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري."
        )

    async def preview_recommendation_async(self, user_id: str, db_session: Session, **kwargs) -> Dict[str, Any]:
        """Read-only Core preview contract for an analyst recommendation."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user or user.user_type != UserTypeEntity.ANALYST:
            raise RecommendationValidationError("Only analysts can preview recommendations.")

        entry = _to_decimal(kwargs["entry"])
        stop_loss = _to_decimal(kwargs["stop_loss"])
        targets = [
            {"price": _to_decimal(target["price"]), "close_percent": target.get("close_percent", 0.0)}
            for target in kwargs["targets"]
        ]
        asset = kwargs["asset"].strip().upper()
        market, side = _validate_market_and_side(kwargs.get("market", "Futures"), kwargs["side"])
        explicit_order = kwargs["order_type"].upper()
        if explicit_order == 'BREAKOUT' and not getattr(self, 'native_stage_b_acceptance_enabled', False):
            raise RecommendationValidationError('Native BREAKOUT evidence is unavailable.')
        paper_only = explicit_order == 'BREAKOUT' and getattr(self, 'native_spot_sequence_only', False)
        if paper_only:
            if user.telegram_user_id != getattr(self, 'native_spot_paper_analyst', None):
                raise RecommendationValidationError('Native Spot is limited to its dedicated paper analyst.')
            if not user.is_active:
                raise RecommendationValidationError('An active paper analyst is required.')
            if (market, asset) != ('Spot', 'BTCUSDT'):
                raise RecommendationValidationError('Native BREAKOUT currently requires the BTCUSDT Spot evidence source.')
        if not user.is_active:
            raise RecommendationValidationError("An active analyst is required to preview recommendations.")
        order_type = OrderTypeEnum.LIMIT if explicit_order == "BREAKOUT" else OrderTypeEnum[explicit_order]
        _valid_until = kwargs.get('valid_until')
        if isinstance(_valid_until, str):
            try:
                _valid_until = datetime.fromisoformat(_valid_until)
            except ValueError:
                raise RecommendationValidationError('موعد صلاحية التوصية غير صالح.')
        if _valid_until is not None and (
                order_type == OrderTypeEnum.MARKET or not isinstance(_valid_until, datetime)
                or _valid_until.tzinfo is None or _valid_until <= datetime.now(timezone.utc)):
            raise RecommendationValidationError('صلاحية المعلقة موعد مستقبلي بمنطقة زمنية للمعلقة فقط.')

        effective_entry = entry
        live_price = None
        market_review = {}
        slippage = kwargs.get('market_slippage_pct')
        if kwargs.get('market_entry_band') is not None:
            raise RecommendationValidationError('حدود MARKET اليدوية أُلغيت. استخدم حقل الانزلاق المسموح أو اختر LIMIT.')
        if slippage is not None and order_type != OrderTypeEnum.MARKET:
            raise RecommendationValidationError('الانزلاق المسموح لأمر MARKET فقط.')
        if order_type == OrderTypeEnum.MARKET:
            from capitalguard.application.services.price_service import PriceService
            from capitalguard.domain.preview_binding import PreviewBindingError, market_review_terms
            if entry != 0:
                raise RecommendationValidationError('لا تكتب سعر دخول لأمر MARKET؛ استخدم LIMIT لسعر مكتوب.')
            asset = PriceService()._normalize_symbol(asset)
            quote, remaining = await resolve_web_venue_quote(self.price_service, getattr(self, 'alert_service', None),
                asset, market, cached_only=False)
            if not remaining:
                raise RecommendationValidationError('لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة.')
            live_price = effective_entry = quote.price
            try:
                pct, lower, upper, ratio = market_review_terms(slippage, effective_entry, side, stop_loss,
                                                               [target['price'] for target in targets])
            except PreviewBindingError as exc:
                raise RecommendationValidationError(str(exc)) from exc
            if exact_storable_price(effective_entry) is None:
                raise RecommendationValidationError('لا يمكن حفظ سعر المعاينة بدقّته الأصلية.')
            band = {'min': format(lower, 'f'), 'max': format(upper, 'f')}
            market_review = {'market_entry_band': band, 'market_slippage_pct': pct,
                'market_review_observed_at': quote.observed_at.isoformat(), 'worst_case_reward_risk_ratio': ratio,
                '_market_observation': {'observed_at': quote.observed_at.isoformat(), 'source': quote.source, 'band': band}}


        plan_terms = kwargs.get('entry_plan_terms')
        if plan_terms is not None:
            if explicit_order != 'LIMIT':
                raise RecommendationValidationError('منطقة الدخول والدخول الموزون لأوامر LIMIT فقط.')
            _plan = self._plan_terms_or_raise(plan_terms)
            if not self._approved_plan_levels(_plan, {**kwargs, 'side': side}):
                raise RecommendationValidationError(
                    'مستويات خطة الدخول لا تطابق الاتجاه والوقف والأهداف: الوقف خلف كل المستويات '
                    'والأهداف أمامها كلها بحصص مذكورة مجموعها لا يتجاوز 100%.')
        self.validate_recommendation_data(side, effective_entry, stop_loss, targets)
        await self._require_valid_stop_entry(order_type, side, asset, market, effective_entry)
        selected_channels = set(kwargs.get("target_channel_ids") or set())
        if paper_only and selected_channels:
            raise RecommendationValidationError('Paper-only native Spot recommendations cannot publish to channels.')
        active_channels = [] if paper_only else ChannelRepository(db_session).list_by_analyst(user.id, only_active=True)
        eligible_channels = [
            {"id": channel.telegram_channel_id, "title": channel.title or str(channel.telegram_channel_id)}
            for channel in active_channels
            if (not kwargs.get("explicit_channel_selection") and not selected_channels)
            or channel.telegram_channel_id in selected_channels
        ]
        if selected_channels and len(eligible_channels) != len(selected_channels):
            raise RecommendationValidationError("One or more selected channels are not active for this analyst.")

        return {
            "schema_version": 1,
            "mode": "PREVIEW",
            **market_review,
            **({"paper_only": True} if paper_only else {}),
            "asset": asset,
            "side": side,
            "market": market,
            "order_type": explicit_order,
            "entry": format(effective_entry, "f") if live_price else str(effective_entry),
            "stop_loss": str(stop_loss),
            "targets": [{"price": str(target["price"]), "close_percent": target["close_percent"]} for target in targets],
            "live_price": str(live_price) if live_price else None,
            "publication": {"state": "NOT_QUEUED", "eligible_channel_count": len(eligible_channels), "channels": eligible_channels},
            "leverage_x": kwargs.get("leverage_x"),
            "valid_until": _valid_until.astimezone(timezone.utc).isoformat() if _valid_until else None,
            "notes": kwargs.get("notes") or "",
            **({"entry_plan_terms": plan_terms} if plan_terms is not None else {}),
        }

    # --- MAIN ENTRY POINT (Analyst Creator) ---
    @staticmethod
    def _approved_plan_levels(plan, draft):
        # Present-day zone/weighted plan, either market and either side.
        # Every entry weight and target share must be stated (an unstated
        # share is preserved upstream and refused here by name, never read
        # as 0); stated totals may stay below 100 with the remainder of
        # planned capital declared on the card, never normalized.
        side = str(draft.get('side') or '').upper()
        if side not in ('LONG', 'SHORT') or not plan.weights_stated:
            return False
        if any(leg.share <= 0 for leg in plan.legs):
            return False
        levels = tuple(value for leg in plan.legs for value in (leg.price, leg.price_to) if value is not None)
        stop = Decimal(str(draft['stop_loss']))
        raw_targets = draft['targets']
        if any(not isinstance(t, dict) or t.get('close_percent') is None for t in raw_targets):
            return False
        targets = tuple((Decimal(str(t['price'])), Decimal(str(t['close_percent']))) for t in raw_targets)
        written = _to_decimal(draft['entry'])
        scale = Decimal('0.00000001')
        def storable(v):
            return v.is_finite() and 0 < v < Decimal('1e12') and v == v.quantize(scale)
        if side == 'LONG':
            geometry = (all(stop < entry for entry in levels)
                        and all(p > max(levels) for p, _w in targets)
                        and all(a[0] < b[0] for a, b in zip(targets, targets[1:])))
        else:
            geometry = (all(stop > entry for entry in levels)
                        and all(p < min(levels) for p, _w in targets)
                        and all(a[0] > b[0] for a, b in zip(targets, targets[1:])))
        return (bool(targets) and written == plan.legs[0].price and storable(written) and storable(stop)
                and all(storable(entry) for entry in levels) and geometry
                and all(storable(p) and w.is_finite() and 0 < w <= 100
                        and w == w.quantize(Decimal('0.01')) for p, w in targets)
                and 0 < sum(w for _, w in targets) <= 100)

    @staticmethod
    def _plan_terms_or_raise(terms):
        from capitalguard.domain.entry_plan import EntryPlan
        try:
            plan = EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as exc:
            raise RecommendationValidationError(
                'خطة الدخول غير صالحة: منطقة واحدة 100% أو مستويات موزونة بحصص مذكورة '
                'بدقة 0.01% ومجموعها لا يتجاوز 100% (الباقي معلن غير ممول).') from exc
        if plan.as_terms() != terms:
            raise RecommendationValidationError('خطة الدخول غير صالحة بصيغتها المرسلة. أعد المعاينة.')
        if not plan.weights_stated:
            raise RecommendationValidationError(
                'حصة دخول غير مذكورة: اذكر حصة كل مستوى صراحة قبل الاعتماد؛ '
                'غير المذكورة ليست صفراً ولن تُستبدل.')
        return plan

    async def create_and_publish_recommendation_async(self, user_id: str, db_session: Session, *, _web_venue_market_quote: Optional[CardObservedQuote] = None,
            _web_market_confirmation_quote: Optional[CardObservedQuote] = None,
            _review_proof=None, _telegram_plan_review=None, **kwargs) -> Tuple[Optional[RecommendationEntity], Dict]:
        """
        Lightweight Creator: التحقق + الحفظ كظل + العودة فوراً.
        هذه الدالة سريعة جداً لضمان استجابة الواجهة.
        """
        from capitalguard.domain.preview_binding import PreviewBindingError, VerifiedRecommendationPreview

        actor_id = _parse_int_user_id(user_id)
        if not isinstance(_review_proof, VerifiedRecommendationPreview):
            raise RecommendationValidationError('A verified recommendation preview is required before saving.')
        try:
            _review_proof.require_terms(actor_id, kwargs)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise RecommendationValidationError('A current verified recommendation preview is required before saving.') from exc
        user = UserRepository(db_session).find_by_telegram_id(actor_id)
        if not user or not user.is_active or user.user_type != UserTypeEntity.ANALYST:
            raise RecommendationValidationError("Only analysts can create recommendations.")
        plan = None
        terms = kwargs.get('entry_plan_terms')
        if terms is not None:
            from capitalguard.domain.entry_plan import EntryPlan, entry_plan_review_digest
            from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry
            from capitalguard.infrastructure.market.market_venue import spot_feed_enabled

            owner = getattr(getattr(self, 'alert_service', None), 'plan_evidence_owner', None)
            plan_review = _telegram_plan_review if type(_telegram_plan_review) is dict else {}
            _telegram_plan_revision = plan_review.get('revision')
            # Two reviewed surfaces, one contract: the Telegram preview review
            # (actor + digest + token) or the signed Web/Mini App preview proof
            # (already verified above; its content hash binds entry_plan_terms).
            # Any Telegram authoring surface (text preview, quick line,
            # editor, guided prices) whose exact terms were reviewed under
            # the actor-bound token and digest.
            telegram_reviewed = (
                isinstance(_telegram_plan_revision, str) and bool(_telegram_plan_revision)
                and plan_review.get('actor_id') == user.telegram_user_id
                and _telegram_plan_revision == kwargs.get('token')
                and plan_review.get('digest') == entry_plan_review_digest(kwargs))
            web_reviewed = _review_proof is not None and not telegram_reviewed
            market_name = {'SPOT': 'Spot', 'FUTURES': 'Futures'}.get(str(kwargs.get('market') or '').strip().upper())
            if (not isinstance(owner, LivePlanEvidenceRegistry) or not user.is_active
                    or market_name is None or (market_name == 'Spot' and not spot_feed_enabled())
                    or str(kwargs.get('side') or '').upper() not in ('LONG', 'SHORT')
                    or (market_name == 'Spot' and str(kwargs.get('side')).upper() != 'LONG')
                    or str(kwargs.get('order_type')).upper() != 'LIMIT'
                    or not (telegram_reviewed or web_reviewed)):
                raise RecommendationValidationError('Structured entry needs the reviewed venue evidence scope.')
            plan = self._plan_terms_or_raise(terms)
            if (not owner.supported(market_name, plan.close_interval_ms)
                    or not self._approved_plan_levels(plan, kwargs)):
                raise RecommendationValidationError('The reviewed plan or ordered market source is not available.')
            if not telegram_reviewed:
                _telegram_plan_revision = _review_proof.attempt_ref

        # تحضير البيانات
        entry = _to_decimal(kwargs['entry'])
        sl = _to_decimal(kwargs['stop_loss'])
        targets = [{'price': _to_decimal(t['price']), 'close_percent': t.get('close_percent', 0.0)} for t in kwargs['targets']]
        asset = kwargs['asset'].strip().upper()
        market, side = _validate_market_and_side(kwargs.get('market', 'Futures'), kwargs['side'])
        explicit_order = kwargs['order_type'].upper()
        native = explicit_order == 'BREAKOUT'
        paper_native = native and getattr(self, 'native_spot_sequence_only', False)
        if native and not getattr(self, 'native_stage_b_acceptance_enabled', False):
            raise RecommendationValidationError('Native BREAKOUT evidence is unavailable.')
        if paper_native:
            if user.telegram_user_id != getattr(self, 'native_spot_paper_analyst', None):
                raise RecommendationValidationError('Native Spot is limited to its dedicated paper analyst.')
            if (market, asset) != ('Spot', 'BTCUSDT'):
                raise RecommendationValidationError('Native BREAKOUT currently requires the BTCUSDT Spot evidence source.')
        # The new explicit kind lives in native_order_kind; never reinterpret
        # STOP_MARKET or an existing LIMIT as BREAKOUT.
        order_type = OrderTypeEnum.LIMIT if native else OrderTypeEnum[explicit_order]
        if order_type == OrderTypeEnum.MARKET:
            from capitalguard.application.services.price_service import PriceService
            asset = PriceService()._normalize_symbol(asset)
        elif any(x is not None for x in (_web_venue_market_quote, _web_market_confirmation_quote,
                                         _review_proof.reviewed_market_entry, kwargs.get('market_entry_band'), kwargs.get('market_slippage_pct'))):
            raise RecommendationValidationError('Invalid venue MARKET confirmation.')
        leverage_x = _validate_leverage_x(kwargs.get('leverage_x'), market)
        target_channel_ids = set(kwargs.get("target_channel_ids") or set())
        if paper_native and target_channel_ids:
            raise RecommendationValidationError('Paper-only native Spot recommendations cannot publish to channels.')
        if target_channel_ids:
            active_channel_ids = {
                channel.telegram_channel_id
                for channel in ChannelRepository(db_session).list_by_analyst(user.id, only_active=True)
            }
            if not target_channel_ids.issubset(active_channel_ids):
                raise RecommendationValidationError("One or more selected channels are not active for this analyst.")
        
        market_audit = {}
        if order_type == OrderTypeEnum.MARKET:
            from capitalguard.domain.preview_binding import (exact_price_delta,
                market_review_terms, price_in_market_review_band, market_outside_review_message)
            if not (isinstance(_web_venue_market_quote, CardObservedQuote) and
                    isinstance(_web_market_confirmation_quote, CardObservedQuote) and _review_proof.market_observation):
                raise RecommendationValidationError('MARKET requires a reviewed venue price. Use LIMIT for an explicitly entered price.')
            if entry != 0 or not user.is_active or kwargs.get('market_entry_band') is not None:
                raise RecommendationValidationError('Invalid venue MARKET confirmation.')
            current = _web_market_confirmation_quote
            reviewed = _web_venue_market_quote
            try:
                observation = _review_proof.market_observation
                if Decimal(_review_proof.reviewed_market_entry) != reviewed.price:
                    raise PreviewBindingError('reviewed market price')
                pct, lower, upper, _ = market_review_terms(kwargs.get('market_slippage_pct'), reviewed.price, side, sl,
                                                          [target['price'] for target in targets])
                if (observation['band'] != {'min': format(lower, 'f'), 'max': format(upper, 'f')} or
                    (reviewed.symbol, reviewed.market) != (asset, market) or
                    reviewed.source not in allowed_venue_quote_sources(market) or observation['source'] != reviewed.source or
                    datetime.fromisoformat(observation['observed_at']) != reviewed.observed_at):
                    raise PreviewBindingError('market evidence')
            except (KeyError, IndexError, TypeError, ValueError, ArithmeticError) as exc:
                raise RecommendationValidationError('المعاينة الموقّعة غير صالحة أو منتهية. اطلب معاينة جديدة؛ لم تُحفظ توصية.') from exc
            if not remaining_web_venue_ms(current, asset, market):
                raise RecommendationValidationError('لا يوجد سعر سوق موثّق وحديث. حدّث السعر ثم اطلب معاينة.')
            if not price_in_market_review_band(current.price, lower, upper):
                raise RecommendationValidationError(market_outside_review_message(reviewed.price, current.price, pct))
            final_entry = exact_storable_price(current.price)
            if final_entry is None:
                raise RecommendationValidationError('لا يمكن حفظ سعر السوق الفعلي بدقّته الأصلية.')
            status = RecommendationStatusEnum.ACTIVE
            market_audit = {'observation': 'PRICE_OBSERVED', 'observed_price': str(final_entry),
                            'entry_source': VENUE, 'venue_observed_at': current.observed_at.isoformat(),
                            'mode': 'MARKET', 'execution_evidence': False, 'confirmed_venue_price': format(current.price, 'f'),
                            'confirmed_price_delta': exact_price_delta(current.price, reviewed.price),
                            'confirmed_venue_observed_at': current.observed_at.isoformat(), 'confirmed_venue_source': current.source,
                            'reviewed_venue_price': format(reviewed.price, 'f'), 'reviewed_venue_observed_at': reviewed.observed_at.isoformat(),
                            'market_slippage_pct': pct}

        else:
            status, final_entry = RecommendationStatusEnum.PENDING, entry

        valid_until = kwargs.get('valid_until')
        if isinstance(valid_until, str):
            try:
                valid_until = datetime.fromisoformat(valid_until)
            except ValueError:
                raise RecommendationValidationError('موعد صلاحية التوصية غير صالح.')
        if valid_until is not None:
            if status != RecommendationStatusEnum.PENDING:
                raise RecommendationValidationError('صلاحية المعلقة تخص التوصيات المعلقة فقط.')
            if not isinstance(valid_until, datetime) or valid_until.tzinfo is None \
                    or valid_until <= datetime.now(timezone.utc):
                raise RecommendationValidationError('موعد صلاحية التوصية يجب أن يكون مستقبلياً بمنطقة زمنية.')

        self.validate_recommendation_data(side, final_entry, sl, targets)
        await self._require_valid_stop_entry(order_type, side, asset, market, final_entry)
        
        # تحويل الأهداف لـ JSON
        targets_db = [{'price': str(t['price']), 'close_percent': str(t['close_percent']) if plan is not None
                       else t['close_percent']} for t in targets]

        if _web_venue_market_quote is not None and not remaining_web_venue_ms(_web_market_confirmation_quote, asset, market):
            raise RecommendationValidationError('A fresh venue-timed price is required. Refresh the form price.')

        if plan is not None and db_session.get_bind().dialect.name != 'postgresql':
            raise RecommendationValidationError('Structured acceptance needs the existing PostgreSQL writer.')

        try:
            _review_proof.require_current()
        except PreviewBindingError as exc:
            raise RecommendationValidationError('A current verified recommendation preview is required before saving.') from exc
        # Allocate layered identity only after the last signed-expiry check.
        rec_public_ref, rec_sequence = IdentityService.recommendation_identity(db_session, user.id)

        # إنشاء الكائن (OR)
        rec = Recommendation(
            public_ref=rec_public_ref,
            analyst_sequence=rec_sequence,
            analyst_id=user.id, asset=asset, side=side, entry=final_entry, stop_loss=sl,
            targets=targets_db, order_type=order_type, status=status, market=market,
            notes=kwargs.get('notes'), leverage_x=leverage_x,
            # Declared remainder contract: written shares below 100 leave
            # the declared remainder open after the targets, so the final
            # target must not auto-close it. An unstated share keeps the
            # D rule (remainder closes at the final target).
            exit_strategy=(ExitStrategyEnum.MANUAL_CLOSE_ONLY
                           if (declared_remainder_percent(targets_db) or 0) > 0
                           else ExitStrategyEnum.CLOSE_AT_FINAL_TP),
            valid_until=valid_until,
            activated_at=datetime.now(timezone.utc) if status == RecommendationStatusEnum.ACTIVE else None,
            # Paper sequence admission needs no feed announcement or outbox handoff. It becomes
            # visible to the independent sequence snapshot only on this transaction's commit;
            # an ephemeral post-commit task must not strand an already accepted paper row.
            is_shadow=not paper_native,
            **({'native_order_kind': 'BREAKOUT', 'native_price_policy': 'WRITTEN_FIXED',
                'native_acceptance_revision': (PAPER_REVISION_PREFIX if paper_native else '') + uuid4().hex,
                'native_eligible_at': datetime.now(timezone.utc)}
               if native else ({'native_order_kind': 'PLAN', 'native_price_policy': 'ENGINE_PLAN',
                    'native_acceptance_revision': 'telegram-plan:' + bounded_plan_revision(_telegram_plan_revision),
                    'entry_plan_terms': plan.as_terms()} if plan is not None else {})),
        )
        
        db_session.add(rec)
        db_session.flush()
        
        # تسجيل حدث الإنشاء
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="CREATED_ACTIVE" if status == RecommendationStatusEnum.ACTIVE else "CREATED_PENDING",
            event_data={
                'entry': str(final_entry),
                **({'recommendation_audit_schema': REC_AUDIT_SCHEMA} if not native else {}),
                **({'explicit_order_kind': explicit_order} if native else {}),
                **({'reviewed_entry_plan': True, 'revision': rec.native_acceptance_revision} if plan is not None else {}),
                **market_audit,
            },
        ))

        if self.outbox_service and target_channel_ids:
            self.outbox_service.enqueue_create_deliveries(
                db_session,
                rec.id,
                target_channel_ids,
            )

        db_session.flush()
        db_session.refresh(rec)
        entity = self.repo._to_entity(rec)
        if entity is None:
            # Hydration of the just-written row failed: this is a failed
            # confirmation, not a queued success. Raising lets the caller's
            # savepoint roll the shadow row, event and outbox back together
            # instead of committing orphans that can never activate.
            raise RecommendationValidationError(
                "تعذّر حفظ التوصية كما رُوجعت؛ لم تُحفظ توصية. أعد فتح المعاينة.")
        return entity, {
            "queued": True,
            "success": [],
            "failed": [],
        }

    # --- P1: the single activation path for every entry point (bot, web, TradingView) ---
    def schedule_activation_after_commit(self, session: Session, rec_id: int, user_db_id: int,
                                         target_channel_ids: Optional[Set[int]] = None) -> None:
        """Run background_publish_and_index once, AFTER the caller's transaction really commits.

        Creation only flushes a shadow row; the caller's unit of work commits it later. Scheduling the activation
        before that commit raced the commit (the task could look for a row that was not visible yet), and the web entry
        point never scheduled it at all, so web recommendations stayed shadow and never reached the trigger index.
        The one-shot hook fires only on a real commit and goes inert on rollback, so a rolled-back creation is never
        activated."""
        loop = asyncio.get_running_loop()
        state = {"done": False}  # listeners cannot be removed while the commit event is dispatching; they just go inert

        # A rollback of any enclosing SAVEPOINT discards the creation, but
        # rollback of an unrelated nested unit opened later does not.
        enclosing = set()
        transaction = session.get_nested_transaction()
        while transaction is not None:
            enclosing.add(transaction)
            transaction = transaction.parent

        def _on_commit(committed_session) -> None:
            # SQLAlchemy emits after_commit on RELEASE SAVEPOINT too. Only
            # the outer commit makes the row visible to the background task.
            if state["done"] or committed_session.in_nested_transaction():
                return
            state["done"] = True
            task = loop.create_task(
                self.background_publish_and_index(rec_id=rec_id, user_db_id=user_db_id, target_channel_ids=target_channel_ids),
                name=f"activate-rec-{rec_id}",
            )
            tasks = self.__dict__.setdefault("_activation_tasks", set())
            tasks.add(task)  # strong reference: a pending task must not be garbage-collected
            task.add_done_callback(tasks.discard)

        def _on_rollback(_sess, previous_transaction) -> None:
            if previous_transaction.parent is None or previous_transaction in enclosing:
                state["done"] = True

        event.listen(session, "after_commit", _on_commit)
        event.listen(session, "after_soft_rollback", _on_rollback)

    # --- ROBUST BACKGROUND TASK (The Fix) ---
    # Seconds to wait before each re-attempt of a failed activation (the first attempt runs at once).
    ACTIVATION_RETRY_DELAYS = (2.0, 10.0, 30.0)

    async def background_publish_and_index(self, rec_id: int, user_db_id: int, target_channel_ids: Optional[Set[int]] = None) -> bool:
        """Activate a saved shadow recommendation, retrying a failed activation.

        A failed activation used to be only logged, leaving the recommendation a silent shadow (or live but missing
        from the trigger index). Every step is idempotent (flip, index insert, symbol announce), so a failed attempt is
        simply repeated. If every attempt fails the analyst is told, so the failure is never silent."""
        attempts = 1 + len(self.ACTIVATION_RETRY_DELAYS)
        for n in range(attempts):
            if n:
                await asyncio.sleep(self.ACTIVATION_RETRY_DELAYS[n - 1])
            if await self._activate_once(rec_id, user_db_id, target_channel_ids):
                return True
            logger.error("[BG Rec %s]: activation attempt %s/%s failed", rec_id, n + 1, attempts)
        try:
            # Do not turn an exhausted paper handoff into a Telegram disclosure.
            # If the durable row cannot be classified, fail closed for notices.
            with independent_read_session() as session:
                stored = self.repo.get(session, rec_id)
                if stored is None or is_native_spot_paper_revision(getattr(stored, 'native_acceptance_revision', None)):
                    return False
        except Exception as _exc:
            _log_swallowed(logger, 'creation_service:activation_notice_scope', _exc, level=logging.WARNING)
            return False
        try:
            await self._notify_user_trade_update(
                user_id=user_db_id,
                text=(f"⚠️ تعذّر تفعيل توصية {getattr(stored, 'asset', '')} بعد {attempts} محاولات "
                      f"خلال مهلة الظل المعلنة ({int(sum(self.ACTIVATION_RETRY_DELAYS))} ثانية من إعادة المحاولة). "
                      "التوصية محفوظة لكنها غير مفعّلة بعد، ولم تُحذف. "
                      "الخطوة: راجعها في محفظتك ثم تواصل مع إدارة CapitalGuard إن بقيت غير مفعّلة."),
            )
        except Exception as _exc:
            _log_swallowed(logger, "creation_service:activation_failed_notice", _exc, level=logging.WARNING)
        return False

    async def _activate_once(self, rec_id: int, user_db_id: int, target_channel_ids: Optional[Set[int]] = None) -> bool:
        """One activation attempt. True only when the flip and the trigger indexing both succeeded."""
        logger.info(f"[BG Rec {rec_id}]: Starting background process...")
        
        try:
            with session_scope() as session:
                # 1. التحقق من وجود الصفقة
                rec_orm = self.repo.get(session, rec_id)
                if not rec_orm:
                    logger.error(f"[BG Rec {rec_id}]: ORM object not found.")
                    return False

                # 2. Publication delivery belongs exclusively to PublicationOutboxService.
                # This compatibility task only finalizes the Core record and monitoring index.
                rec_entity = self.repo._to_entity(rec_orm)
                success_count = 0
                publish_error = None

                if rec_entity:
                    logger.info(
                        "[BG Rec %s]: Publication is queued in Outbox; direct Telegram delivery is disabled.",
                        rec_id,
                    )

                # The native path does not clear the existing no-effect latch
                # until this same follow-up has indexed and announced the symbol.
                # Delivery stays independent and outside the latch.
                if is_native_spot_paper_revision(getattr(rec_orm, 'native_acceptance_revision', None)):
                    # The native Spot polling owner independently reads committed paper rows.
                    # Do not announce the symbol or notify Telegram for this dedicated case.
                    paper_analyst = getattr(self, 'native_spot_paper_analyst', None)
                    current = self.repo.get_for_update(session, rec_id)
                    author = UserRepository(session).find_by_id(current.analyst_id) if current else None
                    if (not getattr(self, 'native_spot_sequence_only', False) or not author or author.user_type != UserTypeEntity.ANALYST
                            or author.telegram_user_id != paper_analyst or target_channel_ids):
                        return False
                    current.is_shadow = False
                    return True
                native_handoff = getattr(rec_orm, "native_order_kind", None) is not None
                alert_service = self.alert_service
                if not alert_service:
                    logger.critical(f"[BG Rec {rec_id}]: AlertService missing. Monitoring handoff not completed.")
                    return False
                if native_handoff:
                    status_str = rec_orm.status.value
                else:
                    try:
                        from capitalguard.application.services.lifecycle_service import LifecycleService
                        current = self.repo.get_for_update(session, rec_id)
                        if current is None:
                            return False
                        session.refresh(current)
                        status_str = current.status.value
                        LifecycleService.stage_recommendation_audit_handoff(session, current)
                        session.commit()
                    except Exception as e:
                        logger.critical(f"[BG Rec {rec_id}]: FATAL DB ERROR during commit ({type(e).__name__})")
                        return False # لا نرسل رسالة نجاح إذا فشل التثبيت

                # 4. الفهرسة (Indexing) - بعد التأكد من التثبيت
                # هذه الخطوة تعيد قراءة البيانات النظيفة من قاعدة البيانات
                try:
                    rec_orm_fresh = self.repo.get(session, rec_id)
                    if getattr(rec_orm_fresh, 'native_order_kind', None) == 'PLAN':
                        trigger_data = alert_service.build_trigger_data_from_orm(
                            rec_orm_fresh, committed_plan_handoff=True)
                    else:
                        trigger_data = alert_service.build_trigger_data_from_orm(rec_orm_fresh)
                    if not trigger_data:
                        logger.error(f"[BG Rec {rec_id}]: No trigger data built; the trade would not be tracked.")
                        return False
                    # The existing retry must see an index failure for scalar handoffs too.
                    await alert_service.add_trigger_data(trigger_data, required=True, session=session)
                    if native_handoff:
                        await _publish_symbol_event(trigger_data["asset"], trigger_data["market"], required=True)
                    else:
                        await _publish_symbol_event(trigger_data.get("asset", ""),
                                                    trigger_data.get("market", "Futures"))
                    logger.info(f"[BG Rec {rec_id}]: Added to Monitoring Index.")
                except Exception as e:
                    logger.error(f"[BG Rec {rec_id}]: Indexing failed (Non-fatal) ({type(e).__name__})")
                    return False

                if native_handoff:
                    session.execute(
                        text("UPDATE recommendations SET is_shadow = :val WHERE id = :rid"),
                        {"val": False, "rid": rec_id},
                    )
                    session.commit()

                # 5. إشعار المحلل (فقط إذا نجح التثبيت)
                try:
                    state_emoji = "▶️" if status_str == "ACTIVE" else "⏳"
                    _channel_title = _post_link = _qualified = None
                    try:
                        from capitalguard.infrastructure.db.models import Channel, PublishedMessage
                        from capitalguard.interfaces.telegram.private_face import post_link as _pl
                        _pub = (session.query(PublishedMessage.telegram_channel_id,
                                              PublishedMessage.telegram_message_id)
                                .filter(PublishedMessage.recommendation_id == rec_id).first())
                        if _pub:
                            _ch = session.query(Channel.title, Channel.username).filter(
                                Channel.telegram_channel_id == _pub[0]).first()
                            _channel_title = _ch[0] if _ch else None
                            _post_link = _pl(_ch[1] if _ch else None, _pub[0], _pub[1])
                    except Exception as _exc:
                        _log_swallowed(logger, "creation_service:pin_receipt_channel", _exc, level=logging.WARNING)
                    _qualified = getattr(rec_orm, 'public_ref', None) or None
                    msg = build_pin_success_message(
                        rec_orm.asset, status_str, state_emoji,
                        channel_title=_channel_title, post_link=_post_link,
                        qualified_ref=_qualified)
                    
                    await self._notify_user_trade_update(user_id=user_db_id, text=msg)
                except Exception as _exc: _log_swallowed(logger, "creation_service:467", _exc, level=logging.WARNING)
                return True

        except Exception as e:
            logger.error(f"[BG Rec {rec_id}]: UNHANDLED CRASH ({type(e).__name__})")
            return False

    @staticmethod
    def _shadow_tracked_rec_cap(db_session: Session, new_trade) -> None:
        """Plans and caps PR 4, SHADOW: log what the tracked-rec cap would decide. Refuses nothing, never raises."""
        from capitalguard.application.services.entitlement_service import EntitlementService

        EntitlementService().shadow_tracked_rec_cap(db_session, new_trade)

    async def create_watch_from_review_async(self, user_id: str, trade_data: Dict[str, Any], original_text: Optional[str],
                                             original_published_at: Optional[datetime], channel_info: Optional[Dict[str, Any]],
                                             db_session: Session) -> Dict[str, Any]:
        """M3 first caller adapter (review card, WATCH action). Refuses with a stable `code`, never a generic error:
        PUBLISH_TIME_MISSING (no fallback to created_at: it would rebase the 30-day expiry),
        and the SignalCandidate codes (ENTRY_PENDING, MARKET_UNKNOWN, ...). Everything else is the real writer."""
        from capitalguard.domain.signal_candidate import CandidateError, from_reading

        def _refuse(code: str) -> Dict[str, Any]:
            return {'success': False, 'code': code, 'error': f'Watch item was not created ({code}).'}

        if original_published_at is None:
            return _refuse('PUBLISH_TIME_MISSING')
        try:
            candidate = from_reading(trade_data, original_published_at=original_published_at, channel_info=channel_info,
                                     source_kind="FORWARD", source_text=original_text)
        except CandidateError as exc:
            return _refuse(str(exc))
        return await self.create_watch_from_candidate(user_id, candidate, original_text, db_session)

    async def create_watch_from_candidate(self, user_id: str, candidate: Any, original_text: Optional[str], db_session: Session) -> Dict[str, Any]:
        """M3 first WATCH writer: a tracked-outside-the-portfolio item from a SignalCandidate. It goes through the single
        creation hinge (same validation, dedup, channel, market and arrival handling). Status WATCHLIST and tracking_kind
        WATCH are constants here, never parameters, so this can never create an ACTIVATED or personal row. Entry rule: the
        candidate always carries a numeric entry (a pending MARKET/ZONE entry is resolved before a candidate exists), so
        the row stores that number as its entry. Only the caller is gated; nothing calls this yet."""
        trade_data = {
            'asset': candidate.asset, 'side': candidate.side, 'entry': candidate.entry, 'stop_loss': candidate.stop_loss,
            'targets': [{'price': t.price, 'close_percent': t.close_percent} for t in candidate.targets],
            'market': candidate.market, 'market_source': 'ASSUMED' if candidate.market_assumed else 'STATED',
        }
        channel_info = {'id': candidate.channel_id, 'title': candidate.channel_title} if candidate.channel_id else None
        return await self.create_trade_from_forwarding_async(
            user_id=user_id, trade_data=trade_data, original_text=original_text, db_session=db_session,
            status_to_set=_WATCH_STATUS, original_published_at=candidate.original_published_at, channel_info=channel_info,
            source_type=candidate.source_kind, tracking_kind=_WATCH_KIND,
        )

    # --- Public API - Create Trade (Trader) ---
    async def create_trade_from_forwarding_async(
        self, 
        user_id: str, 
        trade_data: Dict[str, Any], 
        original_text: Optional[str], 
        db_session: Session,
        status_to_set: str, 
        original_published_at: Optional[datetime],
        channel_info: Optional[Dict[str, Any]],
        source_type: Optional[str] = None,
        tracking_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Core Algorithm - R1: Trader Copy/Forward or direct input.
        `tracking_kind` None keeps every existing caller unchanged (a legacy/personal row). "WATCH" (M3) marks an item tracked
        outside the portfolio; it is only ever a WATCHLIST row, so any other status with WATCH is refused."""
        source_type = source_type or trade_data.get("source_type") or "FORWARD"
        if tracking_kind is not None and (tracking_kind not in ("PERSONAL", "WATCH") or (tracking_kind == "WATCH" and status_to_set != "WATCHLIST")):
            return {'success': False, 'error': 'Invalid tracking kind for this status.'}
        trader_user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not trader_user:
            return {'success': False, 'error': 'User not found'}
        
        try:
            entry_dec = trade_data['entry']
            sl_dec = trade_data['stop_loss']
            targets_list_validated = trade_data['targets']
            try:
                self._validate_recommendation_data(trade_data['side'], entry_dec, sl_dec, targets_list_validated)
            except ValueError as validation_exc:
                # User-facing contract: only our own static domain validation
                # texts from _validate_recommendation_data pass through.
                logger.warning(f"Validation fail forward trade user {user_id} ({type(validation_exc).__name__})")
                db_session.rollback()
                return {'success': False, 'error': str(validation_exc)}
            targets_for_db = [{'price': str(t['price']), 'close_percent': t.get('close_percent', 0.0)} for t in targets_list_validated]

            # Futures-only holds on EVERY creation path: user_trades has no market column, so the
            # guard reads the input's market. Leverage is optional; what arrives unclear stays empty.
            from capitalguard.interfaces.telegram.leverage_text import strict_leverage
            trade_leverage_x = strict_leverage(trade_data.get('leverage_x'))
            if trade_leverage_x is not None and str(trade_data.get('market') or '').strip().upper() == 'SPOT':
                logger.warning(f"Leverage refused on Spot forward trade user {user_id}")
                db_session.rollback()
                return {'success': False, 'error': 'Leverage applies to Futures only; Spot trades carry no leverage.'}

            source_channel_id = int((channel_info or {}).get('id') or 0)
            watched_channel = get_channel_following(db_session, trader_user.id, source_channel_id, lock=True) if source_channel_id else None
            if watched_channel is not None and not watched_channel.is_active:
                return {'success': False, 'error': 'متابعة الإشارات الجديدة من هذه القناة متوقفة. استأنف المتابعة أولاً.'}
            dedup_decision = self.dedup_service.check_and_record(
                db_session,
                user_id=trader_user.id,
                source_channel_id=source_channel_id,
                asset=trade_data['asset'],
                side=trade_data['side'],
                entry=entry_dec,
                stop_loss=sl_dec,
                targets=targets_for_db,
                source_text=original_text,
            )
            if dedup_decision.duplicate:
                result = {
                    'success': False,
                    'duplicate': True,
                    'error': 'Duplicate signal already tracked within deduplication window.',
                    'fingerprint': dedup_decision.fingerprint,
                }
                # M3: when the earlier copy is a live tracked (WATCH) item, say so and point to the conversion command.
                _ledger = getattr(dedup_decision, "ledger", None)
                if getattr(_ledger, "entity_type", None) == 'user_trade':
                    _prior = db_session.get(UserTrade, _ledger.entity_id) if _ledger.entity_id else None
                    if _prior is not None and _prior.user_id == trader_user.id and not _prior.is_personal and _prior.status == UserTradeStatusEnum.WATCHLIST:
                        result['watch_trade_id'] = _prior.id
                        result['error'] = 'This signal is already tracked as a watch item. Convert that watch item to a personal trade instead of forwarding it again.'
                return result

            if source_channel_id:
                channel_tg_id = source_channel_id
                channel_catalog = IdentityService.ensure_channel_catalog(
                    db_session, channel_tg_id, title=channel_info.get('title')
                )
                if not watched_channel:
                    logger.info(f"Creating new WatchedChannel '{channel_info.get('title')}' for user {trader_user.id}")
                    watched_channel = WatchedChannel(
                        user_id=trader_user.id,
                        channel_catalog_id=channel_catalog.id,
                        telegram_channel_id=channel_tg_id,
                        channel_title=channel_info.get('title'),
                        is_active=True
                    )
                    db_session.add(watched_channel)
                    db_session.flush()
                elif watched_channel.channel_catalog_id is None:
                    watched_channel.channel_catalog_id = channel_catalog.id
                    db_session.flush()

            _arrival = trade_data.get('arrival') if isinstance(trade_data.get('arrival'), dict) else None  # a caller-supplied arrival is kept; otherwise it is captured AFTER the commit (below)
            trade_public_ref, trade_sequence = IdentityService.trade_identity(db_session, trader_user.id)
            new_trade = UserTrade(
                public_ref=trade_public_ref,
                trader_sequence=trade_sequence,
                user_id=trader_user.id,
                leverage_x=trade_leverage_x,
                market=_stored_market(trade_data.get('market')) or "Futures",
                market_assumed=_market_assumed(trade_data),
                **_arrival_fields(dict(trade_data, arrival=_arrival)),
                asset=trade_data['asset'],
                side=trade_data['side'],
                entry=entry_dec,
                stop_loss=sl_dec,
                targets=targets_for_db,
                status=UserTradeStatusEnum[status_to_set],
                tracking_kind=tracking_kind,
                open_size_percent=Decimal("100.00"),   # the live column is NOT NULL with no server default (migration 20251208 dropped it)
                source_forwarded_text=original_text,
                source_type=source_type,
                original_published_at=original_published_at,
                watched_channel_id=watched_channel.id if watched_channel else None,
                activated_at=None,
                profit_stop_mode=str(trade_data.get("profit_stop_mode", "NONE")),
                profit_stop_price=trade_data.get("profit_stop_price"),
                profit_stop_trailing_value=trade_data.get("profit_stop_trailing_value"),
                profit_stop_trailing_unit=trade_data.get("profit_stop_trailing_unit"),
                profit_stop_active=bool(trade_data.get("profit_stop_active", False)),
                break_even_after_profit_pct=trade_data.get("break_even_after_profit_pct"),
                break_even_buffer=trade_data.get("break_even_buffer", 0),
            )
            db_session.add(new_trade)
            db_session.flush()
            self._shadow_tracked_rec_cap(db_session, new_trade)
            db_session.add(UserTradeEvent(
                user_trade_id=new_trade.id,
                event_type="LOGGED_DIRECT_INPUT" if source_type == "DIRECT_INPUT" else "FORWARDED",
                event_data={
                    "source_type": source_type,
                    "status": status_to_set,
                    "asset": new_trade.asset,
                    **({"tracking_kind": tracking_kind} if tracking_kind else {}),
                },
            ))
            db_session.flush()
            self.dedup_service.mark_entity(
                dedup_decision.ledger,
                entity_type='user_trade',
                entity_id=new_trade.id,
            )
            
            if self.alert_service:
                db_session.refresh(new_trade, attribute_names=['user'])
                trigger_data = self.alert_service.build_trigger_data_from_orm(new_trade)
                if trigger_data:
                    await self.alert_service.add_trigger_data(trigger_data, session=db_session)
                    # ✅ P1-FIX: إخبار PriceStreamer بالرمز الجديد فوراً
                    await _publish_symbol_event(
                        trigger_data.get("asset", ""),
                        trigger_data.get("market", "Futures"),
                    )
                else:
                    logger.error(f"Failed to build trigger data for new UserTrade {new_trade.id}")
            
            if _arrival is None and original_published_at is not None:
                _schedule_arrival_after_commit(db_session, new_trade.id, new_trade.asset, _stored_market(trade_data.get('market')) or "Futures", original_published_at)
            logger.info(f"UserTrade {new_trade.id} created for user {user_id} with status {status_to_set}.")
            return {
                'success': True,
                'trade_id': new_trade.id,
                'public_ref': new_trade.public_ref,
                'display_ref': IdentityService.display_ref(trader_user.user_code or f'USR-{trader_user.id:06d}', 'T', new_trade.trader_sequence),
                'asset': new_trade.asset,
            }

        except ValueError as e:
            # Deep ValueErrors (dedup/int/identity construction) are internal:
            # static user text, typed log only.
            logger.warning(f"Invalid data on forward trade user {user_id} ({type(e).__name__})")
            db_session.rollback()
            return {'success': False, 'error': 'Invalid data creating trade.'}
        except Exception as e:
            logger.error(f"Error create trade forward user {user_id} ({type(e).__name__})")
            db_session.rollback()
            return {'success': False, 'error': 'Internal error saving trade.'}

    async def create_trade_from_recommendation(self, user_id: str, rec_id: int, db_session: Session, *, plan_source_grant=None, scalar_source_grant=None) -> Dict[str, Any]:
        """Core Algorithm: Trader Activate Rec"""
        trader_user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not trader_user: return {'success': False, 'error': 'User not found'}
        
        # Serialize follower creation with source closure. A waiting follower reads the committed status.
        rec_orm = self.repo.get_for_update(db_session, rec_id)
        if not rec_orm: return {'success': False, 'error': 'Signal not found'}
        is_plan = getattr(rec_orm, 'native_order_kind', None) == 'PLAN'
        plan_source = None
        if is_plan:
            from capitalguard.application.services.plan_source_access import PlanSourceGrant, resolve_plan_source
            from capitalguard.domain.entry_plan import reviewed_plan_terms

            if (not trader_user.is_active or type(plan_source_grant) is not PlanSourceGrant
                    or plan_source_grant.actor_telegram_id != trader_user.telegram_user_id
                    or plan_source_grant.source.recommendation_id != rec_id
                    or reviewed_plan_terms(rec_orm.native_order_kind, rec_orm.native_acceptance_revision,
                                            rec_orm.entry_plan_terms) is None):
                return {'success': False, 'error': 'The specific published source is not available for following.'}
            plan_source = resolve_plan_source(db_session, plan_source_grant.source.delivery_id)
            if plan_source != plan_source_grant.source:
                return {'success': False, 'error': 'The specific published source is not available for following.'}
        scalar_source = None
        if scalar_source_grant is not None:
            if (is_plan or type(scalar_source_grant) is not ScalarSourceGrant or not trader_user.is_active
                    or scalar_source_grant.actor_telegram_id != trader_user.telegram_user_id
                    or scalar_source_grant.source.recommendation_id != rec_id):
                return {'success': False, 'error': 'رابط مصدر المتابعة غير متاح.'}
            asserted = scalar_source_grant.source
            scalar_source = resolve_scalar_source(db_session, delivery_id=asserted.delivery_id, rec_id=rec_id)
            if scalar_source != asserted:
                return {'success': False, 'error': 'رابط مصدر المتابعة غير متاح.'}
        if is_native_spot_paper_revision(getattr(rec_orm, 'native_acceptance_revision', None)):
            return {'success': False, 'error': 'Native Spot paper recommendations cannot be followed.'}

        existing_trade = self.repo.find_user_trade_by_source_id(db_session, trader_user.id, rec_id)
        if existing_trade:
            return {'success': False, 'error': 'You are already tracking this signal.'}
        
        try:
            rec_status = rec_orm.status
            if rec_status == RecommendationStatusEnum.PENDING:
                user_trade_status = UserTradeStatusEnum.PENDING_ACTIVATION
                user_trade_activated_at = None
            elif rec_status == RecommendationStatusEnum.ACTIVE:
                user_trade_status = UserTradeStatusEnum.ACTIVATED
                user_trade_activated_at = rec_orm.activated_at or datetime.now(timezone.utc)
            else: # CLOSED
                return {'success': False, 'error': 'This signal is already closed.'}

            if is_plan:
                # A linked paper observation, not an independently filled position.
                user_trade_status, user_trade_activated_at = UserTradeStatusEnum.WATCHLIST, None

            watched_channel = None
            channel_catalog = None
            source_channel = None
            if rec_orm.channel_id:
                source_channel = db_session.query(Channel).filter(Channel.id == rec_orm.channel_id).first()
            published_source = plan_source or scalar_source
            exact_channel = published_source.channel_id if published_source is not None else getattr(source_channel, 'telegram_channel_id', None)
            channel_title = getattr(source_channel, 'title', None) if getattr(source_channel, 'telegram_channel_id', None) == exact_channel else None
            if exact_channel:
                watched_channel = get_channel_following(db_session, trader_user.id, exact_channel, lock=True)
                if watched_channel is not None and not watched_channel.is_active:
                    return {'success': False, 'error': 'متابعة الإشارات الجديدة من هذه القناة متوقفة. استأنف المتابعة أولاً.'}
                channel_catalog = IdentityService.ensure_channel_catalog(db_session, exact_channel, title=channel_title)
                if not watched_channel:
                    watched_channel = WatchedChannel(
                        user_id=trader_user.id,
                        channel_catalog_id=channel_catalog.id,
                        telegram_channel_id=exact_channel,
                        channel_title=channel_title,
                        is_active=True,
                    )
                    db_session.add(watched_channel)
                    db_session.flush()
                elif watched_channel.channel_catalog_id is None:
                    watched_channel.channel_catalog_id = channel_catalog.id
                    db_session.flush()

            trade_public_ref, trade_sequence = IdentityService.trade_identity(db_session, trader_user.id)
            new_trade = UserTrade( 
                public_ref=trade_public_ref,
                trader_sequence=trade_sequence,
                user_id=trader_user.id, 
                asset=rec_orm.asset, 
                market=_stored_market(getattr(rec_orm, "market", None)),
                side=rec_orm.side, 
                entry=rec_orm.entry, 
                stop_loss=rec_orm.stop_loss, 
                targets=rec_orm.targets, 
                status=user_trade_status, 
                activated_at=user_trade_activated_at, 
                original_published_at=rec_orm.created_at,
                source_recommendation_id=rec_orm.id,
                source_type="TRACKED_RECOMMENDATION",
                watched_channel_id=watched_channel.id if watched_channel else None,
                open_size_percent=getattr(rec_orm, "open_size_percent", Decimal("100.00")),
                profit_stop_mode=getattr(rec_orm, "profit_stop_mode", "NONE"),
                profit_stop_price=getattr(rec_orm, "profit_stop_price", None),
                profit_stop_trailing_value=getattr(rec_orm, "profit_stop_trailing_value", None),
                profit_stop_trailing_unit=getattr(rec_orm, "profit_stop_trailing_unit", None),
                profit_stop_active=bool(getattr(rec_orm, "profit_stop_active", False)),
                break_even_after_profit_pct=getattr(rec_orm, "break_even_after_profit_pct", None),
                break_even_buffer=getattr(rec_orm, "break_even_buffer", Decimal("0")),
                # A tracked trade inherits the source recommendation's stored leverage (Futures display only).
                leverage_x=getattr(rec_orm, "leverage_x", None),
                **({'tracking_kind': 'WATCH', 'entry_plan_terms': rec_orm.entry_plan_terms} if is_plan else {}),
            )
            db_session.add(new_trade)
            db_session.flush()
            if not is_plan:
                self._shadow_tracked_rec_cap(db_session, new_trade)
            db_session.add(UserTradeEvent(
                user_trade_id=new_trade.id,
                event_type="TRACKING_STARTED",
                event_data={
                    "source_type": "TRACKED_RECOMMENDATION",
                    "mode": "MANUAL",
                    "source_recommendation_id": rec_orm.id,
                    "source_public_ref": rec_orm.public_ref,
                    "source_status": rec_status.value,
                    **({'copied_source_plan': True, 'revision': rec_orm.native_acceptance_revision,
                        'plan_source_delivery_id': plan_source.delivery_id} if is_plan else {}),
                    **({'scalar_source_delivery_id': scalar_source.delivery_id,
                        'scalar_source_message_id': scalar_source.message_id} if scalar_source is not None else {}),
                    "channel_code": getattr(channel_catalog, "channel_code", None),
                },
            ))
            db_session.flush()
            
            if self.alert_service and not is_plan:
                db_session.refresh(new_trade, attribute_names=['user'])
                trigger_data = self.alert_service.build_trigger_data_from_orm(new_trade)
                if trigger_data:
                    await self.alert_service.add_trigger_data(trigger_data, session=db_session)
                    # ✅ P1-FIX: إخبار PriceStreamer بالرمز الجديد فوراً
                    await _publish_symbol_event(
                        trigger_data.get("asset", ""),
                        trigger_data.get("market", "Futures"),
                    )

            if not is_plan and rec_orm.created_at is not None:  # same set-once, after-commit capture as a forwarded trade: the price at the ORIGINAL publish time
                _schedule_arrival_after_commit(db_session, new_trade.id, new_trade.asset, _stored_market(getattr(rec_orm, "market", None)) or "Futures", rec_orm.created_at)
            logger.info(f"UserTrade {new_trade.id} created user {user_id} tracking Rec {rec_id} with status {user_trade_status.value}.")
            return {
                'success': True,
                'trade_id': new_trade.id,
                'public_ref': new_trade.public_ref,
                'display_ref': IdentityService.display_ref(trader_user.user_code or f'USR-{trader_user.id:06d}', 'T', new_trade.trader_sequence),
                'source_recommendation_id': rec_orm.id,
                'source_public_ref': rec_orm.public_ref,
                'source_analyst_code': getattr(getattr(rec_orm, 'analyst', None), 'analyst_code', None),
                'channel_code': getattr(channel_catalog, 'channel_code', None),
                'status': new_trade.status.value,
                'asset': new_trade.asset,
            }
        
        except Exception as e:
            logger.error(f"Error create trade from rec user {user_id}, rec {rec_id} ({type(e).__name__})")
            db_session.rollback()
            return {'success': False, 'error': 'Internal error tracking signal.'}
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/creation_service.py ---
