#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/trade_service.py ---
# File: src/capitalguard/application/services/trade_service.py
# Version: v33.0.0-R3-FINAL (Postgres Fix + R3 Architecture)
# ✅ THE FIX:
#    1. (Postgres) Replaced invalid SQL 'SELECT DISTINCT ... ORDER BY' with Python-side deduplication
#       in 'get_recent_assets_for_user'.
#    2. (Architecture) Fully aligned with R3 (CreationService, LifecycleService, AlertService).
#    3. (Enum) Removed all references to legacy statuses (STOPPED, TAKE_PROFIT).
# 🎯 IMPACT: Stable, crash-free service compatible with PostgreSQL and the new architecture.

from __future__ import annotations
import logging
import asyncio
import inspect
from typing import List, Optional, Tuple, Dict, Any, Set, Union
from types import SimpleNamespace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from sqlalchemy.orm import Session
from sqlalchemy import func, select, and_
from sqlalchemy.orm import selectinload

# Infrastructure & Domain Imports
from capitalguard.infrastructure.db.uow import session_scope, independent_read_session
from capitalguard.infrastructure.db.models import (
    PublishedMessage, Recommendation, RecommendationEvent, User,
    RecommendationStatusEnum, UserTrade, 
    OrderTypeEnum, ExitStrategyEnum,
    UserTradeStatusEnum, 
    WatchedChannel,
    UserTradeEvent
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, ChannelRepository, UserRepository
)
from capitalguard.domain.entities import (
    Recommendation as RecommendationEntity,
    RecommendationStatus as RecommendationStatusEntity,
    OrderType, ExitStrategy, UserType as UserTypeEntity
)
from capitalguard.domain.value_objects import Symbol, Side, Price, Targets, close_percent_total_is_valid, targets_share_precision_error
from capitalguard.domain.financial_metrics import price_return_pct
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

from capitalguard.application.services.plan_source_access import authorize_plan_source, carries_plan

# Type-only imports
if False:
    from .alert_service import AlertService
    from .price_service import PriceService
    from .market_data_service import MarketDataService
    from .creation_service import CreationService
    from .lifecycle_service import LifecycleService

logger = logging.getLogger(__name__)

# ---------------------------
# (Internal Helper Functions)
# ---------------------------
def _to_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
    if isinstance(value, Decimal):
        return value if value.is_finite() else default
    if value is None:
        return default
    try:
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except (InvalidOperation, TypeError, ValueError):
        return default

def _format_price(price: Any) -> str:
    price_dec = _to_decimal(price)
    return "N/A" if not price_dec.is_finite() else f"{price_dec:g}"

def _parse_int_user_id(user_id: Any) -> Optional[int]:
    try:
        if user_id is None:
            return None
        user_str = str(user_id).strip()
        return int(user_str) if len(user_str) <= 20 and user_str.lstrip('-').isdecimal() else None
    except (TypeError, ValueError, AttributeError):
        return None

# ---------------------------
# TradeService Class
# ---------------------------


