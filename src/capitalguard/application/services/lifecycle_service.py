# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/lifecycle_service.py ---
# File: src/capitalguard/application/services/lifecycle_service.py
# Version: v106.0.1-PRODUCTION-MERGED
# ✅ MERGED FIXES:
#    1. ✅ All critical fixes from v106.0.0 maintained
#    2. ✅ Added 'await' to ALL notify_reply calls (from v106)
#    3. ✅ Fixed _commit_and_dispatch to re-raise exceptions after rollback (from v106)
#    4. ✅ Added proper error logging in _send_reply (from v106)
#    5. ✅ Restored validation in update_targets_for_user_async (from v106)
#    6. ✅ Added exit_price validation in close_recommendation_async (from v106)
#    7. ✅ Fixed Decimal comparison and actual_close logic in partial_close_async (from v106)
#    8. ✅ ADDED: Detached Instance Fix with session.refresh() from v200
#    9. ✅ ADDED: Improved user_id parsing for performance from v200

from __future__ import annotations
import hashlib
import logging
import asyncio
import inspect
from types import SimpleNamespace
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from sqlalchemy import event as _sa_event
from sqlalchemy.orm import Session
from sqlalchemy.orm import selectinload

# Infrastructure & Domain Imports
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, User,
    RecommendationStatusEnum, UserTrade,
    ExitStrategyEnum,
    UserTradeStatusEnum, 
    UserTradeEvent
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository, user_trade_market
from capitalguard.domain.value_objects import close_percent_total_is_valid
from capitalguard.domain.entities import (
    Recommendation as RecommendationEntity,
)
from capitalguard.application.services.identity_service import IdentityService
from capitalguard.domain.protection_policy import ProtectionPolicy, describe_trailing
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

# Type-only imports
if False:
    from .alert_service import AlertService
    from .publication_outbox_service import PublicationOutboxService

logger = logging.getLogger(__name__)

# --- Helper Functions ---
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
    if not price_dec.is_finite():
        return "N/A"
    # Plain notation only: 'g' printed 1.234e-7 / 1e+3, unreadable in a user notice.
    return format(price_dec.normalize(), "f") if price_dec != 0 else "0"

_STOP_QUANTUM = Decimal("0.00000001")  # recommendations.stop_loss is Numeric(20, 8)

def _breakeven_stop(side: Any, entry: Decimal) -> Decimal:
    """Entry plus/minus the 0.05% buffer, rounded to the stored 8-decimal scale toward entry so the value
    shown in the notice is exactly the value stored and can never exceed the validation tolerance."""
    buffer = entry * Decimal("0.0005")
    is_long = str(getattr(side, "value", side)).upper() == "LONG"
    if is_long:
        stop = (entry + buffer).quantize(_STOP_QUANTUM, rounding=ROUND_FLOOR)
    else:
        stop = (entry - buffer).quantize(_STOP_QUANTUM, rounding=ROUND_CEILING)
    # An entry finer than the stored scale has no 8-place stop inside [entry, entry + buffer] (LONG) or
    # [entry - buffer, entry] (SHORT); rounding would land on the loss side. Refuse, never shift the entry.
    if (is_long and stop < entry) or (not is_long and stop > entry):
        raise ValueError("entry is not representable at the stored price scale")
    return stop

def _parse_int_user_id(user_id: Any) -> Optional[int]:
    # ✅ IMPROVED: Simplified version from v200 for better performance
    try: 
        return int(str(user_id).strip()) if user_id else None
    except (TypeError, ValueError, AttributeError):
        return None

def _require_rec_owner(db_session: Session, rec: Any, user_id: Optional[str]) -> None:
    """Same ownership rule close_recommendation_async and partial_close_async already apply: when a user id is given,
    it must resolve to the recommendation's analyst. A falsy user id (system callers) is not checked here."""
    if not user_id:
        return
    user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
    if not user or rec.analyst_id != user.id:
        raise ValueError("Access Denied")

# --- ENHANCED VALIDATION WITH BREAKEVEN SUPPORT ---
def _validate_recommendation_data(side: str, entry: Decimal, stop_loss: Decimal, targets: List[Dict[str, Any]], 
                                 is_breakeven_move: bool = False, skip_stop_side: bool = False):
    """✅ ENHANCED: Supports breakeven moves with tolerance."""
    side_upper = (str(side) or "").upper()
    
    if not all(v is not None and isinstance(v, Decimal) and v.is_finite() and v > 0 for v in [entry, stop_loss]):
        raise ValueError("Entry and SL must be positive finite Decimals.")
    
    if not targets or not isinstance(targets, list):
        raise ValueError("Targets must be a non-empty list.")
    
    if is_breakeven_move:
        BREAKEVEN_TOLERANCE = Decimal('0.0005')  # 0.05% tolerance
        if side_upper == "LONG":
            max_allowed = entry * (Decimal('1') + BREAKEVEN_TOLERANCE)
            if stop_loss > max_allowed:
                raise ValueError(f"LONG breakeven SL cannot be more than {BREAKEVEN_TOLERANCE*100}% above entry.")
        else:  # SHORT
            min_allowed = entry * (Decimal('1') - BREAKEVEN_TOLERANCE)
            if stop_loss < min_allowed:
                raise ValueError(f"SHORT breakeven SL cannot be more than {BREAKEVEN_TOLERANCE*100}% below entry.")
    elif not skip_stop_side:
        if side_upper == "LONG" and stop_loss >= entry:
            raise ValueError("LONG SL must be < Entry.")
        if side_upper == "SHORT" and stop_loss <= entry:
            raise ValueError("SHORT SL must be > Entry.")
    
    target_prices: List[Decimal] = []
    for i, t in enumerate(targets):
        price = _to_decimal(t.get('price'))
        if not price.is_finite() or price <= 0:
            raise ValueError(f"Target {i+1} price invalid.")
        target_prices.append(price)

    if not target_prices:
        raise ValueError("No valid target prices found.")
    
    if side_upper == "LONG" and any(p <= entry for p in target_prices):
        raise ValueError("LONG targets must be > Entry.")
    if side_upper == "SHORT" and any(p >= entry for p in target_prices):
        raise ValueError("SHORT targets must be < Entry.")
    
    logger.debug("Data validation successful (Lifecycle check).")

# session.info flag set when a stop edit COMMITTED but the channel card update failed (read by the handlers).
CARD_UPDATE_FAILED_KEY = "cg_card_update_failed"
FOLLOWER_NOTICES_KEY = "cg_follower_notices"


@_sa_event.listens_for(Session, "after_soft_rollback")
def _drop_follower_notices_on_rollback(session, previous_transaction) -> None:
    """A rollback of the OUTERMOST transaction (any path, not only _commit_and_dispatch) means the change the queued
    follower notices describe never happened: drop them so a later commit on a reused session cannot send them. A
    savepoint rollback keeps them (the outer work is still pending)."""
    if getattr(previous_transaction, "nested", False) or getattr(previous_transaction, "parent", None) is not None:
        return
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        info.pop(FOLLOWER_NOTICES_KEY, None)


# --- Main Service Class ---

from capitalguard.application.services.position_returns import close_fields as _close_fields


_ENGINE_SL_MODES = frozenset({"TRAILING", "BREAK_EVEN"})  # the only stop moves the strategy engine makes