class TradeService:
    """
    [R3 Facade]
    The central read/write coordinator for trading operations.
    Includes Proxies to CreationService and LifecycleService.
    """
    def __init__(
        self,
        repo: RecommendationRepository,
        notifier: Any,
        market_data_service: "MarketDataService",
        price_service: "PriceService",
        creation_service: "CreationService", # Injected
        lifecycle_service: "LifecycleService" # Injected
    ):
        self.repo = repo
        self.notifier = notifier
        self.market_data_service = market_data_service
        self.price_service = price_service
        self.creation_service = creation_service
        self.lifecycle_service = lifecycle_service
        self.alert_service: Optional["AlertService"] = None # Injected later

    # --- Internal DB / Notifier Helpers ---
    
    async def _commit_and_dispatch(self, db_session: Session, orm_object: Union[Recommendation, UserTrade], rebuild_alerts: bool = True):
        # Proxy to LifecycleService logic if needed, or keep local for now as it uses alert_service directly
        # For R3, we keep this logic here as it orchestrates the alert service update
        item_id = getattr(orm_object, 'id', 'N/A')
        item_type = type(orm_object).__name__
        try:
            db_session.commit()
            db_session.refresh(orm_object)
            logger.debug(f"Committed {item_type} ID {item_id}")
        except Exception as commit_err:
            logger.error("Commit failed %s ID %s (%s)", item_type, item_id, type(commit_err).__name__)
            db_session.rollback()
            raise

        if isinstance(orm_object, Recommendation):
            rec_orm = orm_object
            if rebuild_alerts and self.alert_service:
                try:
                    logger.info(f"Scheduling alert index rebuild for Rec ID {item_id}...")
                    self.alert_service.schedule_rebuild_index()
                except Exception as alert_err:
                    logger.error("Alert rebuild fail Rec ID %s (%s)", item_id, type(alert_err).__name__)

            updated_entity = self.repo._to_entity(rec_orm)
            if updated_entity:
                try: await self.notify_card_update(updated_entity, db_session)
                except Exception as notify_err: logger.error("Notify fail Rec ID %s (%s)", item_id, type(notify_err).__name__)
            else: logger.error(f"Failed conv ORM Rec {item_id} to entity")
        
        elif isinstance(orm_object, UserTrade):
             if rebuild_alerts and self.alert_service:
                try:
                    logger.info(f"Scheduling alert index rebuild for UserTrade ID {item_id}...")
                    self.alert_service.schedule_rebuild_index()
                except Exception as alert_err:
                    logger.error("Alert rebuild fail UserTrade ID %s (%s)", item_id, type(alert_err).__name__)

    async def _call_notifier_maybe_async(self, fn, *args, **kwargs):
        if inspect.iscoroutinefunction(fn): return await fn(*args, **kwargs)
        else: loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, fn, *args, **kwargs)

    async def notify_card_update(self, rec_entity: RecommendationEntity, db_session: Session):
        if getattr(rec_entity, "is_shadow", False): return
        try:
            published_messages = self.repo.get_published_messages(db_session, rec_entity.id)
            if not published_messages: return
            tasks = [ self._call_notifier_maybe_async( self.notifier.edit_recommendation_card_by_ids, channel_id=msg.telegram_channel_id, message_id=msg.telegram_message_id, rec=rec_entity) for msg in published_messages ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception): logger.error("Notify task fail Rec ID %s (%s)", rec_entity.id, type(res).__name__)
        except Exception as e: logger.error("Error fetch/update pub messages Rec ID %s (%s)", rec_entity.id, type(e).__name__)

    def notify_reply(self, rec_id: int, text: str, db_session: Session):
        rec_orm = self.repo.get(db_session, rec_id)
        if not rec_orm or getattr(rec_orm, "is_shadow", False): return
        published_messages = self.repo.get_published_messages(db_session, rec_id)
        for msg in published_messages: asyncio.create_task(self._call_notifier_maybe_async( self.notifier.post_notification_reply, chat_id=msg.telegram_channel_id, message_id=msg.telegram_message_id, text=text ))

    async def _notify_user_trade_update(self, user_id: int, text: str):
        try:
            with independent_read_session() as session:
                user = UserRepository(session).find_by_id(user_id)
                if not user:
                    logger.warning(f"Cannot notify UserTrade update, user DB ID {user_id} not found.")
                    return
                telegram_user_id = user.telegram_user_id
            
            await self._call_notifier_maybe_async(
                self.notifier.send_private_text, 
                chat_id=telegram_user_id, 
                text=text
            )
        except Exception as e:
            logger.error("Failed to send private notification to user %s (%s)", user_id, type(e).__name__)

    # --- Validation (Proxied to CreationService usually, but kept here for internal use if needed) ---
    def _validate_recommendation_data(self, side: str, entry: Decimal, stop_loss: Decimal, targets: List[Dict[str, Any]]):
        # This logic is duplicated in CreationService, but TradeService might need it for updates
        side_upper = (str(side) or "").upper()
        if not all(v is not None and isinstance(v, Decimal) and v.is_finite() and v > 0 for v in [entry, stop_loss]): raise ValueError("Entry and SL must be positive finite Decimals.")
        if not targets or not isinstance(targets, list): raise ValueError("Targets must be a non-empty list.")
        target_prices: List[Decimal] = []
        for i, t in enumerate(targets):
            if not isinstance(t, dict) or 'price' not in t: raise ValueError(f"Target {i+1} invalid format.")
            price = _to_decimal(t.get('price'))
            if not price.is_finite() or price <= 0: raise ValueError(f"Target {i+1} price invalid.")
            target_prices.append(price)
        if not target_prices: raise ValueError("No valid target prices found.")
        precision_error = targets_share_precision_error(targets)
        if precision_error: raise ValueError(precision_error)
        if not close_percent_total_is_valid(targets): raise ValueError("Targets close percentages must total at most 100.")
        if side_upper == "LONG" and stop_loss >= entry: raise ValueError("LONG SL must be < Entry.")
        if side_upper == "SHORT" and stop_loss <= entry: raise ValueError("SHORT SL must be > Entry.")
        if side_upper == "LONG" and any(p <= entry for p in target_prices): raise ValueError("LONG targets must be > Entry.")
        if side_upper == "SHORT" and any(p >= entry for p in target_prices): raise ValueError("SHORT targets must be < Entry.")

    # --- Publishing (Internal) ---
    # --- Background Publishing Task (ADR-001) ---
    async def background_publish_and_index(
        self,
        rec_id: int,
        user_db_id: int,
        target_channel_ids: Optional[Set[int]] = None
    ):
        """P1: kept as a delegate. There is one activation path (CreationService); the former direct-publish copy
        here bypassed the outbox and skipped the symbol feed announcement."""
        return await self.creation_service.background_publish_and_index(
            rec_id=rec_id, user_db_id=user_db_id, target_channel_ids=target_channel_ids
        )

    # --- Read Utilities (FIXED for Postgres) ---
    def get_recent_assets_for_user(self, db_session: Session, user_telegram_id: str, limit: int = 5) -> List[str]:
        """
        Fetches a list of recently used assets for the user to populate the UI.
        ✅ THE FIX: Use Python-side deduplication instead of DISTINCT + ORDER BY
        to avoid Postgres 'InvalidColumnReference' error.
        """
        user_id_int = self._parse_user_id(user_telegram_id)
        if not user_id_int: return []
        user = UserRepository(db_session).find_by_telegram_id(user_id_int)
        if not user: return []

        assets_in_order = []
        
        if user.user_type == UserTypeEntity.ANALYST:
            # Fetch more than needed to handle duplicates
            recs = (
                db_session.query(Recommendation.asset)
                .filter(Recommendation.analyst_id == user.id)
                .order_by(Recommendation.created_at.desc())
                .limit(limit * 5) 
                .all()
            )
            assets_in_order.extend(r.asset for r in recs)
        else:
            trades = (
                db_session.query(UserTrade.asset)
                .filter(UserTrade.user_id == user.id, UserTrade.is_personal)
                .order_by(UserTrade.created_at.desc())
                .limit(limit * 5)
                .all()
            )
            assets_in_order.extend(t.asset for t in trades)

        # Deduplicate while preserving order
        asset_list = []
        seen = set()
        for asset in assets_in_order:
            if asset not in seen:
                asset_list.append(asset)
                seen.add(asset)
                if len(asset_list) >= limit:
                    break
        
        # Add defaults if list is short
        if len(asset_list) < limit:
            default_assets = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
            for a in default_assets:
                if a not in asset_list and len(asset_list) < limit:
                    asset_list.append(a)
                    
        return asset_list

    # --- 1. SAFE ATTRIBUTE RESOLVERS (MAINTAINED) ---
    def _resolve_channel_id(self, orm_obj: Any) -> Optional[int]:
        if not orm_obj: return None
        val = getattr(orm_obj, 'source_channel_id', None)
        if val: return val
        val = getattr(orm_obj, 'channel_id', None)
        if val: return val
        if hasattr(orm_obj, 'recommendation') and orm_obj.recommendation:
            rec = orm_obj.recommendation
            return getattr(rec, 'source_channel_id', getattr(rec, 'channel_id', None))
        return None

    def _resolve_recommendation_id(self, trade_obj: Any) -> Optional[int]:
        if not trade_obj: return None
        val = getattr(trade_obj, 'recommendation_id', None)
        if val: return val
        if hasattr(trade_obj, 'recommendation') and trade_obj.recommendation:
            return getattr(trade_obj.recommendation, 'id', None)
        return None

    # --- 3. ENRICHMENT & STATUS MAPPING (FIXED) ---
    def _enrich_entity(self, entity: Any, is_trade: bool, orm_status: Any, channel_id: Optional[int] = None) -> Any:
        if not entity: return None
        entity.is_user_trade = is_trade
        entity.watched_channel_id = channel_id
        
        status_val = orm_status.value if hasattr(orm_status, 'value') else str(orm_status)
        entity.orm_status_value = status_val
        
        if is_trade:
            if status_val == UserTradeStatusEnum.ACTIVATED.value: 
                entity.unified_status = "ACTIVE"
            elif status_val in [UserTradeStatusEnum.WATCHLIST.value, UserTradeStatusEnum.PENDING_ACTIVATION.value]: 
                entity.unified_status = "WATCHLIST"
            else: 
                entity.unified_status = "CLOSED"
        else:
            if status_val == RecommendationStatusEnum.ACTIVE.value: 
                entity.unified_status = "ACTIVE"
            elif status_val == RecommendationStatusEnum.PENDING.value: 
                entity.unified_status = "WATCHLIST"
            else: 
                entity.unified_status = "CLOSED"
                
        return entity

    @staticmethod
    def _attach_recorded_result(entity: Any, rec: Any) -> Any:
        """Carry a closed analyst recommendation's recorded return on its history entity.

        The recommendations table stores no return column, so the history
        list entity arrived with exit price and events but no return and
        rendered «العائد: غير متاح» for every closed analyst row, while
        the channel card, the export and the analyst record computed the
        same return from the ORM row.  Attach that one canonical outcome
        (recommendation_recorded_result + stored_result_card_model, with
        last-exit derivation only when derive_allowed) as
        pnl_percentage/pnl_basis; status rides along so an
        administratively closed row keeps its exclusion and never shows
        a return derived from a stored exit price.  An unmeasured
        result attaches nothing,
        so the list keeps its honest «غير متاح».  Never
        final_pnl_percentage: that attribute is the UserTrade family
        marker other readers classify by.
        """
        if not entity:
            return entity
        from capitalguard.application.services.result_card_service import (
            recommendation_recorded_result, stored_result_card_model,
        )
        from capitalguard.domain.financial_metrics import effective_entry

        record = SimpleNamespace(
            status=getattr(rec, "status", None),
            entry=effective_entry(rec), side=getattr(rec, "side", None),
            exit_price=getattr(rec, "exit_price", None),
            events=list(getattr(rec, "events", None) or []),
            native_order_kind=getattr(rec, "native_order_kind", None),
            native_acceptance_revision=getattr(rec, "native_acceptance_revision", None),
            pnl_percentage=getattr(rec, "pnl_percentage", None),
            pnl_basis=getattr(rec, "pnl_basis", None),
        )
        try:
            outcome = recommendation_recorded_result(record)
            model = stored_result_card_model(
                pnl_percentage=outcome["value"], pnl_basis=outcome["basis"],
                exit_price=record.exit_price, close_reason=None,
                market=getattr(rec, "market", None),
                entry=record.entry if outcome["derive_allowed"] else None,
                side=record.side if outcome["derive_allowed"] else None)
        except Exception as exc:
            _log_swallowed(logger, "trade_service:attach_recorded_result", exc)
            return entity
        if model["availability"] == "MEASURED" and model["value"] is not None:
            entity.pnl_percentage = float(model["value"])
            entity.pnl_basis = model["basis"]
        return entity

    # --- 4. READ OPERATIONS (FIXED) ---
    @staticmethod
    def count_open_trades(trades) -> dict:
        """One bucket definition for personal open trades, shared by the portfolio hub and «صفقاتي»."""
        pending = sum(1 for t in trades if t.status in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION))
        active = sum(1 for t in trades if t.status == UserTradeStatusEnum.ACTIVATED)
        return {"pending": pending, "active": active}

    @staticmethod
    def count_open_positions(items) -> dict:
        """The ONE /open counter partition (reviewer items 5+20, 2026-12-29).

        Every hub number derives from this single partition of the exact
        item list the lists render (``get_open_positions_for_user`` with
        plan-monitor links in private chat), so text lines, buttons and
        list lengths cannot disagree: direct + tracked + analyst-own sums
        to the activated/watchlist totals by construction.  Previously the
        text counted all personal UserTrades (including plan rows the
        lists exclude) while the buttons counted the item list including
        analyst-own recommendations that no text line named.
        """
        buckets = {"direct": "DIRECT_INPUT", "tracked": "TRACKED_RECOMMENDATION",
                   "analyst": "ANALYST_RECOMMENDATION"}
        counts = {}
        for name, source in buckets.items():
            mine = [i for i in items if getattr(i, "source_type", "") == source]
            counts[f"{name}_active"] = sum(1 for i in mine if getattr(i, "unified_status", None) == "ACTIVE")
            counts[f"{name}_watchlist"] = sum(1 for i in mine if getattr(i, "unified_status", None) == "WATCHLIST")
        counts["active"] = sum(counts[f"{name}_active"] for name in buckets)
        counts["watchlist"] = sum(counts[f"{name}_watchlist"] for name in buckets)
        return counts

    def get_open_positions_for_user(self, db_session: Session, user_telegram_id: str, *, plan_monitor_links: bool = False,
                                    scalar_web_only: bool = False) -> List[RecommendationEntity]:
        user_id_int = self._parse_user_id(user_telegram_id)
        if not user_id_int: return []
        user = UserRepository(db_session).find_by_telegram_id(user_id_int)
        if not user: return []
        all_items = []
        tracked_rec_ids = set()

        # Apply Web's no-PLAN scope on ORM rows, before lossy scalar conversion. The
        # other consumers retain their existing scoped Telegram/owner behavior.
        projection = {'scalar_web_only': True} if scalar_web_only else {}
        trader_trades = self.repo.get_open_trades_for_trader(db_session, user.id, **projection)
        for trade in trader_trades:
            if carries_plan(trade):
                continue
            entity = self.repo._to_entity_from_user_trade(trade)
            if entity:
                safe_channel_id = self._resolve_channel_id(trade)
                rec_id = self._resolve_recommendation_id(trade)
                self._enrich_entity(entity, is_trade=True, orm_status=trade.status, channel_id=safe_channel_id)
                all_items.append(entity)
                if rec_id: tracked_rec_ids.add(rec_id)

        if plan_monitor_links and not scalar_web_only:
            # WATCH stays outside all personal totals/read models. The owning private list receives only an open control.
            monitors = db_session.execute(select(UserTrade.id, UserTrade.created_at, UserTrade.entry_plan_terms)
                .where(UserTrade.user_id == user.id, UserTrade.tracking_kind == 'WATCH',
                       UserTrade.source_recommendation_id.is_not(None), UserTrade.entry_plan_terms.is_not(None),
                       UserTrade.status == UserTradeStatusEnum.WATCHLIST)
                .order_by(UserTrade.created_at.desc()).limit(100)).all()
            all_items.extend(SimpleNamespace(id=rid, created_at=created, plan_monitor_link_only=True,
                                             unified_status="WATCHLIST", source_type="TRACKED_RECOMMENDATION")
                             for rid, created, terms in monitors if isinstance(terms, dict))

        if user.user_type == UserTypeEntity.ANALYST:
            analyst_recs = self.repo.get_open_recs_for_analyst(db_session, user.id, **projection)
            for rec in analyst_recs:
                if rec.id in tracked_rec_ids: continue
                entity = self.repo._to_entity(rec)
                if entity:
                    safe_channel_id = self._resolve_channel_id(rec)
                    self._enrich_entity(entity, is_trade=False, orm_status=rec.status, channel_id=safe_channel_id)
                    all_items.append(entity)

        all_items.sort(key=lambda x: x.created_at, reverse=True)
        return all_items

    def get_history_for_user(self, db_session: Session, user_telegram_id: str, limit: int = 20) -> List[RecommendationEntity]:
        """Return closed personal trades and, for analysts, closed own recommendations."""
        user_id_int = self._parse_user_id(user_telegram_id)
        if not user_id_int:
            return []
        user = UserRepository(db_session).find_by_telegram_id(user_id_int)
        if not user:
            return []

        entities: List[RecommendationEntity] = []
        closed_trades = (
            db_session.query(UserTrade)
            .filter(
                UserTrade.user_id == user.id,
                UserTrade.is_personal,
                UserTrade.status == UserTradeStatusEnum.CLOSED,
            )
            .order_by(UserTrade.created_at.desc())
            .limit(limit)
            .all()
        )
        for trade in closed_trades:
            if carries_plan(trade):
                continue
            entity = self.repo._to_entity_from_user_trade(trade)
            if entity:
                self._enrich_entity(entity, is_trade=True, orm_status=trade.status)
                entities.append(entity)

        if user.user_type == UserTypeEntity.ANALYST:
            closed_recs = (
                db_session.query(Recommendation)
                .filter(
                    Recommendation.analyst_id == user.id,
                    Recommendation.status == RecommendationStatusEnum.CLOSED,
                )
                .order_by(Recommendation.created_at.desc())
                .limit(limit)
                .all()
            )
            for rec in closed_recs:
                entity = self.repo._to_entity(rec)
                if entity:
                    safe_channel_id = self._resolve_channel_id(rec)
                    self._enrich_entity(entity, is_trade=False, orm_status=rec.status, channel_id=safe_channel_id)
                    self._attach_recorded_result(entity, rec)
                    entities.append(entity)

        entities.sort(key=lambda item: item.created_at, reverse=True)
        return entities[:limit]

    def get_analyst_history_for_user(self, db_session: Session, user_telegram_id: str, limit: int = 20) -> List[RecommendationEntity]:
        user_id_int = self._parse_user_id(user_telegram_id)
        if not user_id_int: return []
        user = UserRepository(db_session).find_by_telegram_id(user_id_int)
        if not user or user.user_type != UserTypeEntity.ANALYST: return []

        # ✅ THE FIX: Only use the canonical CLOSED status defined in the Domain.
        terminal_statuses = [
            RecommendationStatusEnum.CLOSED,
        ]
        
        recs = (
            db_session.query(Recommendation)
            .filter(Recommendation.analyst_id == user.id)
            .filter(Recommendation.status.in_(terminal_statuses))
            .order_by(Recommendation.created_at.desc())
            .limit(limit)
            .all()
        )

        entities = []
        for r in recs:
            entity = self.repo._to_entity(r)
            if entity:
                safe_channel_id = self._resolve_channel_id(r)
                self._enrich_entity(entity, is_trade=False, orm_status=r.status, channel_id=safe_channel_id)
                self._attach_recorded_result(entity, r)
                entities.append(entity)
        
        return entities

    def get_position_details_for_user(self, db_session: Session, user_telegram_id: str, position_type: str, position_id: int) -> Optional[RecommendationEntity]:
        user_id_int = self._parse_user_id(user_telegram_id)
        if not user_id_int: return None
        user = UserRepository(db_session).find_by_telegram_id(user_id_int)
        if not user: return None

        if position_type == 'rec':
            rec_orm = self.repo.get(db_session, position_id)
            if rec_orm and rec_orm.analyst_id == user.id:
                entity = self.repo._to_entity(rec_orm)
                safe_channel_id = self._resolve_channel_id(rec_orm)
                return self._enrich_entity(entity, is_trade=False, orm_status=rec_orm.status, channel_id=safe_channel_id)
                
        elif position_type == 'trade':
            trade_orm = self.repo.get_user_trade_by_id(db_session, position_id)
            if trade_orm and trade_orm.user_id == user.id and not carries_plan(trade_orm):
                entity = self.repo._to_entity_from_user_trade(trade_orm)
                safe_channel_id = self._resolve_channel_id(trade_orm)
                return self._enrich_entity(entity, is_trade=True, orm_status=trade_orm.status, channel_id=safe_channel_id)
        
        return None

    async def get_position_details_for_telegram(self, db_session, user_telegram_id, position_type, position_id, *, bot):
        """Re-check current membership on every open of an owned, exact linked PLAN monitor."""
        if position_type != 'trade':
            return self.get_position_details_for_user(db_session, user_telegram_id, position_type, position_id)
        actor_id = self._parse_user_id(user_telegram_id)
        user = UserRepository(db_session).find_by_telegram_id(actor_id) if actor_id else None
        if not user:
            return None
        trade = self.repo.get_user_trade_by_id(db_session, position_id)
        if not trade or trade.user_id != user.id:
            return None
        if carries_plan(trade):
            source_id = getattr(trade, 'source_plan_delivery_id', None)
            watched_channel = getattr(trade, 'watched_channel', None)
            channel_id = getattr(watched_channel, 'telegram_channel_id', None)
            if (type(source_id) is not int or source_id <= 0 or trade.source_recommendation_id is None
                    or type(channel_id) is not int or getattr(watched_channel, 'user_id', None) != user.id
                    or getattr(watched_channel, 'is_active', None) is not True):
                return None
            grant = await authorize_plan_source(db_session, bot, actor_telegram_id=actor_id, delivery_id=source_id,
                                                expected_recommendation_id=trade.source_recommendation_id,
                                                expected_channel_id=channel_id)
            if grant is None:
                return None
        entity = self.repo._to_entity_from_user_trade(trade)
        return self._enrich_entity(entity, is_trade=True, orm_status=trade.status, channel_id=self._resolve_channel_id(trade))

    def get_channel_info(self, db_session: Session, channel_id: int) -> Dict[str, Any]:
        try:
            ChannelModel = self.repo.get_watched_channel_model() 
            channel = db_session.query(ChannelModel).filter(ChannelModel.channel_id == channel_id).first()
            return {"id": channel_id, "title": channel.channel_title if channel else "Unknown Channel"}
        except Exception:
            return {"id": channel_id, "title": "Unknown"}

    def get_watched_channels_summary(self, db_session: Session, user_db_id: int) -> List[Dict]:
        return self.repo.get_watched_channels_summary(db_session, user_db_id)

    def _parse_user_id(self, user_id: Any) -> Optional[int]:
        try:
            return int(str(user_id).strip()) if len(str(user_id).strip()) <= 20 and str(user_id).strip().lstrip('-').isdecimal() else None
        except:
            return None

    # --- 6. PROXIES ---
    async def create_and_publish_recommendation_async(self, *args, **kwargs): return await self.creation_service.create_and_publish_recommendation_async(*args, **kwargs)
    async def create_trade_from_forwarding_async(self, *args, **kwargs): return await self.creation_service.create_trade_from_forwarding_async(*args, **kwargs)
    async def create_watch_from_review_async(self, *args, **kwargs): return await self.creation_service.create_watch_from_review_async(*args, **kwargs)

    async def create_trade_from_recommendation(self, *args, **kwargs): return await self.creation_service.create_trade_from_recommendation(*args, **kwargs)
    
    async def close_user_trade_async(self, *args, **kwargs): return await self.lifecycle_service.close_user_trade_async(*args, **kwargs)
    async def partial_close_user_trade_async(self, *args, **kwargs): return await self.lifecycle_service.partial_close_user_trade_async(*args, **kwargs)
    async def move_user_trade_stop_to_breakeven_async(self, *args, **kwargs): return await self.lifecycle_service.move_user_trade_stop_to_breakeven_async(*args, **kwargs)
    async def update_pending_user_trade_entry_async(self, *args, **kwargs): return await self.lifecycle_service.update_pending_user_trade_entry_async(*args, **kwargs)
    async def close_recommendation_async(self, *args, **kwargs): return await self.lifecycle_service.close_recommendation_async(*args, **kwargs)
    async def partial_close_async(self, *args, **kwargs): return await self.lifecycle_service.partial_close_async(*args, **kwargs)
    async def update_sl_for_user_async(self, *args, **kwargs): return await self.lifecycle_service.update_sl_for_user_async(*args, **kwargs)
    async def update_targets_for_user_async(self, *args, **kwargs): return await self.lifecycle_service.update_targets_for_user_async(*args, **kwargs)
    async def update_entry_and_notes_async(self, *args, **kwargs): return await self.lifecycle_service.update_entry_and_notes_async(*args, **kwargs)
    async def set_exit_strategy_async(self, *args, **kwargs): return await self.lifecycle_service.set_exit_strategy_async(*args, **kwargs)
    async def move_sl_to_breakeven_async(self, *args, **kwargs): return await self.lifecycle_service.move_sl_to_breakeven_async(*args, **kwargs)
    async def process_invalidation_event(self, *args, **kwargs): return await self.lifecycle_service.process_invalidation_event(*args, **kwargs)
    async def process_activation_event(self, *args, **kwargs): return await self.lifecycle_service.process_activation_event(*args, **kwargs)
    async def process_sl_hit_event(self, *args, **kwargs): return await self.lifecycle_service.process_sl_hit_event(*args, **kwargs)
    async def process_tp_hit_event(self, *args, **kwargs): return await self.lifecycle_service.process_tp_hit_event(*args, **kwargs)
    async def process_user_trade_activation_event(self, *args, **kwargs): return await self.lifecycle_service.process_user_trade_activation_event(*args, **kwargs)
    async def process_user_trade_invalidation_event(self, *args, **kwargs): return await self.lifecycle_service.process_user_trade_invalidation_event(*args, **kwargs)
    async def process_user_trade_sl_hit_event(self, *args, **kwargs): return await self.lifecycle_service.process_user_trade_sl_hit_event(*args, **kwargs)
    async def process_user_trade_tp_hit_event(self, *args, **kwargs): return await self.lifecycle_service.process_user_trade_tp_hit_event(*args, **kwargs)
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/trade_service.py ---