class LifecycleService:
    def __init__(
        self,
        repo: RecommendationRepository,
        notifier: Any,
        outbox_service: Optional["PublicationOutboxService"] = None,
    ):
        self.repo = repo
        self.notifier = notifier
        self.outbox_service = outbox_service
        self.alert_service: Optional["AlertService"] = None

    @staticmethod
    def _event_key(session: Session, recommendation_id: int, fallback: str) -> str:
        event = session.query(RecommendationEvent).filter_by(
            recommendation_id=recommendation_id,
        ).order_by(RecommendationEvent.id.desc()).first()
        return f"event:{event.id}" if event else fallback

    # --- Internal Core Methods ---
    @staticmethod
    def _stop_snapshot(session: Any, obj: Any):
        """[(item_type, id, stop), ...] read BEFORE commit: the edited item plus every tracked follower whose stop was
        mirrored in this same commit scope (recorded by _sync_tracked_trades_from_recommendation). After commit the
        instances are expired, and a failing refresh or reload must not be able to lose what was just committed."""
        entries = []
        try:
            item_type = "recommendation" if isinstance(obj, Recommendation) else "user_trade" if isinstance(obj, UserTrade) else None
            if item_type is not None:
                entries.append((item_type, getattr(obj, "id", None), getattr(obj, "stop_loss", None)))
        except Exception as _e:
            logger.error("Stop snapshot before commit failed (%s)", type(_e).__name__)
        info = getattr(session, "info", None)
        if isinstance(info, dict):
            latest = {}
            for ent in info.pop("cg_follower_stops", []):
                latest[(ent[0], ent[1])] = ent  # a retried edit in the same session: the last one wins
            entries.extend(latest.values())
        return entries or None

    def _refresh_alert_index_after_commit(self, snapshot: Any) -> None:
        for entry in (snapshot or []):
            try:
                self.alert_service.apply_committed_stop(*entry)
            except Exception as _e:
                logger.error("Stop patch after commit failed (%s)", type(_e).__name__)
            try:
                verdict = self.alert_service.reconcile_stop_from_db(entry[0], entry[1])
                if verdict in ("read_failed", "unsettled"):
                    logger.error("Stop reconcile after commit: %s; relying on the scheduled rebuild.", verdict)
            except Exception as _e:
                logger.error("Stop reconcile after commit failed (%s)", type(_e).__name__)
        try:
            self.alert_service.schedule_rebuild_index()
        except Exception as _e:
            logger.error("Index rebuild scheduling failed after commit (%s)", type(_e).__name__)

    async def _commit_and_dispatch(self, session: Session, obj: Any, rebuild_alerts: bool = True,
                                   post_commit_notify_nonfatal: bool = False) -> bool:
        """✅ ENHANCED: Added Detached Instance Fix from v200.

        Returns True when the channel card update was dispatched (or not needed). With
        post_commit_notify_nonfatal=True (protective-stop edits), a failure of that card update AFTER the commit is
        logged (type only) and returns False instead of raising: the edit is committed and the caller must not be
        told it failed. A commit failure (or anything before the commit) still rolls back and raises."""
        committed = False
        _info = getattr(session, "info", None)
        if post_commit_notify_nonfatal and isinstance(_info, dict):
            _info.pop(CARD_UPDATE_FAILED_KEY, None)  # a stale flag from an earlier call must not mislead this one
        snapshot = self._stop_snapshot(session, obj) if (rebuild_alerts and self.alert_service) else None
        try:
            session.commit()
            committed = True
            if self.alert_service is not None:
                try:  # tell the alert worker (if this runs inside its tick) that this symbol's lifecycle just committed
                    self.alert_service.note_committed_mutation(getattr(obj, "asset", None), user_trade_market(obj) if isinstance(obj, UserTrade) else getattr(obj, "market", "Futures"))  # user trade: its stored market (NULL legacy row = Futures), the same key the index builders use
                except Exception as _exc:
                    _log_swallowed(logger, "lifecycle_service:note_commit", _exc, level=logging.WARNING)
            
            # ✅ ADDED FROM v200: Prevent DetachedInstanceError
            try: 
                session.refresh(obj) 
            except Exception as _exc:
                _log_swallowed(logger, "lifecycle_service:148", _exc, level=logging.WARNING)
            
            if rebuild_alerts and self.alert_service:
                # The edit is already COMMITTED here. Index refresh is best effort and must never turn into a
                # failure/rollback of the commit; the in-place stop patch does not depend on the background loop.
                self._refresh_alert_index_after_commit(snapshot)

            if isinstance(obj, Recommendation):
                entity = self.repo._to_entity(obj)
                if entity: 
                    await self.notify_card_update(entity, session)
            await self._flush_follower_notices(session)
            return True
        except Exception as e:
            if committed:
                await self._flush_follower_notices(session)  # the commit happened: followers must still hear about it
            if committed and post_commit_notify_nonfatal:
                logger.warning(
                    "Stop edit COMMITTED; channel card update failed (%s). The database and alert index are updated.",
                    type(e).__name__,
                )
                if isinstance(_info, dict):
                    _info[CARD_UPDATE_FAILED_KEY] = True  # the handler reads this to tell the user (fixed text, no error text)
                return False
            logger.error("Commit dispatch failed (%s)", type(e).__name__)
            session.rollback()
            if isinstance(getattr(session, "info", None), dict):
                session.info.pop("cg_follower_stops", None)
                session.info.pop(FOLLOWER_NOTICES_KEY, None)  # rolled back: nobody is told about an event that did not happen
            # ✅ CRITICAL FIX: Re-raise to notify caller of failure
            raise

    async def notify_card_update(self, rec_entity: RecommendationEntity, session: Session):
        if getattr(rec_entity, "is_shadow", False): 
            return
        
        if not getattr(rec_entity, "live_price", None) and self.alert_service:
            try:
                lp = await self.alert_service.price_service.get_cached_price(rec_entity.asset.value, rec_entity.market)
                if lp: 
                    rec_entity.live_price = lp
            except Exception as _exc:
                _log_swallowed(logger, "lifecycle_service:173", _exc, level=logging.WARNING)

        msgs = self.repo.get_published_messages(session, rec_entity.id)
        if not msgs: 
            return

        bot_username = getattr(self.notifier, "bot_username", "CapitalGuardBot")
        
        if self.outbox_service:
            channel_ids = [m.telegram_channel_id for m in msgs]
            event_key = self._event_key(
                session,
                rec_entity.id,
                fallback=f"updated:{rec_entity.id}:{getattr(rec_entity, 'updated_at', None)}",
            )
            self.outbox_service.enqueue_operation(
                session,
                rec_entity.id,
                channel_ids,
                "UPDATE",
                event_key,
            )
            session.commit()
            return

        async def _upd(ch_id, msg_id):
            if inspect.iscoroutinefunction(self.notifier.edit_recommendation_card_by_ids):
                await self.notifier.edit_recommendation_card_by_ids(ch_id, msg_id, rec_entity, bot_username)
            else:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.notifier.edit_recommendation_card_by_ids, ch_id, msg_id, rec_entity, bot_username)

        await asyncio.gather(*[_upd(m.telegram_channel_id, m.telegram_message_id) for m in msgs], return_exceptions=True)

    async def notify_reply(
        self,
        rec_id: int,
        text: str,
        db_session: Session,
        operation: str = "REPLY",
    ):
        """Queue or send a lifecycle reply with durable idempotency."""
        rec = self.repo.get(db_session, rec_id)
        if rec and "Recommendation:" not in text and "🆔" not in text:
            rec_ref = rec.public_ref or f"REC-{rec.id}"
            analyst_code = getattr(getattr(rec, "analyst", None), "analyst_code", None)
            suffix = f"\n🆔 Recommendation: <code>{rec_ref}</code>"
            if analyst_code:
                suffix += f" · {analyst_code}"
            text = f"{text}{suffix}"
        msgs = self.repo.get_published_messages(db_session, rec_id)
        if self.outbox_service:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
            event_key = self._event_key(db_session, rec_id, fallback=f"text:{digest}")
            self.outbox_service.enqueue_operation(
                db_session,
                rec_id,
                [m.telegram_channel_id for m in msgs],
                operation,
                event_key,
                payload={"text": text},
            )
            db_session.commit()
            return
        
        # Await direct notifications instead of leaving untracked tasks behind.
        # The outbox path above remains the preferred durable path in production.
        await asyncio.gather(
            *(
                self._send_reply(m.telegram_channel_id, m.telegram_message_id, text)
                for m in msgs
            ),
            return_exceptions=True,
        )

    async def _send_reply(self, ch, msg, text):
        """✅ FIXED: Now logs errors instead of silently ignoring them."""
        try:
            if inspect.iscoroutinefunction(self.notifier.post_notification_reply):
                await self.notifier.post_notification_reply(ch, msg, text)
            else:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.notifier.post_notification_reply, ch, msg, text)
        except Exception as e:
            logger.error("Failed to send reply to channel %s, message %s (%s)", ch, msg, type(e).__name__)

    async def _notify_user_trade_update(self, user_id: int, text: str, session: Optional[Session] = None):
        try:
            if session is not None:
                user = UserRepository(session).find_by_id(user_id)
                await self._send_private_to_user(user, text)
                return
            with session_scope() as owned_session:
                user = UserRepository(owned_session).find_by_id(user_id)
                await self._send_private_to_user(user, text)
        except Exception as e:
            logger.error("Failed to notify user %s (%s)", user_id, type(e).__name__)
            if session is not None:
                try:
                    session.rollback()  # same reason as _notify_trade_event: do not leave a PG-aborted transaction behind
                except Exception:
                    logger.error("Session rollback after notification failure also failed")

    async def _send_private_to_user(self, user: Optional[User], text: str):
        if not user:
            return
        chat_id = user.telegram_user_id
        if inspect.iscoroutinefunction(self.notifier.send_private_text):
            await self.notifier.send_private_text(chat_id, text)
        else:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self.notifier.send_private_text, chat_id, text)

    def _trade_identity_context(self, session: Session, trade: UserTrade) -> Dict[str, Any]:
        trader = getattr(trade, "user", None) or UserRepository(session).find_by_id(trade.user_id)
        trader_code = getattr(trader, "user_code", None) or f"USR-{trade.user_id:06d}"
        display_ref = (
            IdentityService.display_ref(trader_code, "T", trade.trader_sequence)
            if trade.trader_sequence is not None
            else trade.public_ref or f"TRD-{trade.id}"
        )
        source = None
        if trade.source_recommendation_id:
            source = self.repo.get(session, trade.source_recommendation_id)
        source_ref = None
        analyst_code = None
        channel_code = None
        if source:
            source_ref = source.public_ref or f"REC-{source.id}"
            analyst_code = getattr(getattr(source, "analyst", None), "analyst_code", None)
            # Channel has no `catalog` relationship: read the catalog row by the channel's Telegram id (None when there is none).
            source_tg_id = getattr(getattr(source, "channel", None), "telegram_channel_id", None)
            if source_tg_id is not None:
                from capitalguard.infrastructure.db.models import ChannelCatalog
                channel_code = session.query(ChannelCatalog.channel_code).filter(ChannelCatalog.telegram_channel_id == source_tg_id).scalar()
        if not channel_code:
            watched_channel = getattr(trade, "watched_channel", None)
            channel_code = getattr(getattr(watched_channel, "catalog", None), "channel_code", None)
        return {
            "trade_ref": display_ref,
            "trade_public_ref": trade.public_ref or f"TRD-{trade.id}",
            "source_ref": source_ref,
            "analyst_code": analyst_code,
            "channel_code": channel_code,
            "source_type": trade.source_type or ("TRACKED_RECOMMENDATION" if source else "DIRECT_INPUT"),
        }

    async def _notify_trade_event(
        self,
        session: Session,
        trade: UserTrade,
        title: str,
        detail: str,
        mode: str = "AUTO",
    ):
        # Non-fatal by contract (same as _notify_user_trade_update): after the F-20 reorder this runs
        # after the commit, so a failure here (identity lookup, text build, send) must not surface as
        # an operation failure to a user whose change already committed - and must not make him retry.
        try:
            identity = self._trade_identity_context(session, trade)
            source_line = "📝 Trader Log"
            if identity["source_type"] == "TRACKED_RECOMMENDATION":
                source_line = f"📡 Tracked Signal · {identity['analyst_code'] or 'Analyst'} · {identity['channel_code'] or 'Channel'}"
            text = (
                f"{title}\n"
                f"🆔 UserTrade: <code>{identity['trade_ref']}</code> · {identity['trade_public_ref']}\n"
                f"{source_line}\n"
                + (f"🔗 Recommendation: <code>{identity['source_ref']}</code>\n" if identity["source_ref"] else "")
                + f"⚙️ Source: <b>{mode}</b>\n"
                f"{detail}"
            )
            await self._notify_user_trade_update(trade.user_id, text, session=session)
        except Exception as e:
            logger.error("Trade event notification failed (non-fatal): error_type=%s", type(e).__name__)
            # PostgreSQL leaves the session's transaction aborted after a DB error; without this the next follower's
            # notice on the same session fails too. This runs after the commit, so nothing uncommitted is lost.
            try:
                session.rollback()
            except Exception:
                logger.error("Session rollback after notification failure also failed")

    async def _sync_tracked_trades_from_recommendation(
        self,
        session: Session,
        recommendation: Recommendation,
        event_type: str,
        event_data: Optional[Dict[str, Any]] = None,
        mode: str = "AUTO",
        title: str = "🔄 Source Recommendation Updated",
    ):
        """Mirror source lifecycle changes into open tracked UserTrade rows."""
        event_data = event_data or {}
        _info0 = getattr(session, "info", None)
        if isinstance(_info0, dict):
            # Notices left by an earlier attempt that failed before reaching the commit are stale: that change
            # never committed, so nobody may be told about it.
            _info0.pop(FOLLOWER_NOTICES_KEY, None)
        followers = session.query(UserTrade).options(
            selectinload(UserTrade.events),
            selectinload(UserTrade.user),
            selectinload(UserTrade.watched_channel),
        ).filter(
            UserTrade.source_recommendation_id == recommendation.id,
            UserTrade.source_type == "TRACKED_RECOMMENDATION",
            UserTrade.status != UserTradeStatusEnum.CLOSED,
        ).with_for_update().all()
        for trade in followers:
            if event_type == "SOURCE_CANCELLED":
                # E-M2: cancel only followers that never activated. An ACTIVATED follower is a live
                # position owned by the follower; cancelling the source must not liquidate or rewrite
                # it (mirror-trading practice: cancellation covers pending copy instructions; filled
                # positions are managed separately). An already CANCELLED follower is skipped so no
                # duplicate event or notification is written.
                if trade.status not in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST):
                    continue
                trade.status = UserTradeStatusEnum.CANCELLED
                trade.close_price = None
                trade.pnl_percentage = None
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                notification_title = "🚫 Source Recommendation Cancelled"
                detail = "Cancelled before activation. No market entry or PnL was recorded."
                if self.alert_service:
                    await self.alert_service.remove_single_trigger("user_trade", trade.id)
            elif event_type == "SOURCE_CLOSED" and trade.status in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST):
                # F-36: a follower that never activated has no position, so the source closing gives it no exit price
                # and no PnL. Same rule as SOURCE_CANCELLED (E-M2): it is cancelled, not rewritten as a closed trade.
                trade.status = UserTradeStatusEnum.CANCELLED
                trade.close_price = None
                trade.pnl_percentage = None
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                notification_title = "🚫 Source Recommendation Closed"
                detail = "Source closed before your entry. No market entry or PnL was recorded."
                if self.alert_service:
                    await self.alert_service.remove_single_trigger("user_trade", trade.id)
            elif event_type == "SOURCE_CLOSED" and trade.status == UserTradeStatusEnum.CANCELLED:
                continue  # F-36: already terminal and never entered; closing the source must not rewrite it
            elif event_type == "SOURCE_CLOSED":
                pnl = float(price_return_pct(trade.entry, event_data.get("price"), trade.side)) if trade.activated_at else 0.0
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = _to_decimal(event_data.get("price"))
                if trade.activated_at:
                    for _k, _v in _close_fields(trade.entry, trade.side, trade.events, event_data.get("price"), trade.open_size_percent, Decimal(str(pnl))).items():
                        setattr(trade, _k, _v)
                    pnl = float(trade.pnl_percentage) if trade.pnl_percentage is not None else pnl
                else:
                    trade.pnl_percentage = Decimal(str(pnl))
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                notification_title = "🏁 Source Recommendation Closed"
                detail = f"Exit: <code>{_format_price(event_data.get('price'))}</code> · PnL: <b>{pnl:.2f}%</b>"
                if self.alert_service:
                    await self.alert_service.remove_single_trigger("user_trade", trade.id)
            else:
                if "stop_loss" in event_data:
                    trade.stop_loss = event_data["stop_loss"]
                    _info = getattr(session, "info", None)
                    if isinstance(_info, dict):  # same commit scope: patched with the source edit after commit
                        _info.setdefault("cg_follower_stops", []).append(("user_trade", trade.id, trade.stop_loss))
                if "targets" in event_data:
                    trade.targets = event_data["targets"]
                if "entry" in event_data and trade.status != UserTradeStatusEnum.ACTIVATED:
                    trade.entry = event_data["entry"]
                if event_type == "SOURCE_PARTIAL":
                    amount = _to_decimal(event_data.get("lifecycle_close_percent", event_data.get("amount")))
                    trade.open_size_percent = max(Decimal("0"), _to_decimal(trade.open_size_percent) - amount)
                    notification_title = "💰 Source Partial Close"
                    detail = f"Source reported close: <b>{amount:g}%</b> at <code>{_format_price(event_data.get('price'))}</code>"
                else:
                    notification_title = title
                    detail = f"Event: <b>{event_type}</b>"
            session.add(UserTradeEvent(
                user_trade_id=trade.id,
                event_type=event_type,
                event_data={"source_recommendation_id": recommendation.id, "mode": mode, **event_data},
            ))
            _info = getattr(session, "info", None)
            if isinstance(_info, dict):
                # Delivery-order fix: the follower's private notice goes out AFTER the commit (see
                # _commit_and_dispatch), never from inside this loop while the follower rows are locked and the
                # change is still uncommitted.
                _info.setdefault(FOLLOWER_NOTICES_KEY, []).append((trade, notification_title, detail, mode))
            else:
                await self._notify_trade_event(session, trade, notification_title, detail, mode=mode)

    async def _flush_follower_notices(self, session: Session) -> None:
        """Send the follower notices queued by _sync_tracked_trades_from_recommendation. Runs after the commit;
        _notify_trade_event is non-fatal by contract, so a failing notice never changes the committed result."""
        _info = getattr(session, "info", None)
        notices = _info.pop(FOLLOWER_NOTICES_KEY, []) if isinstance(_info, dict) else []
        for trade, title, detail, mode in notices:
            await self._notify_trade_event(session, trade, title, detail, mode=mode)

    # --- Recommendation Lifecycle Actions ---

    async def close_recommendation_async(self, rec_id: int, user_id: Optional[str], exit_price: Decimal, 
                                         db_session: Optional[Session] = None, reason: str = "MANUAL_CLOSE", 
                                         rebuild_alerts: bool = True):
        """✅ FIXED: Added exit_price validation from v106."""
        if db_session is None:
             with session_scope() as s: 
                 return await self.close_recommendation_async(rec_id, user_id, exit_price, s, reason, rebuild_alerts)
        
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Rec not found")
        if rec.status == RecommendationStatusEnum.CLOSED: 
            return self.repo._to_entity(rec)

        is_system = reason in ["SL_HIT", "TP_HIT", "PARTIAL_FINAL", "AUTO_CLOSE_FINAL_TP"]
        # E-M2 (owner approved): a manual close of a PENDING recommendation that never activated is a
        # cancellation, not a market result: no exit price, no FINAL_CLOSE, no PnL. It mirrors
        # process_invalidation_event, and tracked followers are cancelled with it (F-76 semantics).
        # A system close reason keeps the existing path.
        manual_pending_cancel = rec.status == RecommendationStatusEnum.PENDING and not is_system

        # ✅ RESTORED: Exit price validation from v106
        if not manual_pending_cancel and (not exit_price.is_finite() or exit_price <= 0):
            raise ValueError("Exit price invalid.")

        if user_id and not is_system:
             user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
             if not user or rec.analyst_id != user.id: 
                 raise ValueError("Access Denied")

        if manual_pending_cancel:
            rec.status = RecommendationStatusEnum.CLOSED
            rec.closed_at = datetime.now(timezone.utc)
            rec.open_size_percent = Decimal(0)
            rec.profit_stop_active = False
            cancel_data = {"mode": "MANUAL", "reason": reason}
            db_session.add(RecommendationEvent(
                recommendation_id=rec.id,
                event_type="PENDING_CANCELLED",
                event_data=cancel_data,
            ))
            await self._sync_tracked_trades_from_recommendation(
                db_session,
                rec,
                "SOURCE_CANCELLED",
                cancel_data,
                mode="MANUAL",
                title="🚫 Source Recommendation Cancelled",
            )
            if self.alert_service:
                await self.alert_service.remove_single_trigger("recommendation", rec.id)
            await self.notify_reply(
                rec.id,
                "🚫 Signal cancelled before activation. No entry or result was recorded.",
                db_session,
                operation="CLOSE",
            )
            await self._commit_and_dispatch(db_session, rec, rebuild_alerts=rebuild_alerts)
            return self.repo._to_entity(rec)

        rec.status = RecommendationStatusEnum.CLOSED
        rec.exit_price = exit_price
        rec.closed_at = datetime.now(timezone.utc)
        rec.open_size_percent = Decimal(0)
        rec.profit_stop_active = False

        close_event_data = {
            "price": float(exit_price),
            "reason": reason,
            "mode": "AUTO" if is_system else "MANUAL",
        }
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="FINAL_CLOSE",
            event_data=close_event_data,
        ))
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_CLOSED",
            close_event_data,
            mode="AUTO" if is_system else "MANUAL",
            title="🏁 Source Recommendation Closed",
        )
        
        if self.alert_service:
            await self.alert_service.remove_single_trigger("recommendation", rec.id)

        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(
            rec.id,
            f"✅ Signal Closed at {_format_price(exit_price)}",
            db_session,
            operation="CLOSE",
        )
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=rebuild_alerts)
        return self.repo._to_entity(rec)

    async def partial_close_async(self, rec_id: int, user_id: str, close_percent: Decimal, 
                                  price: Decimal, db_session: Session, triggered_by: str = "MANUAL"):
        """✅ FIXED: Corrected Decimal comparison and actual_close logic from v106."""
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Rec not found")
        if rec.status == RecommendationStatusEnum.CLOSED: 
            return self.repo._to_entity(rec)
        if rec.status != RecommendationStatusEnum.ACTIVE: 
            raise ValueError(f"Cannot close. Status is {rec.status.value}")

        # Same guard as close_recommendation_async: an unusable price is refused before any mutation.
        if price is None or not price.is_finite() or price <= 0:
            raise ValueError("Exit price invalid.")

        if user_id:
             user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
             if not user or rec.analyst_id != user.id: 
                 raise ValueError("Access Denied")
            
        curr_pct = _to_decimal(rec.open_size_percent)
        # ✅ RESTORED: actual_close calculation from v106
        actual_close = min(_to_decimal(close_percent), curr_pct)
        
        rec.open_size_percent = curr_pct - actual_close
        pnl = float(price_return_pct(effective_entry(rec), price, rec.side))
        
        partial_event_data = {
            "price": float(price),
            "lifecycle_close_percent": float(actual_close),
            "observed_return_pct": float(pnl),
            "mode": triggered_by,
            "execution_status": "NOT_FILLED",
            "execution_evidence": False,
        }
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="PARTIAL",
            event_data=partial_event_data,
        ))
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_PARTIAL",
            partial_event_data,
            mode=triggered_by,
            title="💰 Source Partial Close",
        )
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(
            rec.id, 
            f"🎯 Partial Lifecycle Milestone: {actual_close:g}% observed at {_format_price(price)} (Return: {pnl:.2f}%)",
            db_session
        )
        
        # ✅ FIXED: Compare Decimal with Decimal, not float
        if rec.open_size_percent < Decimal('0.1'):
             return await self.close_recommendation_async(
                 rec.id, user_id, price, db_session, "PARTIAL_FINAL", rebuild_alerts=False
             )
        
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=False)
        return self.repo._to_entity(rec)

    # --- Recommendation Updates ---

    async def update_sl_for_user_async(self, rec_id: int, user_id: str, new_sl: Decimal, 
                                       db_session: Optional[Session] = None, *, engine_mode: Optional[str] = None):
        """`engine_mode` ("TRAILING" or "BREAK_EVEN") is passed only by the strategy engine's own stop moves: a profit-protecting
        stop may sit at or beyond entry (protection_policy.py), so the loss-side rule of a manual edit is skipped for it. Every other
        check (positive finite values, targets, closed trade) still runs. A manual edit never sets it."""
        if db_session is None: 
            with session_scope() as s: 
                return await self.update_sl_for_user_async(rec_id, user_id, new_sl, s, engine_mode=engine_mode)
        
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        _require_rec_owner(db_session, rec, user_id)
        if rec.status == RecommendationStatusEnum.CLOSED: 
            raise ValueError("Closed")

        try:
            targets_list = [
                {'price': _to_decimal(t.get('price')), 
                 'close_percent': t.get('close_percent', 0.0)} 
                for t in (rec.targets or [])
            ]
            _validate_recommendation_data(
                rec.side, _to_decimal(rec.entry), new_sl, 
                targets_list, is_breakeven_move=False, skip_stop_side=engine_mode in _ENGINE_SL_MODES,
            )
        except ValueError as e:
            raise ValueError(f"Invalid SL: {e}")

        _sl_mode = engine_mode if engine_mode in _ENGINE_SL_MODES else "MANUAL"
        rec.stop_loss = new_sl
        sl_event_data = {"new": str(new_sl)}
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="SL_UPDATED",
            event_data={**sl_event_data, "mode": _sl_mode},
        ))
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_SL_UPDATED",
            {"stop_loss": new_sl, **sl_event_data},
            mode=_sl_mode,
        )
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(rec.id, f"⚠️ SL Updated to {_format_price(new_sl)}", db_session)
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True)
        return self.repo._to_entity(rec)

    async def update_targets_for_user_async(self, rec_id: int, user_id: str, 
                                            new_targets: List[Dict], db_session: Session):
        """✅ FIXED: Restored validation from v106."""
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        _require_rec_owner(db_session, rec, user_id)
        if rec.status == RecommendationStatusEnum.CLOSED: 
            raise ValueError("Closed")
        
        # ✅ RESTORED: Validation logic from v106
        try:
            targets_validated = [
                {'price': _to_decimal(t['price']), 
                 'close_percent': t.get('close_percent', 0.0)} 
                for t in new_targets
            ]
            _validate_recommendation_data(
                rec.side, _to_decimal(rec.entry), 
                _to_decimal(rec.stop_loss), targets_validated
            )
            # F-24: only a target EDIT is capped at 100 total. The shared validator is also used by SL and
            # breakeven moves over stored targets, so it must not reject legacy rows that total more.
            if not close_percent_total_is_valid(targets_validated):
                raise ValueError("Targets close percentages must total at most 100.")
        except ValueError as e:
            raise ValueError(f"Invalid Targets: {e}")
             
        rec.targets = [
            {'price': str(t['price']), 'close_percent': t['close_percent']}
            for t in targets_validated
        ]
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="TP_UPDATED",
            event_data={"mode": "MANUAL"},
        ))
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_TARGETS_UPDATED",
            {"targets": rec.targets},
            mode="MANUAL",
        )
        
        # ✅ FIXED: Added await (from v106)

        await self.notify_reply(rec.id, "🎯 Targets Updated", db_session)
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=True)
        return self.repo._to_entity(rec)
    
    async def update_entry_and_notes_async(self, rec_id: int, user_id: str, 
                                           new_entry: Optional[Decimal], new_notes: Optional[str], 
                                           db_session: Session):
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        _require_rec_owner(db_session, rec, user_id)
        
        updated = False
        if new_entry is not None:
            if rec.status != RecommendationStatusEnum.PENDING: 
                raise ValueError("Entry only editable PENDING.")
            if new_entry <= 0: 
                raise ValueError("Entry must be positive")
            if rec.entry != new_entry:
                # Same geometry rules as creation, checked BEFORE any assignment so a rejection saves nothing.
                from capitalguard.application.services.creation_service import CreationService
                CreationService.__new__(CreationService)._validate_recommendation_data(
                    rec.side,
                    new_entry,
                    _to_decimal(rec.stop_loss),
                    [{'price': _to_decimal(t.get('price')), 'close_percent': t.get('close_percent', 0.0)}
                     for t in (rec.targets or [])],
                )
                rec.entry = new_entry
                updated = True
        if new_notes is not None:
             rec.notes = new_notes
             updated = True
        
        if updated:
            db_session.add(RecommendationEvent(
                recommendation_id=rec.id, 
                event_type="DATA_UPDATED"
            ))
            # ✅ FIXED: Added await (from v106)
            await self.notify_reply(rec.id, "✏️ Data Updated", db_session)
            await self._commit_and_dispatch(db_session, rec, rebuild_alerts=True)
        return self.repo._to_entity(rec)
    
    async def set_exit_strategy_async(self, rec_id: int, user_id: str, mode: str, 
                                      price: Optional[Decimal] = None, 
                                      trailing_value: Optional[Decimal] = None, 
                                      active: bool = True, session: Optional[Session] = None,
                                      trailing_unit: Optional[str] = None):
        if session is None: 
            with session_scope() as s: 
                return await self.set_exit_strategy_async(
                    rec_id, user_id, mode, price, trailing_value, active, s, trailing_unit=trailing_unit
                )
        
        rec = self.repo.get_for_update(session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        _require_rec_owner(session, rec, user_id)
        
        candidate = {
            "profit_stop_mode": mode,
            "profit_stop_active": active,
            "side": rec.side,
            "entry": rec.entry,
            "stop_loss": rec.stop_loss,
            "profit_stop_price": price if price is not None else rec.profit_stop_price,
            "profit_stop_trailing_value": trailing_value if trailing_value is not None else rec.profit_stop_trailing_value,
            "break_even_after_profit_pct": getattr(rec, "break_even_after_profit_pct", None),
            "break_even_buffer": getattr(rec, "break_even_buffer", Decimal("0")),
        }
        ProtectionPolicy.from_record(candidate).validate()
        rec.profit_stop_mode = str(mode).upper()
        rec.profit_stop_active = active
        if price is not None:
            rec.profit_stop_price = price
        if trailing_value is not None:
            rec.profit_stop_trailing_value = trailing_value
            rec.profit_stop_trailing_unit = trailing_unit if trailing_unit in ("percentage", "price_distance") else "legacy_guess"

        if not active:
            msg = "❌ Strategy Cancelled"
        elif rec.profit_stop_mode == "TRAILING":
            msg = f"📈 Strategy: TRAILING. {describe_trailing(_to_decimal(rec.profit_stop_trailing_value), rec.side, unit=rec.profit_stop_trailing_unit)}"
        else:
            msg = f"📈 Strategy: {rec.profit_stop_mode}"
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(rec.id, msg, session)
        await self._commit_and_dispatch(session, rec, rebuild_alerts=True)
        return self.repo._to_entity(rec)

    _BE_PRICE_TIMEOUT_SECONDS = 6.0
    _BE_UNAVAILABLE = "Cannot move to BE: live price unavailable, try again."
    _BE_BEYOND = "Cannot move to BE: price is already beyond the breakeven level."
    _BE_OFFGRID = "Cannot move to BE: this entry cannot be matched at the supported price precision. No change was made."

    async def _fetch_breakeven_price(self, asset: Any, market: Any = "Futures") -> Optional[Decimal]:
        """Binance-only live price for the BE guard, fetched BEFORE any row lock and time-bounded.
        Uses PriceService.get_binance_live_price: no cache layers and no CoinGecko fallback.
        Any failure, timeout or unusable value returns None (the caller refuses)."""
        svc = getattr(self, "alert_service", None)
        price_service = getattr(svc, "price_service", None) if svc is not None else None
        fetch = getattr(price_service, "get_binance_live_price", None)
        if fetch is None or asset is None:
            return None
        try:
            raw = await asyncio.wait_for(fetch(str(getattr(asset, "value", asset)), market), self._BE_PRICE_TIMEOUT_SECONDS)
            price = Decimal(str(raw)) if raw is not None else None
        except Exception as exc:
            _log_swallowed(logger, "lifecycle_service:be_guard", exc, level=logging.WARNING)
            return None
        if price is None or not price.is_finite() or price <= 0:
            return None
        return price

    @staticmethod
    def _normalize_market(raw: Any) -> Optional[str]:
        """Exactly Spot or Futures (case-insensitive), else None (ambiguous: callers refuse)."""
        text = str(getattr(raw, "value", raw) or "").strip().lower()
        return {"spot": "Spot", "futures": "Futures"}.get(text)

    def _user_trade_identity(self, db_session: Session, asset: Any, source_recommendation_id: Any, source_type: Any) -> tuple:
        """(asset, market) used for the BE price. UserTrade has no market column.
        Tracked from a recommendation: the source recommendation's market (missing source or unknown value -> None, refuse).
        No source recommendation: legacy/manual rows are treated as Futures, which is what repository.py hardcodes today;
        that is an unverified assumption for manual/forwarded trades, not proven market truth."""
        if source_recommendation_id is not None:
            raw = db_session.query(Recommendation.market).filter(Recommendation.id == source_recommendation_id).scalar()
            return (asset, self._normalize_market(raw))
        if str(source_type or "").upper() == "TRACKED_RECOMMENDATION":
            return (asset, None)  # tracked but the source link is gone (FK SET NULL): ambiguous
        return (asset, "Futures")

    def user_trade_be_identity(self, db_session: Session, *filters: Any) -> tuple:
        """Plain-column pre-read (no row lock, no network) of the (asset, market) identity for a UserTrade."""
        row = db_session.query(UserTrade.asset, UserTrade.source_recommendation_id, UserTrade.source_type).filter(*filters).first()
        if row is None:
            return (None, None)
        return self._user_trade_identity(db_session, row[0], row[1], row[2])

    async def snapshot_breakeven_price_async(self, identity: Any, market: Any = None) -> tuple:
        """(identity, Binance price or None) fetched with no row lock held. identity is (asset, market) from
        user_trade_be_identity. A caller that has to lock the row before calling the BE move (the web command)
        takes this first and passes it as be_price_snapshot."""
        if isinstance(identity, tuple):
            asset, mkt = identity
        else:
            asset, mkt = identity, (market if market is not None else "Futures")
        price = await self._fetch_breakeven_price(asset, mkt) if mkt else None
        return ((asset, mkt), price)

    def _refuse_breakeven_if_market_through(self, side: Any, price: Optional[Decimal], new_stop: Decimal) -> None:
        """Pure check, run under the row lock with the price fetched earlier.
        LONG needs price > stop, SHORT needs price < stop. A missing price refuses (never fails open)."""
        if price is None or not price.is_finite() or price <= 0:
            raise ValueError(self._BE_UNAVAILABLE)
        s = str(getattr(side, "value", side)).upper()
        if (s == "LONG" and price <= new_stop) or (s == "SHORT" and price >= new_stop):
            raise ValueError(self._BE_BEYOND)

    async def move_sl_to_breakeven_async(self, rec_id: int, db_session: Optional[Session] = None, user_id: Optional[str] = None):
        if db_session is None: 
            with session_scope() as s: 
                return await self.move_sl_to_breakeven_async(rec_id, s, user_id=user_id)
        
        # BE guard: fetch the Binance price BEFORE taking the row lock (no network call under the lock).
        pre = db_session.query(Recommendation.asset, Recommendation.market).filter(Recommendation.id == rec_id).first()
        pre_asset, pre_market = (pre[0], pre[1]) if pre else (None, None)
        be_price = await self._fetch_breakeven_price(pre_asset, pre_market or "Futures")

        rec = self.repo.get_for_update(db_session, rec_id)
        if rec:
            _require_rec_owner(db_session, rec, user_id)
        if not rec or rec.status != RecommendationStatusEnum.ACTIVE: 
            raise ValueError("Only ACTIVE trades.")
            
        entry = _to_decimal(rec.entry)
        try:
            new_sl = _breakeven_stop(rec.side, entry)
        except ValueError:
            raise ValueError(self._BE_OFFGRID)
        
        try:
            targets_list = [
                {'price': _to_decimal(t.get('price')), 
                 'close_percent': t.get('close_percent', 0.0)} 
                for t in (rec.targets or [])
            ]
            _validate_recommendation_data(
                rec.side, entry, new_sl, 
                targets_list, is_breakeven_move=True
            )
        except ValueError as e:
            raise ValueError(f"Cannot move to BE: {e}")

        if rec.asset != pre_asset or rec.market != pre_market:
            be_price = None  # the row changed between the price fetch and the lock: refuse
        self._refuse_breakeven_if_market_through(rec.side, be_price, new_sl)
        rec.stop_loss = new_sl
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id, 
            event_type="SL_UPDATED", 
            event_data={"reason": "BreakEven", "new": str(new_sl), "mode": "MANUAL"}
        ))
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(rec.id, f"🛡️ Moved to Break-Even: {_format_price(new_sl)}", db_session)
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True)
        return self.repo._to_entity(rec)

    # --- Event Processors (System) ---

    async def process_tp_hit_event(self, item_id: int, target_index: int, price: Decimal):
        # Refuse an unusable trigger price before any write: notify_reply commits the TP event and queues
        # the notice, so a later refusal in partial_close_async would leave a recorded hit with no close.
        if price is None or not price.is_finite() or price <= 0:
            raise ValueError("Exit price invalid.")
        with session_scope() as s:
            rec_orm = self.repo.get_for_update(s, item_id)
            if not rec_orm or rec_orm.status != RecommendationStatusEnum.ACTIVE: 
                return
            
            event_type = f"TP{target_index}_HIT"
            if any(e.event_type == event_type for e in (rec_orm.events or [])): 
                return
            
            s.add(RecommendationEvent(
                recommendation_id=rec_orm.id, 
                event_type=event_type,
                event_data={"price": float(price), "mode": "AUTO"},
            ))
            
            # ✅ FIXED: Added await (from v106)
            await self.notify_reply(
                rec_orm.id, 
                f"🎯 Hit TP{target_index} at {_format_price(price)}!", 
                db_session=s
            )
            s.flush()

            try: 
                target_info = rec_orm.targets[target_index - 1]
            except: 
                target_info = {}
            
            close_percent = _to_decimal(target_info.get("close_percent", 0))
            analyst_uid = str(rec_orm.analyst.telegram_user_id) if rec_orm.analyst else None
            
            if analyst_uid and close_percent > 0:
                await self.partial_close_async(
                    rec_orm.id, analyst_uid, close_percent, price, s, triggered_by="AUTO"
                )
            
            rec_orm = self.repo.get(s, item_id)
            if not rec_orm: 
                return 

            is_final = (target_index == len(rec_orm.targets or []))
            should_close = (rec_orm.exit_strategy == ExitStrategyEnum.CLOSE_AT_FINAL_TP and is_final)
            
            if (should_close or rec_orm.open_size_percent < Decimal('0.1')) and rec_orm.status == RecommendationStatusEnum.ACTIVE:
                 await self.close_recommendation_async(
                     rec_orm.id, analyst_uid, price, s, "AUTO_FINAL", rebuild_alerts=False
                 )
            elif close_percent <= 0:
                await self._commit_and_dispatch(s, rec_orm, rebuild_alerts=False)

    async def process_sl_hit_event(self, item_id: int, price: Decimal):
         with session_scope() as s:
             rec = self.repo.get_for_update(s, item_id)
             if rec and rec.status == RecommendationStatusEnum.ACTIVE:
                 await self.close_recommendation_async(
                     rec.id, None, price, s, "SL_HIT", rebuild_alerts=False
                 )

    async def process_activation_event(self, item_id: int, activation_price=None, late: bool = False):
        with session_scope() as s:
             rec = self.repo.get_for_update(s, item_id)
             if rec and rec.status == RecommendationStatusEnum.PENDING:
                 rec.status = RecommendationStatusEnum.ACTIVE
                 rec.activated_at = datetime.now(timezone.utc)
                 event_data = {"mode": "AUTO"}
                 if activation_price is not None:
                     rec.entry_activation_price = _to_decimal(activation_price)
                     rec.entry_activation_late = bool(late)
                     event_data.update({"activation_price": str(activation_price), "late": bool(late)})
                 s.add(RecommendationEvent(
                     recommendation_id=rec.id, 
                         event_type="ACTIVATED",
                         event_data=event_data,
                     ))

                 # H2: the engine state was seeded while PENDING (raw entry basis); re-seed it
                 # from the recorded activation price so highest/lowest start from the real basis.
                 _alerts = getattr(self, "alert_service", None)
                 if _alerts:
                     _alerts.reseed_engine_state_for_recommendation(rec)

                 # ✅ FIXED: Added await (from v106)
                 await self.notify_reply(rec.id, f"▶️ ACTIVE!", db_session=s)
                 await self._commit_and_dispatch(s, rec, rebuild_alerts=True)

    async def process_invalidation_event(self, item_id: int):
         with session_scope() as s:
             rec = self.repo.get_for_update(s, item_id)
             if rec and rec.status == RecommendationStatusEnum.PENDING:
                 rec.status = RecommendationStatusEnum.CLOSED
                 rec.closed_at = datetime.now(timezone.utc)
                 s.add(RecommendationEvent(
                     recommendation_id=rec.id, 
                     event_type="INVALIDATED",
                     event_data={"mode": "AUTO"},
                 ))
                 
                 # ✅ FIXED: Added await (from v106)
                 await self.notify_reply(rec.id, f"❌ Invalidated", db_session=s)
                 
                 if self.alert_service: 
                     await self.alert_service.remove_single_trigger("recommendation", rec.id)
                 
                 await self._commit_and_dispatch(s, rec, rebuild_alerts=False)

    # --- UserTrade Lifecycle ---
    
    async def process_user_trade_activation_event(self, item_id: int):
        with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(
                UserTrade.id == item_id
            ).with_for_update().first()

            # Smart Forwarding M1b: a WATCH item is tracked outside the portfolio and is never activated by a price
            # touch. Only a personal trade (tracking_kind NULL or PERSONAL) may auto-activate.
            if trade is not None and not trade.is_personal:
                return

            if trade and trade.status in (
                UserTradeStatusEnum.PENDING_ACTIVATION,
                UserTradeStatusEnum.WATCHLIST,
            ):
                trade.status = UserTradeStatusEnum.ACTIVATED
                trade.activated_at = datetime.now(timezone.utc)
                s.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type="ACTIVATED",
                    event_data={"mode": "AUTO"},
                ))
                await self._commit_and_dispatch(s, trade, rebuild_alerts=True)
                await self._notify_trade_event(
                    s,
                    trade,
                    "▶️ Trade Activated",
                    f"Asset: <b>#{trade.asset}</b>",
                    mode="AUTO",
                )

    async def activate_pending_user_trade_async(
        self,
        user_id: str,
        trade_id: int,
        activation_price: Decimal,
        db_session: Session,
    ) -> Optional[UserTrade]:
        """Explicitly activate an owned pending trade only when entry is reached."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        if not isinstance(activation_price, Decimal) or not activation_price.is_finite() or activation_price <= 0:
            raise ValueError("Activation price must be a positive finite Decimal")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if not trade.is_personal:
            # M2 gate B: a WATCH item is tracked outside the portfolio; explicit activation is not a way into it.
            raise ValueError("A tracked (WATCH) item is not a portfolio trade and cannot be activated")
        if trade.status == UserTradeStatusEnum.ACTIVATED:
            return trade
        if trade.status not in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST):
            raise ValueError("Only a pending UserTrade can be explicitly activated")
        side = str(getattr(trade.side, "value", trade.side) or "").upper()
        entry = _to_decimal(trade.entry)
        reached = activation_price >= entry if side == "LONG" else activation_price <= entry if side == "SHORT" else False
        if not reached:
            raise ValueError("Entry condition has not been reached")
        trade.status = UserTradeStatusEnum.ACTIVATED
        trade.activated_at = datetime.now(timezone.utc)
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="ACTIVATED",
            event_data={
                "mode": "EXPLICIT_CONTINUUM",
                "activation_price": str(activation_price),
                "entry": str(entry),
            },
        ))
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=True)
        await self._notify_trade_event(
            db_session,
            trade,
            "▶️ Trade Activated",
            f"Asset: <b>#{trade.asset}</b> · Entry: <code>{_format_price(activation_price)}</code>",
            mode="EXPLICIT_CONTINUUM",
        )
        return trade

    async def convert_watch_to_personal_async(self, user_id: str, trade_id: int, db_session: Session) -> UserTrade:
        """M3 gate (b): the explicit, owner-only way from a tracked (WATCH) item to a personal one. It is its own command and
        never goes through activate_pending: it only changes the kind to PERSONAL and leaves the status WATCHLIST, so from here
        the item behaves like any personal watchlist item (an entry touch activates it, a stop touch invalidates it). Only a
        live WATCH item converts; one that already ended (CANCELLED) is refused. Converting twice is a no-op."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        trade = db_session.query(UserTrade).filter(UserTrade.id == trade_id, UserTrade.user_id == user.id).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if trade.is_personal:
            return trade
        if trade.status != UserTradeStatusEnum.WATCHLIST:
            raise ValueError("This tracked item has already ended and cannot be converted")
        trade.tracking_kind = "PERSONAL"
        # Same plan-slot check a new personal creation applies (creation_service._shadow_tracked_rec_cap): shadow, it logs
        # what the cap would decide and refuses nothing. Only on a real WATCH to PERSONAL transition (no-op paths returned above).
        from capitalguard.application.services.creation_service import CreationService
        CreationService._shadow_tracked_rec_cap(db_session, trade)
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="WATCH_CONVERTED",
            event_data={"from": "WATCH", "to": "PERSONAL", "status": UserTradeStatusEnum.WATCHLIST.value,
                        "at": datetime.now(timezone.utc).isoformat()},
        ))
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=True)
        return trade

    async def process_user_trade_invalidation_event(self, item_id: int, price: Decimal):
         with session_scope() as s:
            trade = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if trade and trade.is_personal and trade.status in [UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST]:  # M2 gate A: a WATCH item has no closed state from a stop touch
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = price
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                s.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type="INVALIDATED",
                    event_data={"price": str(price), "mode": "AUTO"}
                ))
                
                if self.alert_service: 
                    await self.alert_service.remove_single_trigger("user_trade", item_id)
                
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                await self._notify_trade_event(
                    s,
                    trade,
                    "❌ Trade Invalidated",
                    f"Price: <code>{_format_price(price)}</code>",
                    mode="AUTO",
                )

    # M3: a WATCH item has one terminal state, CANCELLED (no market exit, no PnL), reached by a stop touch, the first
    # target touch, or age. Written here only (the single state writer); the alert engine just reports which happened.
    WATCH_TERMINAL_EVENTS = {"STOP_TOUCHED": "WATCH_STOP_TOUCHED", "TARGET_REACHED": "WATCH_TARGET_REACHED", "EXPIRED": "WATCH_EXPIRED"}

    @staticmethod
    def event_key(trade_id: int, event_type: str, event_time: datetime) -> str:
        """M4.1: the unique key of one replayed event: trade + type + the event's own time (UTC, microseconds)."""
        t = event_time if event_time.tzinfo else event_time.replace(tzinfo=timezone.utc)
        return f"{int(trade_id)}|{event_type}|{t.astimezone(timezone.utc).isoformat()}"

    @classmethod
    def add_keyed_event(cls, session: Session, trade: UserTrade, event_type: str, event_time: datetime,
                        event_data: Optional[Dict[str, Any]] = None) -> bool:
        """M4.1: append one event under its unique key. Returns True when written, False when the same event (same trade,
        type and time) is already stored, so a replay that restarts mid-way never writes a duplicate. The database is the
        arbiter (unique index; NULL keys are distinct, so keyless events never collide), so two workers cannot both write it. Only LifecycleService writes events."""
        from sqlalchemy.exc import IntegrityError
        try:
            with session.begin_nested():
                session.add(UserTradeEvent(
                    user_trade_id=trade.id, event_type=event_type, event_timestamp=event_time,
                    event_data=event_data, event_key=cls.event_key(trade.id, event_type, event_time)))
                session.flush()
        except IntegrityError:
            return False
        return True

    async def process_watch_terminal_event(self, item_id: int, reason: str, price: Optional[Decimal] = None,
                                           event_time: Optional[datetime] = None, source: str = "LIVE"):
        """The one write function for a WATCH item's end (live and, from M4.3, replay). `event_time` is the event's OWN time
        (the candle's time for a replay); without it the call is a live tick at 'now' and behaves exactly as before.
        With it the event is written under its unique key (a retry of the same event is a no-op) and the replay boundary
        applies: with a replay_marker_at set, a REPLAY may only write events strictly BEFORE the marker and LIVE only events
        AT or AFTER it, so the two sides never both own an instant and no instant is owned by neither."""
        event_type = self.WATCH_TERMINAL_EVENTS.get(reason)
        if event_type is None:
            raise ValueError("Unknown WATCH terminal reason.")
        if source not in ("LIVE", "REPLAY"):
            raise ValueError("Unknown WATCH event source.")
        if source == "REPLAY" and event_time is None:
            raise ValueError("A replayed WATCH event needs its own event time.")
        with session_scope() as s:
            trade = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if trade is None or trade.is_personal or trade.status != UserTradeStatusEnum.WATCHLIST:
                return
            at = event_time or datetime.now(timezone.utc)
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            marker = trade.replay_marker_at
            if marker is not None:
                marker = marker if marker.tzinfo else marker.replace(tzinfo=timezone.utc)
                if (source == "REPLAY" and at >= marker) or (source == "LIVE" and at < marker):
                    return
            published = trade.original_published_at
            data = {
                "reason": reason,
                "price": str(price) if price is not None else None,
                "at": at.isoformat(),
                "source": {"public_ref": trade.public_ref, "source_type": trade.source_type,
                           "watched_channel_id": trade.watched_channel_id,
                           "original_published_at": published.isoformat() if published else None},
            }
            if event_time is not None:
                if not self.add_keyed_event(s, trade, event_type, at, data):
                    return
            else:
                s.add(UserTradeEvent(user_trade_id=trade.id, event_type=event_type, event_data=data))
            trade.status = UserTradeStatusEnum.CANCELLED
            trade.close_price = None
            trade.pnl_percentage = None
            trade.open_size_percent = Decimal("0")
            trade.closed_at = at
            if self.alert_service:
                await self.alert_service.remove_single_trigger("user_trade", item_id)
            await self._commit_and_dispatch(s, trade, rebuild_alerts=False)

    # M4.3: the replay of a WATCH item over the candles since its ORIGINAL post time. In-process courtesy limiter: one replay per
    # item at a time (a second call for the same item returns IN_FLIGHT) and WATCH_REPLAY_MAX_CONCURRENT replays overall, so the
    # exchange is not hammered. Correctness never depends on it: the unique event key and the replay boundary stop duplicates.
    WATCH_REPLAY_MAX_CONCURRENT = 1
    WATCH_REPLAY_FETCH_TIMEOUT = 120.0
    _watch_replay_inflight: set = set()
    _watch_replay_sem = None

    async def replay_watch_item_async(self, item_id: int, provider=None, now: Optional[datetime] = None,
                                      use_limiter: bool = True) -> Dict[str, Any]:
        """Replays one WATCH item. Returns {"status": ..., ...}: ENDED (a terminal event was written through
        process_watch_terminal_event, source REPLAY), MARKED (no event, the whole span covered: marker written, live owns the
        marker and after), PARTIAL (data incomplete: a deterministic WATCH_REPLAY_PARTIAL event, no marker, no number),
        SKIPPED (not a WATCH item in WATCHLIST, no publish time, or already marked), IN_FLIGHT. The network call runs in a
        worker thread with NO session open."""
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as _R
        from capitalguard.application.services.alert_service import WATCH_MAX_AGE
        if use_limiter:
            if item_id in LifecycleService._watch_replay_inflight:
                return {"status": "IN_FLIGHT"}
            LifecycleService._watch_replay_inflight.add(item_id)
            if LifecycleService._watch_replay_sem is None:
                LifecycleService._watch_replay_sem = asyncio.Semaphore(self.WATCH_REPLAY_MAX_CONCURRENT)
        try:
            if use_limiter:
                async with LifecycleService._watch_replay_sem:
                    return await self._replay_watch_item(item_id, provider, now, _R, WATCH_MAX_AGE)
            return await self._replay_watch_item(item_id, provider, now, _R, WATCH_MAX_AGE)
        finally:
            LifecycleService._watch_replay_inflight.discard(item_id)

    async def _replay_watch_item(self, item_id, provider, now, _R, max_age) -> Dict[str, Any]:
        from datetime import timedelta
        with session_scope() as s:  # short read; closed before any network call
            t = s.query(UserTrade).filter(UserTrade.id == item_id).first()
            if t is None or t.is_personal or t.status != UserTradeStatusEnum.WATCHLIST or t.replay_marker_at is not None:
                return {"status": "SKIPPED", "code": "NOT_REPLAYABLE"}
            published = t.original_published_at
            if published is None:
                return {"status": "SKIPPED", "code": "PUBLISH_TIME_MISSING"}
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            side, asset, stop = t.side, t.asset, Decimal(str(t.stop_loss))
            tps = t.targets or []
            tp1 = Decimal(str(tps[0].get("price"))) if tps and tps[0].get("price") is not None else None
            market = "SPOT" if user_trade_market(t) == "Spot" else "FUTURES"
        now = now or datetime.now(timezone.utc)
        end = min(now, published + max_age + timedelta(minutes=2))  # one candle past expiry is enough to see it
        candles, failed = [], False
        try:
            if provider is None:
                from capitalguard.infrastructure.market.historical_ohlcv_provider import BinanceHistoricalOhlcvProvider
                provider = BinanceHistoricalOhlcvProvider()
            candles, _ep, _cov = await asyncio.wait_for(asyncio.to_thread(
                provider.fetch_with_coverage, asset=str(asset).upper(), market=market, interval="1m",
                start=published, end=end, limit=1000), timeout=self.WATCH_REPLAY_FETCH_TIMEOUT)
        except Exception:
            failed = True
            logger.warning("WATCH replay fetch failed for item %s", item_id, exc_info=True)
        step = timedelta(minutes=1)
        r = _R.replay_watch_candles(side, stop, tp1, candles, published, max_age, step)
        if r["event"] is not None:  # the first event of a contiguous prefix is a true first event, even if data later ends
            reason, price, at, ambiguous = r["event"]
            await self.process_watch_terminal_event(item_id, reason, price, event_time=at, source="REPLAY")
            return {"status": "ENDED", "reason": reason, "at": at, "ambiguous": ambiguous}
        covered = r["covered_until"]
        floor_now = now.replace(second=0, microsecond=0)
        if covered is None or covered < floor_now - step:
            return self._write_replay_partial(item_id, published, covered, failed)
        return self._write_replay_marker(item_id, covered)

    async def replay_watch_item_and_notify_async(self, item_id: int) -> Dict[str, Any]:
        """The creation-time replay of a followed item, then ONE private result card to the follower. Same replay function and
        boundary as before; the notice never raises and never changes the replay result."""
        result = await self.replay_watch_item_async(item_id)
        try:
            await self._notify_watch_replay_result(item_id, result)
        except Exception as exc:
            logger.warning("WATCH replay result notice failed for item %s (%s)", item_id, type(exc).__name__)
        return result

    @staticmethod
    def render_watch_replay_card(item_id: int, asset: str, side: str, result: Dict[str, Any], closed: bool = False) -> Optional[str]:
        """Plain-text simulation result for a followed item, or None when there is nothing to say (SKIPPED, IN_FLIGHT).
        Honest about scope: the replay checks the stop and the FIRST target only (not the entry, not later targets), so it says the
        PRICE touched a level after the post, never that a trade ran. `closed` is the item's real stored state after the replay:
        the card says it was closed only when it was."""
        status = (result or {}).get("status")
        head = f"📊 نتيجة محاكاة المتابعة #{item_id}\n{asset} {side}\nمن وقت النشر الأصلي (شموع دقيقة)\n\n"
        note = "\n\nملاحظة: المحاكاة تفحص الوقف والهدف الأول فقط؛ لم يُفحص الدخول ولا بقية الأهداف بعد، فهذه ليست نتيجة صفقة. لم يُنشر شيء."
        if status == "ENDED":
            at = result.get("at")
            when = at.strftime("%Y-%m-%d %H:%M UTC") if hasattr(at, "strftime") else "-"
            reason = result.get("reason")
            if reason == "STOP_TOUCHED":
                body = f"🛑 السعر لمس مستوى الوقف بعد النشر ({when}). لم يُفحص الدخول."
            elif reason == "TARGET_REACHED":
                body = f"🎯 السعر لمس مستوى الهدف الأول بعد النشر ({when}). لم يُفحص الدخول."
            else:
                body = f"⌛ انتهت مدة المتابعة (30 يومًا) في {when}."
            if result.get("ambiguous"):
                body += "\nالوقف والهدف لُمسا في الشمعة نفسها؛ احتُسب الوقف أولًا (حكم متحفظ)."
            body += "\nأُغلقت المتابعة." if closed else "\nلم تُسجَّل نتيجة نهائية للمتابعة بعد، وما زالت قيد المتابعة."
            return head + body + note
        if status == "MARKED":
            m = result.get("marker")
            when = m.strftime("%Y-%m-%d %H:%M UTC") if hasattr(m, "strftime") else "-"
            return head + f"لم يُلمس الوقف ولا الهدف الأول حتى {when}.\nالمتابعة مستمرة حيًّا من هذه اللحظة." + note
        if status == "PARTIAL":
            return head + "بيانات السوق غير مكتملة، لذلك لم تكتمل المحاكاة ولم تُسجَّل نتيجة." + note
        return None

    async def _notify_watch_replay_result(self, item_id: int, result: Dict[str, Any]) -> None:
        with session_scope() as s:
            t = s.query(UserTrade).filter(UserTrade.id == item_id).first()
            if t is None or t.is_personal:
                return
            closed = t.status != UserTradeStatusEnum.WATCHLIST      # the stored state, not the replay's claim
            text = self.render_watch_replay_card(item_id, str(t.asset), str(t.side), result, closed=closed)
            user = s.get(User, t.user_id) if text else None
            chat_id = getattr(user, "telegram_user_id", None)
        if text and chat_id:
            await self._send_private_to_user(SimpleNamespace(telegram_user_id=chat_id), text)

    @staticmethod
    def _write_replay_marker(item_id: int, covered_until: datetime) -> Dict[str, Any]:
        with session_scope() as s:
            t = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if t is None or t.is_personal or t.status != UserTradeStatusEnum.WATCHLIST or t.replay_marker_at is not None:
                return {"status": "SKIPPED", "code": "NOT_REPLAYABLE"}
            t.replay_marker_at = covered_until
        return {"status": "MARKED", "marker": covered_until}

    def _write_replay_partial(self, item_id: int, published: datetime, covered, failed: bool) -> Dict[str, Any]:
        """Incomplete data: no marker, no end, no number. One deterministic marker event (keyed at the post time) so a retry
        writes nothing twice and the row is labelled partial tracking; live tracking carries on from now."""
        with session_scope() as s:
            t = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if t is None or t.is_personal or t.status != UserTradeStatusEnum.WATCHLIST or t.replay_marker_at is not None:
                return {"status": "SKIPPED", "code": "NOT_REPLAYABLE"}
            self.add_keyed_event(s, t, "WATCH_REPLAY_PARTIAL", published, {
                "reason": "FETCH_FAILED" if failed else "COVERAGE_INCOMPLETE",
                "covered_until": covered.isoformat() if covered else None})
        return {"status": "PARTIAL", "covered_until": covered}

    async def process_user_trade_sl_hit_event(self, item_id: int, price: Decimal):
         with session_scope() as s:
            trade = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if trade and trade.status == UserTradeStatusEnum.ACTIVATED and trade.is_personal:  # M2: a WATCH item's stop touch is never a closed trade
                pnl = float(price_return_pct(trade.entry, price, trade.side))
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = price
                trade.pnl_percentage = Decimal(str(pnl))
                for _k, _v in _close_fields(trade.entry, trade.side, trade.events, price, trade.open_size_percent, Decimal(str(pnl))).items():
                    setattr(trade, _k, _v)
                pnl = float(trade.pnl_percentage) if trade.pnl_percentage is not None else pnl
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                s.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type="SL_HIT",
                    event_data={"price": str(price), "pnl": pnl, "mode": "AUTO"}
                ))
                
                if self.alert_service: 
                    await self.alert_service.remove_single_trigger("user_trade", item_id)
                
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                await self._notify_trade_event(
                    s,
                    trade,
                    "🛑 Stop Loss Hit",
                    f"Asset: <b>#{trade.asset}</b> · Price: <code>{_format_price(price)}</code> · PnL: <b>{pnl:.2f}%</b>",
                    mode="AUTO",
                )

    async def process_user_trade_tp_hit_event(self, item_id: int, target_index: int, price: Decimal):
        # Same contract as process_tp_hit_event / close guard: refuse a missing,
        # non-finite or non-positive trigger price before any session is opened,
        # so no event, close, PnL or notice is written for a bad stored target.
        if price is None or not price.is_finite() or price <= 0:
            raise ValueError("Exit price invalid.")
        with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(
                UserTrade.id == item_id
            ).with_for_update().first()
            
            if not trade or trade.status != UserTradeStatusEnum.ACTIVATED or not trade.is_personal:  # M2: a target touch on a WATCH item is never recorded as an execution
                return
            
            event_type = f"TP{target_index}_HIT"
            if any(e.event_type == event_type for e in (trade.events or [])): 
                return
            
            try:
                target_info = trade.targets[target_index - 1]
            except (IndexError, TypeError):
                target_info = {}
            close_percent = _to_decimal(target_info.get("close_percent", 0))
            trade.open_size_percent = max(
                Decimal("0"),
                _to_decimal(trade.open_size_percent) - close_percent,
            )
            s.add(UserTradeEvent(
                user_trade_id=trade.id,
                event_type=event_type,
                event_data={
                    "price": str(price),
                    "amount": float(close_percent),
                    "mode": "AUTO",
                },
            ))
            
            if target_index == len(trade.targets or []) or trade.open_size_percent < Decimal("0.1"):
                pnl = float(price_return_pct(trade.entry, price, trade.side))
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = price
                trade.pnl_percentage = Decimal(str(pnl))
                for _k, _v in _close_fields(trade.entry, trade.side, trade.events, price, close_percent + _to_decimal(trade.open_size_percent), Decimal(str(pnl))).items():
                    setattr(trade, _k, _v)
                pnl = float(trade.pnl_percentage) if trade.pnl_percentage is not None else pnl
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                
                if self.alert_service:
                    await self.alert_service.remove_single_trigger("user_trade", item_id)
                
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                await self._notify_trade_event(
                    s,
                    trade,
                    f"🎯 TP{target_index} Hit",
                    f"Asset: <b>#{trade.asset}</b> · Price: <code>{_format_price(price)}</code> · Simulated close (price touched, not an exchange order): <b>{close_percent:g}%</b>",
                    mode="AUTO",
                )
                await self._notify_trade_event(
                    s,
                    trade,
                    "🏆 Final Target Hit",
                    f"Asset: <b>#{trade.asset}</b> · Price: <code>{_format_price(price)}</code> · PnL: <b>{pnl:.2f}%</b>",
                    mode="AUTO",
                )
            else:
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                await self._notify_trade_event(
                    s,
                    trade,
                    f"🎯 TP{target_index} Hit",
                    f"Asset: <b>#{trade.asset}</b> · Price: <code>{_format_price(price)}</code> · Simulated close (price touched, not an exchange order): <b>{close_percent:g}%</b>",
                    mode="AUTO",
                )

    async def close_user_trade_async(self, user_id: str, trade_id: int, exit_price: Decimal, 
                                     db_session: Session) -> Optional[UserTrade]:
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user: 
            raise ValueError("User not found.")
        
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id, 
            UserTrade.user_id == user.id
        ).with_for_update().first()
        
        if not trade: 
            raise ValueError(f"Trade #{trade_id} not found")
        
        if trade.status == UserTradeStatusEnum.CLOSED: 
            return trade
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise ValueError("Only an activated UserTrade can be closed at a market price")
        
        pnl = 0.0
        if trade.status == UserTradeStatusEnum.ACTIVATED:
             pnl = float(price_return_pct(trade.entry, exit_price, trade.side))
        
        trade.status = UserTradeStatusEnum.CLOSED
        trade.close_price = exit_price
        trade.pnl_percentage = Decimal(str(pnl))
        if trade.events is not None:
            for _k, _v in _close_fields(trade.entry, trade.side, trade.events, exit_price, trade.open_size_percent, Decimal(str(pnl))).items():
                setattr(trade, _k, _v)
            pnl = float(trade.pnl_percentage) if trade.pnl_percentage is not None else pnl
        trade.open_size_percent = Decimal("0")
        trade.closed_at = datetime.now(timezone.utc)
        
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id, 
            event_type="MANUAL_CLOSE",
            event_data={"price": str(exit_price), "pnl": pnl, "mode": "MANUAL"}
        ))
        
        if self.alert_service:
            await self.alert_service.remove_single_trigger("user_trade", trade.id)
            
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=False)
        await self._notify_trade_event(
            db_session,
            trade,
            "✋ Trade Closed Manually",
            f"Asset: <b>#{trade.asset}</b> · Exit: <code>{_format_price(exit_price)}</code> · PnL: <b>{pnl:.2f}%</b>",
            mode="MANUAL",
        )
        return trade

    async def partial_close_user_trade_async(
        self,
        user_id: str,
        trade_id: int,
        close_percent: Decimal,
        exit_price: Decimal,
        db_session: Session,
    ) -> Optional[UserTrade]:
        """Close a strict portion of an activated, caller-owned UserTrade.

        ``close_percent`` is expressed in percentage points of the original
        position. It must be strictly smaller than the currently open portion;
        a full close continues through the explicit full-close contract.
        """
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise ValueError("Only an activated UserTrade can be partially closed at a market price")

        requested_percent = _to_decimal(close_percent)
        remaining_percent = _to_decimal(trade.open_size_percent)
        if requested_percent <= Decimal("0"):
            raise ValueError("Partial close percentage must be positive")
        if remaining_percent <= Decimal("0"):
            raise ValueError("UserTrade has no remaining open size")
        if requested_percent >= remaining_percent:
            raise ValueError("Partial close percentage must be less than the remaining open size; use full close")
        if not exit_price.is_finite() or exit_price <= Decimal("0"):
            raise ValueError("Trusted market price is unavailable")

        pnl = float(price_return_pct(trade.entry, exit_price, trade.side))
        trade.open_size_percent = remaining_percent - requested_percent
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="MANUAL_PARTIAL_CLOSE",
            event_data={
                "price": str(exit_price),
                "amount": float(requested_percent),
                "pnl": pnl,
                "remaining_open_size_percent": float(trade.open_size_percent),
                "mode": "MANUAL",
            },
        ))
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=False)
        await self._notify_trade_event(
            db_session,
            trade,
            "💰 Trade Partially Closed Manually",
            (
                f"Asset: <b>#{trade.asset}</b> · Exit: <code>{_format_price(exit_price)}</code> "
                f"· Closed: <b>{requested_percent:g}%</b> · Remaining: <b>{trade.open_size_percent:g}%</b> "
                f"· PnL: <b>{pnl:.2f}%</b>"
            ),
            mode="MANUAL",
        )
        return trade

    async def move_user_trade_stop_to_breakeven_async(
        self,
        user_id: str,
        trade_id: int,
        db_session: Session,
        be_price_snapshot: Optional[tuple] = None,
    ) -> Optional[UserTrade]:
        """Move an owned activated UserTrade stop exactly to its stored entry.

        This is deliberately not a generic stop-edit command. It never accepts a
        browser-supplied price, and it refuses a move that would worsen an
        already-protected stop.
        """
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        # BE guard: fetch the Binance price BEFORE taking the row lock (no network call under the lock).
        if be_price_snapshot is not None:
            pre_asset, be_price = be_price_snapshot  # taken by the caller before it locked the row
        else:
            pre_asset = self.user_trade_be_identity(db_session, UserTrade.id == trade_id, UserTrade.user_id == user.id)
            be_price = await self._fetch_breakeven_price(*pre_asset) if pre_asset[1] else None
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise ValueError("Only an activated UserTrade can move its stop to breakeven")

        entry = _to_decimal(trade.entry)
        current_stop = _to_decimal(trade.stop_loss)
        side = str(trade.side).upper()
        if entry <= Decimal("0") or current_stop <= Decimal("0"):
            raise ValueError("UserTrade entry and stop loss must be positive")
        if side == "LONG":
            if current_stop >= entry:
                raise ValueError("UserTrade stop loss is already at or beyond breakeven")
        elif side == "SHORT":
            if current_stop <= entry:
                raise ValueError("UserTrade stop loss is already at or beyond breakeven")
        else:
            raise ValueError("UserTrade side is invalid")

        if self._user_trade_identity(db_session, trade.asset, trade.source_recommendation_id, trade.source_type) != tuple(pre_asset):
            be_price = None  # the row (asset or source market) changed between the price fetch and the lock: refuse
        self._refuse_breakeven_if_market_through(side, be_price, entry)
        trade.stop_loss = entry
        previous_stop_loss = format(current_stop.normalize(), "f")
        breakeven_stop_loss = format(entry.normalize(), "f")
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="MANUAL_STOP_MOVED_TO_BREAKEVEN",
            event_data={
                "previous_stop_loss": previous_stop_loss,
                "new_stop_loss": breakeven_stop_loss,
                "reason": "BREAKEVEN",
                "mode": "MANUAL",
            },
        ))
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=True)
        await self._notify_trade_event(
            db_session,
            trade,
            "🛡️ Stop Loss Moved to Break-Even",
            f"Asset: <b>#{trade.asset}</b> · Stop: <code>{_format_price(entry)}</code> · Entry protected.",
            mode="MANUAL",
        )
        return trade

    async def update_pending_user_trade_entry_async(
        self,
        user_id: str,
        trade_id: int,
        new_entry: Decimal,
        db_session: Session,
    ) -> Optional[UserTrade]:
        """Amend entry before activation only; active and terminal history is immutable."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            raise ValueError("Only a non-activated UserTrade entry can be amended")

        entry = _to_decimal(new_entry)
        stop_loss = _to_decimal(trade.stop_loss)
        side = str(trade.side).upper()
        if entry <= Decimal("0") or stop_loss <= Decimal("0"):
            raise ValueError("UserTrade entry and stop loss must be positive")
        target_prices = [_to_decimal(target.get("price")) for target in (trade.targets or []) if isinstance(target, dict)]
        if any(price <= Decimal("0") for price in target_prices):
            raise ValueError("UserTrade targets must be positive")
        if side == "LONG":
            if stop_loss >= entry or any(price <= entry for price in target_prices):
                raise ValueError("LONG entry must remain above stop loss and below all targets")
        elif side == "SHORT":
            if stop_loss <= entry or any(price >= entry for price in target_prices):
                raise ValueError("SHORT entry must remain below stop loss and above all targets")
        else:
            raise ValueError("UserTrade side is invalid")

        previous_entry = _to_decimal(trade.entry)
        if entry == previous_entry:
            raise ValueError("UserTrade entry is already set to this value")
        trade.entry = entry
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="MANUAL_PENDING_ENTRY_UPDATED",
            event_data={
                "previous_entry": format(previous_entry.normalize(), "f"),
                "new_entry": format(entry.normalize(), "f"),
                "mode": "MANUAL",
            },
        ))
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=True)
        await self._notify_trade_event(
            db_session,
            trade,
            "✏️ Pending Trade Entry Updated",
            f"Asset: <b>#{trade.asset}</b> · Entry: <code>{_format_price(entry)}</code> · Awaiting activation.",
            mode="MANUAL",
        )
        return trade

    async def cancel_pending_user_trade_async(self, user_id: str, trade_id: int, db_session: Session) -> Optional[UserTrade]:
        """Cancel a watchlist or pending-activation record without a market exit or PnL."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise ValueError("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise ValueError(f"Trade #{trade_id} not found")
        if trade.status == UserTradeStatusEnum.CANCELLED:
            return trade
        if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            raise ValueError("Only a pending UserTrade can be cancelled")

        prior_status = trade.status.value
        trade.status = UserTradeStatusEnum.CANCELLED
        trade.close_price = None
        trade.pnl_percentage = None
        trade.open_size_percent = Decimal("0")
        trade.closed_at = datetime.now(timezone.utc)
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type="PENDING_CANCELLED",
            event_data={"mode": "MANUAL", "prior_status": prior_status, "reason": "USER_CANCELLED_BEFORE_ACTIVATION"},
        ))
        if self.alert_service:
            await self.alert_service.remove_single_trigger("user_trade", trade.id)
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=False)
        await self._notify_trade_event(
            db_session,
            trade,
            "🚫 Pending Trade Cancelled",
            f"Asset: <b>#{trade.asset}</b> · No market entry or PnL was recorded.",
            mode="MANUAL",
        )
        return trade

# --- END OF PRODUCTION READY FILE ---
