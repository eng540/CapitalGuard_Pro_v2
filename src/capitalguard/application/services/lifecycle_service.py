# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/lifecycle_service.py ---
# File: src/capitalguard/application/services/lifecycle_service.py
# Version: v106.0.1-PRODUCTION-MERGED
# ✅ MERGED FIXES:
#    1. ✅ All critical fixes from v106.0.0 maintained
#    2. ✅ Added 'await' to ALL notify_reply calls (from v106)
#    3. ✅ Fixed _commit_and_dispatch to re-raise exceptions after rollback (from v106)
#    5. ✅ Restored validation in update_targets_for_user_async (from v106)
#    6. ✅ Added exit_price validation in close_recommendation_async (from v106)
#    7. ✅ Fixed Decimal comparison and actual_close logic in partial_close_async (from v106)
#    8. ✅ ADDED: Detached Instance Fix with session.refresh() from v200
#    9. ✅ ADDED: Improved user_id parsing for performance from v200

from __future__ import annotations
import hashlib
import logging
import asyncio
from contextlib import nullcontext as _nullcontext
import inspect
import json
from types import SimpleNamespace
from typing import List, Optional, Dict, Any
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from sqlalchemy import event as _sa_event, func, null
from sqlalchemy.orm import Session
from sqlalchemy.orm import selectinload

# Infrastructure & Domain Imports
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, User,
    PublicationDelivery, PublicationDeliveryOperation, PublicationDeliveryStatus,
    RecommendationStatusEnum, UserTrade,
    ExitStrategyEnum,
    UserTradeStatusEnum, 
    UserTradeEvent
)
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository, user_trade_market
from capitalguard.infrastructure.market.market_venue import index_market
from capitalguard.domain.value_objects import (
    close_percent_total_is_valid, declared_remainder_percent, dust_close_applies,
    share_precision_is_storable, stored_open_after_shares, stored_open_percent,
    targets_share_precision_error, SHARE_PRECISION_REFUSAL_AR,
)
from capitalguard.domain.scalar_crossing import ScalarCrossing, scalar_crossing_fields
from capitalguard.domain.entities import (
    Recommendation as RecommendationEntity,
)
from capitalguard.application.display_presentation import (
    arabic_event_label, arabic_mode_label, display_ref_or_unavailable,
    qualified_display_ref, qualified_owner_code, scoped_display_ref,
)
from capitalguard.application.services.recommendation_audit_evidence import (
    effective_terms, stage_latch_release, stage_terms_amendment,
)
from capitalguard.application.services.scalar_target_terms import (
    require_preserved_hit_targets, scalar_target_terms, target_edit_affected_slots,
)
from capitalguard.application.services.trailing_restart import TrailingPoint, TrailingRecoveryFence, checkpoint_payload, latest_event_id
from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
from capitalguard.domain.protection_policy import ProtectionPolicy
from capitalguard.domain.financial_metrics import price_return_pct, effective_entry
from capitalguard.infrastructure.observability.swallow import log_swallowed as _log_swallowed

from capitalguard.interfaces.formatting.channel_lifecycle import (
    event_line, face_percent, face_price, face_share)

# Type-only imports
if False:
    from .alert_service import AlertService
    from .publication_outbox_service import PublicationOutboxService

logger = logging.getLogger(__name__)

# Captured at import: staging checks event identity against the real
# model classes even if a caller/test rebinds the module names above.
_TICK_EVENT_TYPES = (RecommendationEvent, UserTradeEvent)

# --- Helper Functions ---

def _scoped_scalar_crossing(rec, crossing: ScalarCrossing | None) -> ScalarCrossing | None:
    if crossing is not None and crossing.observed_at_utc is not None:
        symbol = str(getattr(rec.asset, 'value', rec.asset)).upper()
        if crossing.market != index_market(rec.market) or crossing.symbol != symbol:
            return ScalarCrossing(missing_reason='SOURCE_SCOPE_MISMATCH')
    return crossing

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


def _tp_hit_index(event_type: Any) -> Optional[int]:
    """Canonical TPn_HIT index, else None — never raises.

    Event type is unrestricted stored text: TP²_HIT passes isdigit()
    yet int() raises, and TP0_HIT / TP01_HIT / an overlong digit run
    are not names any writer records. Only ASCII digits, no leading
    zero, index >= 1, bounded length.
    """
    if not isinstance(event_type, str):
        return None
    if not (event_type.startswith('TP') and event_type.endswith('_HIT')):
        return None
    digits = event_type[2:-4]
    if (not digits or len(digits) > 9 or not digits.isascii()
            or not digits.isdigit() or digits[0] == '0'):
        return None
    return int(digits)


def _is_malformed_tp_hit(event_type: Any) -> bool:
    return (isinstance(event_type, str)
            and event_type.startswith('TP')
            and event_type.endswith('_HIT')
            and _tp_hit_index(event_type) is None)


class _SettleEventView:
    """A just-written settle event as the exits record (position_returns) sees it: add_keyed_event writes to the session, which
    never lands in the already-loaded trade.events collection, so the settlement passes these views alongside the loaded events."""
    __slots__ = ("event_type", "event_timestamp", "event_data", "id")

    def __init__(self, event_type: str, event_timestamp: Any, event_data: Optional[Dict[str, Any]] = None):
        self.event_type = event_type
        self.event_timestamp = event_timestamp
        self.event_data = event_data
        self.id = 0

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


class UserTradeManagementRejected(ValueError):
    """A known trade-management precondition refused the request before success."""
FOLLOWER_NOTICES_KEY = "cg_follower_notices"


class _NoticeIdentityFailed(RuntimeError):
    """Identity decoration for a private notice failed; stage it plain."""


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
        info.pop("cg_tick_events", None)


@_sa_event.listens_for(Session, "before_flush")
def _capture_tick_events(session, flush_context, instances) -> None:
    """Architecture phase 2: remember financial events created in this
    transaction (even if an earlier flush already assigned their ids)
    so _stage_tick_result_rows can stage one result row per event in
    the same commit.  Intent rows are not financial transitions."""
    info = getattr(session, "info", None)
    if not isinstance(info, dict):
        return
    captured = info.setdefault("cg_tick_events", [])
    seen = {id(o) for o in captured}
    for obj in list(getattr(session, "new", ())):
        if isinstance(obj, _TICK_EVENT_TYPES) \
                and getattr(obj, "event_type", None) \
                != 'PRIVATE_NOTICE_INTENT' and id(obj) not in seen:
            captured.append(obj)
            seen.add(id(obj))


# --- Main Service Class ---

from capitalguard.application.services.position_returns import close_fields as _close_fields
from capitalguard.application.services.position_returns import close_fields_from_exits as _close_fields_from_exits
from capitalguard.application.services.position_returns import exits_from_events, exits_ledger_open_pct, position_result, quantize_native_return


_ENGINE_SL_MODES = frozenset({"TRAILING", "BREAK_EVEN"})  # the only stop moves the strategy engine makes

# Every open-size writer quantizes its subtraction to the stored scale
# (recommendations and user_trades NUMERIC(5,2)): the column never rounds
# a value the in-memory state or a notice still promises open.


def _stored_open_size(value):
    # One stored-scale derivation for writers and for any text that names
    # the remainder: the column never rounds a value the notice promises.
    return stored_open_percent(value)


class _NativeFollowerResultOutOfRange(ValueError):
    """A native batch cannot be persisted without changing a follower result."""


def trailing_notice_decision(side, entry, last_notified_stop, new_stop,
                             trailing_value, trailing_unit, breakeven_notified):
    """Owner calibration 2026-12-23 18:42: notify only when the trailing
    stop has advanced 1.0x the trailing distance from the LAST NOTIFIED
    stop (per audience/card), plus one break-even crossing per strategy
    version. Returns 'breakeven', 'progress' or None. Pure Decimal math;
    an unusable distance never invents a notice."""
    try:
        entry_d = Decimal(str(entry)); last = Decimal(str(last_notified_stop))
        new = Decimal(str(new_stop)); value = Decimal(str(trailing_value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not all(v.is_finite() and v > 0 for v in (entry_d, last, new, value)):
        return None
    long_side = str(getattr(side, 'value', side) or '').upper() == 'LONG'
    advance = (new - last) if long_side else (last - new)
    if advance <= 0:
        return None
    if not breakeven_notified:
        crossed = (last < entry_d <= new) if long_side else (last > entry_d >= new)
        if crossed:
            return 'breakeven'
    if trailing_unit == 'percentage' or (trailing_unit in (None, 'legacy_guess') and value <= Decimal('10')):
        distance = last * value / Decimal('100')
    else:
        distance = value
    return 'progress' if advance >= distance else None


def _expected_plan_weighted(data, entry_basis, side, exits, funded_share):
    """Recompute a recorded plan result on its recorded accounting basis.
    PLANNED_PER_LEG_V1 rows recompute per filled leg (the governing
    calculator, identical to historical replay); older rows keep their
    recorded average-entry semantics, scaled only when they declare the
    planned basis. Returns None when unprovable."""
    from capitalguard.application.services.position_returns import position_result
    if isinstance(data, dict) and data.get('result_accounting') == 'PLANNED_PER_LEG_V1':
        from capitalguard.domain.entry_plan import plan_planned_return_pct
        fills = data.get('entry_fills')
        if not isinstance(fills, list) or not fills:
            return None
        try:
            parsed_fills = [(row[0], row[1]) for row in fills]
        except (IndexError, TypeError):
            return None
        return plan_planned_return_pct(
            parsed_fills, [(row['price'], row['pct']) for row in exits], str(side))
    result = position_result(entry_basis, side, exits)
    expected = result.get('weighted_price_return_pct')
    if expected is not None and isinstance(data, dict) and data.get('result_capital_basis') == 'PLANNED':
        if funded_share is None:
            return None
        expected = expected * funded_share / Decimal(100)
    return expected


_FENCE_NOT_CAPTURED = object()  # bind_live_plan_fence: read owner.live_fence() here (legacy inline callers)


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
        event = session.query(RecommendationEvent).filter(
            RecommendationEvent.recommendation_id == recommendation_id,
            RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT',
        ).order_by(RecommendationEvent.id.desc()).first()
        return f"event:{event.id}" if event else fallback

    @staticmethod
    def _notice_watermark(session, chat_id, recommendation_id, user_trade_id) -> int:
        """Highest private-notice delivery id saved for this audience at
        the original event: the event-order mark a recovered intent is
        judged by, since its own row id will be newer than later events."""
        query = session.query(func.max(PublicationDelivery.id)).filter(
            PublicationDelivery.operation == 'FOLLOWER_NOTICE')
        if type(chat_id) is int and chat_id > 0:
            query = query.filter(PublicationDelivery.telegram_channel_id == chat_id)
        if user_trade_id is not None:
            audience = PublicationDelivery.user_trade_id == user_trade_id
            if recommendation_id is not None:
                audience = audience & (
                    PublicationDelivery.recommendation_id == recommendation_id)
            # A legacy row saved before the linkage stamp carries the
            # trade only in its payload scope with the column still
            # NULL; it already existed at this event, so the watermark
            # must count it or it later looks newer than this event.
            legacy = (
                PublicationDelivery.user_trade_id.is_(None)
                & (PublicationDelivery.payload_json['supersede_scope']
                   .as_string() == f"trade:{user_trade_id}"))
            query = query.filter(audience | legacy)
        else:
            if recommendation_id is not None:
                query = query.filter(
                    PublicationDelivery.recommendation_id == recommendation_id)
            query = query.filter(PublicationDelivery.user_trade_id.is_(None))
        return query.scalar() or 0

    @staticmethod
    def _notice_event_at(session, model, event_id, event_obj=None) -> str:
        """ISO time the notice's financial event occurred: that
        event's own timestamp when it is known, else now (the notice
        is staged inside the event's transaction)."""
        stamp = getattr(event_obj, 'event_timestamp', None)
        if not isinstance(stamp, datetime) and type(event_id) is int:
            try:
                with session.begin_nested():
                    stamp = session.query(model.event_timestamp).filter(
                        model.id == event_id).scalar()
            except Exception as exc:
                logger.error("Notice event time lookup failed: error_type=%s",
                             type(exc).__name__)
                stamp = None
        if isinstance(stamp, datetime):
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.isoformat()
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _trade_notice_event_seq(session, trade_id, follower_event=None):
        """The financial event a trade private notice belongs to, as
        its ordering mark: the follower event written for this notice
        when there is one (compound partial+close in one transaction
        keep distinct marks), else the trade's latest financial event
        in this transaction. Intent rows never count."""
        event_id = getattr(follower_event, 'id', None)
        if type(event_id) is int:
            return event_id
        try:
            with session.begin_nested():
                session.flush()
                event_id = getattr(follower_event, 'id', None)
                if type(event_id) is int:
                    return event_id
                return session.query(func.max(UserTradeEvent.id)).filter(
                    UserTradeEvent.user_trade_id == trade_id,
                    UserTradeEvent.event_type != 'PRIVATE_NOTICE_INTENT',
                ).scalar()
        except Exception as exc:
            logger.error("Trade notice event mark failed: error_type=%s",
                         type(exc).__name__)
            return None

    @staticmethod
    def _analyst_notice_event_seq(session, rec_id, event_key=None):
        """The recommendation financial event an analyst private
        notice belongs to: the event named by its key, else the
        latest financial event in this transaction."""
        if isinstance(event_key, str) and event_key.startswith('event:'):
            try:
                return int(event_key.split(':', 1)[1])
            except ValueError as exc:
                _log_swallowed(logger, 'lifecycle_service:analyst_event_key_parse',
                               exc, level=logging.DEBUG)
        try:
            with session.begin_nested():
                session.flush()
                return session.query(func.max(RecommendationEvent.id)).filter(
                    RecommendationEvent.recommendation_id == rec_id,
                    RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT',
                ).scalar()
        except Exception as exc:
            logger.error("Analyst notice event mark failed: error_type=%s",
                         type(exc).__name__)
            return None

    # --- Internal Core Methods ---
    @staticmethod
    def _stop_snapshot(session: Any, obj: Any):
        """[(item_type, id, stop), ...] read BEFORE commit: the edited item plus every tracked follower whose stop was
        mirrored in this same commit scope (recorded by _sync_tracked_trades_from_recommendation). After commit the
        instances are expired, and a failing refresh or reload must not be able to lose what was just committed."""
        entries = []
        info0 = getattr(session, "info", None)
        mode = info0.pop("cg_stop_mode", None) if isinstance(info0, dict) else None
        try:
            item_type = "recommendation" if isinstance(obj, Recommendation) else "user_trade" if isinstance(obj, UserTrade) else None
            if item_type is not None:
                entries.append((item_type, getattr(obj, "id", None), getattr(obj, "stop_loss", None), mode))
        except Exception as _e:
            logger.error("Stop snapshot before commit failed (%s)", type(_e).__name__)
        info = getattr(session, "info", None)
        if isinstance(info, dict):
            latest = {}
            for ent in info.pop("cg_follower_stops", []):
                latest[(ent[0], ent[1])] = ent if len(ent) > 3 else (*ent, mode)  # a retried edit in the same session: the last one wins
            entries.extend(latest.values())
        return entries or None

    async def _refresh_alert_index_after_commit(self, snapshot: Any) -> None:
        for entry in (snapshot or []):
            try:
                self.alert_service.apply_committed_stop(*entry)
            except Exception as _e:
                logger.error("Stop patch after commit failed (%s)", type(_e).__name__)
            try:
                # reconcile_stop_from_db is a synchronous DB read (up to
                # three rounds): never run it on the caller's event loop
                # (alert loop on tick writes, main loop on edits).
                verdict = await asyncio.to_thread(
                    self.alert_service.reconcile_stop_from_db, entry[0], entry[1])
                if verdict in ("read_failed", "unsettled"):
                    logger.error("Stop reconcile after commit: %s; relying on the scheduled rebuild.", verdict)
            except Exception as _e:
                logger.error("Stop reconcile after commit failed (%s)", type(_e).__name__)
        try:
            self.alert_service.schedule_rebuild_index()
        except Exception as _e:
            logger.error("Index rebuild scheduling failed after commit (%s)", type(_e).__name__)

    def _defer_tick_commit(self, session: Session, obj: Any) -> bool:
        """True when the alert service fences this tick and defers an
        early notice commit to the result transaction (phase 2)."""
        defer = getattr(self.alert_service, "defer_tick_commit", None)
        return bool(callable(defer) and defer(session, obj))

    def _stage_tick_result_rows(self, session: Session, obj: Any) -> None:
        """Architecture phase 2: stage one actual result row per new
        financial event in THIS transaction, so each row commits or
        rolls back with the event it names and no tick's transitions
        are merged into a receipt.  No-op outside an evaluation tick
        or when checkpointing is not wired (alert service decides);
        a staging failure raises into the transaction so the tick
        stays unevaluated and resync replays it."""
        verify = getattr(self.alert_service, "verify_tick_generation",
                         None)
        stage = getattr(self.alert_service, "stage_tick_results", None)
        if not callable(verify) or not callable(stage):
            return  # checkpointing not wired into this alert service
        # Fencing first (blueprint 3.3): verify this worker's
        # generation under the checkpoint row lock in THIS
        # transaction, before flushing the financial events, so a
        # stale worker's transaction is rejected whole and the lock
        # serializes any ownership transfer against this commit.
        # None means not wired / not this tick: stage nothing and
        # leave the commit exactly as it was before phase 2.
        if verify(session, obj) is None:
            info = getattr(session, "info", None)
            if isinstance(info, dict):
                info.pop("cg_tick_events", None)
            return
        info = getattr(session, "info", None)
        captured = []
        if isinstance(info, dict):
            captured = info.pop("cg_tick_events", [])
        seen = {id(o) for o in captured}
        new_events = captured + [
            o for o in list(getattr(session, "new", ()))
            if isinstance(o, _TICK_EVENT_TYPES)
            and getattr(o, "event_type", None) != 'PRIVATE_NOTICE_INTENT'
            and id(o) not in seen]
        if not new_events:
            return
        session.flush()  # assign event ids inside this transaction
        status = getattr(obj, "status", None)
        status = getattr(status, "value", status)
        transitions = []
        for event in new_events:
            if isinstance(event, _TICK_EVENT_TYPES[0]):
                subject_type, subject_id = (
                    "recommendation", event.recommendation_id)
            else:
                subject_type, subject_id = "user_trade", event.user_trade_id
            transitions.append({
                "transition_key": f"{subject_type}_event:{event.id}",
                "subject_type": subject_type,
                "subject_id": subject_id,
                "event_id": event.id,
                "action": str(event.event_type),
                # Only the committed object's own status is known
                # here; another subject's transition in the same
                # transaction carries no invented status.
                "result_status": (str(status) if status is not None
                                  and subject_id == getattr(obj, "id", None)
                                  else None),
                "payload": getattr(event, "event_data", None) or {},
            })
        stage(session, obj, transitions)

    async def _commit_and_dispatch(self, session: Session, obj: Any, rebuild_alerts: bool = True,
                                   post_commit_notify_nonfatal: bool = False,
                                   card_update: bool = True) -> bool:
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
            # Event + private-notice rows commit atomically: a crash after
            # this commit cannot lose the notice, a rollback leaves none.
            self._stage_durable_notices(session)
            self._stage_tick_result_rows(session, obj)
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
                await self._refresh_alert_index_after_commit(snapshot)

            if card_update and isinstance(obj, Recommendation):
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

        # Only direct rendering consumes this transient quote. The durable
        # outbox reloads the entity, so waiting here cannot improve its card.
        if not getattr(rec_entity, "live_price", None) and self.alert_service:
            try:
                lp = await self.alert_service.price_service.get_cached_price(rec_entity.asset.value, rec_entity.market)
                if lp:
                    rec_entity.live_price = lp
            except Exception as _exc:
                _log_swallowed(logger, "lifecycle_service:173", _exc, level=logging.WARNING)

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
        *, measure_pickup: bool = False, show_ref: bool = False, defer_commit: bool = False,
        notice_kind: Optional[str] = None, edits: Optional[list] = None,
    ):
        """Queue public-safe copy without adding references. The event may own the commit.

        `show_ref` is retained for older callers and never exposes public/internal record IDs.
        """
        msgs = self.repo.get_published_messages(db_session, rec_id)
        if self.outbox_service:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]
            event_key = self._event_key(db_session, rec_id, fallback=f"text:{digest}")
            # A removed mapping must be a named blocked notice, not a silent drop.
            # A confirmed CREATE identifies the destination but cannot authorize a send by itself.
            prior_channels = db_session.query(PublicationDelivery.telegram_channel_id).filter_by(
                recommendation_id=rec_id, operation=PublicationDeliveryOperation.CREATE.value,
                status=PublicationDeliveryStatus.SENT.value,
            ).all()
            channels = {m.telegram_channel_id for m in msgs} | {channel_id for channel_id, in prior_channels}
            # When this event occurred, stamped on every copy of the
            # notice: edit grouping and legacy-row judging use the
            # occurrence, never a later recovery/enqueue time.
            notice_seq = self._analyst_notice_event_seq(
                db_session, rec_id, event_key)
            notice_event_at = self._notice_event_at(
                db_session, RecommendationEvent, notice_seq)
            payload = {"text": text, "notice_event_at": notice_event_at}
            if notice_kind:
                payload["notice_kind"] = notice_kind
            if edits:
                payload["edits"] = edits
            # Channel and analyst-private staging are isolated by
            # SEPARATE savepoints: neither enqueue failure may roll back
            # the financial event staged in this transaction, nor the
            # other notice staged beside it.
            def _nested():
                return (db_session.begin_nested()
                        if hasattr(db_session, 'begin_nested') else _nullcontext())

            try:
                with _nested():
                    self.outbox_service.enqueue_operation(
                        db_session,
                        rec_id,
                        sorted(channels),
                        operation,
                        event_key,
                        payload=payload,
                        **({'measure_pickup': True} if measure_pickup else {}),
                    )
            except Exception as exc:
                logger.error("Channel notice staging failed, event kept: "
                             "recommendation_id=%s error_type=%s", rec_id, type(exc).__name__)
            # The analyst hears their recommendation's whole cycle privately
            # through the same durable box (one notice per event/destination;
            # a compound event supersedes its unpublished predecessors, and
            # analyst edits group in the same 60-second window).
            try:
                with _nested():
                    analyst_chat = (db_session.query(User.telegram_user_id)
                                    .join(Recommendation, Recommendation.analyst_id == User.id)
                                    .filter(Recommendation.id == rec_id).scalar())
            except Exception as exc:
                _log_swallowed(logger, "lifecycle_service:analyst_notice_lookup", exc, level=logging.WARNING)
                analyst_chat = None
            if type(analyst_chat) is int and analyst_chat > 0:
                body = text.split(' ', 1)[1] if ' ' in text else text
                analyst_text = f"📩 توصيتك {body}"
                analyst_scope = (f"analyst-edit:{rec_id}" if notice_kind == 'analyst_edit'
                                 else f"analyst:{rec_id}")
                analyst_seq = notice_seq
                analyst_payload = {"text": analyst_text,
                                   "supersede_scope": analyst_scope,
                                   "notice_event_at": notice_event_at}
                if type(analyst_seq) is int:
                    analyst_payload["notice_event_seq"] = analyst_seq
                if notice_kind:
                    analyst_payload["notice_kind"] = notice_kind
                if edits:
                    analyst_payload["edits"] = edits
                try:
                    with _nested():
                        self.outbox_service.enqueue_operation(
                            db_session, rec_id, [analyst_chat], 'FOLLOWER_NOTICE',
                            f"analyst:{event_key}", payload=analyst_payload)
                except Exception as exc:
                    # The private insert alone failed: the channel row
                    # above stays, and a durable intent commits with
                    # this event so a restarted worker enqueues the
                    # private notice under its own event key.
                    logger.error("Analyst private notice staging failed, durable intent kept: "
                                 "recommendation_id=%s error_type=%s",
                                 rec_id, type(exc).__name__)
                    self._store_analyst_notice_intent(
                        db_session, rec_id, analyst_chat, analyst_text,
                        f"analyst:{event_key}", analyst_scope,
                        notice_kind=notice_kind, edits=edits,
                        notice_event_seq=analyst_seq,
                        notice_event_at=notice_event_at)
            if not defer_commit:
                # Architecture phase 2 fencing: inside a wired tick
                # this commit must not land the financial event
                # before the generation check in the result
                # transaction; defer to _commit_and_dispatch (the
                # fence is verified here under the row lock, stale
                # raises and rejects the whole transaction).
                # Only fetch the recommendation when a deferral
                # check can actually run: outside a wired tick the
                # commit is exactly as before phase 2, and a
                # session without .get (stub) must not break it.
                deferred = False
                if callable(getattr(self.alert_service,
                                    "defer_tick_commit", None)):
                    get = getattr(db_session, "get", None)
                    rec_obj = (get(Recommendation, rec_id)
                               if callable(get) else None)
                    deferred = bool(
                        rec_obj is not None
                        and self._defer_tick_commit(db_session, rec_obj))
                if not deferred:
                    db_session.commit()
            return
        
        if msgs:
            # Do not bypass a durable claim when the outbox is missing; the event is independent.
            logger.error("LIVE_LIFECYCLE_REPLY_OUTBOX_UNAVAILABLE recommendation_id=%s", rec_id)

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
        trader_code = qualified_owner_code(getattr(trader, "user_code", None), "USR")
        display_ref = (
            scoped_display_ref(trader_code, "T", trade.trader_sequence)
            or qualified_display_ref(trade.public_ref)
        )
        source = None
        if trade.source_recommendation_id:
            source = self.repo.get(session, trade.source_recommendation_id)
        source_ref = None
        analyst_code = None
        channel_code = None
        if source:
            source_ref = qualified_display_ref(source.public_ref)
            analyst_code = qualified_owner_code(getattr(getattr(source, "analyst", None), "analyst_code", None), "AN")
            # Channel has no `catalog` relationship: read the catalog row by the channel's Telegram id (None when there is none).
            source_tg_id = getattr(getattr(source, "channel", None), "telegram_channel_id", None)
            if source_tg_id is not None:
                from capitalguard.infrastructure.db.models import ChannelCatalog
                channel_code = session.query(ChannelCatalog.channel_code).filter(ChannelCatalog.telegram_channel_id == source_tg_id).scalar()
        if not channel_code:
            watched_channel = getattr(trade, "watched_channel", None)
            channel_code = getattr(getattr(watched_channel, "catalog", None), "channel_code", None)
        return {
            "trade_ref": display_ref_or_unavailable(display_ref),
            "trade_public_ref": qualified_display_ref(trade.public_ref),
            "source_ref": source_ref,
            "analyst_code": analyst_code,
            "channel_code": qualified_owner_code(channel_code, "CH"),
            "source_type": trade.source_type or ("TRACKED_RECOMMENDATION" if source else "DIRECT_INPUT"),
        }

    def _trade_notice_text(self, session, trade, title, detail, mode):
        identity = self._trade_identity_context(session, trade)
        source_line = "📝 سجل المتداول"
        if identity["source_type"] == "TRACKED_RECOMMENDATION":
            source_line = f"📡 إشارة متابَعة · {identity['analyst_code'] or 'المحلل غير متاح'} · {identity['channel_code'] or 'القناة غير متاحة'}"
        public_part = (
            f" · {identity['trade_public_ref']}"
            if identity["trade_public_ref"] and identity["trade_public_ref"] != identity["trade_ref"] else ""
        )
        return (
            f"{title}\n"
            f"🆔 مرجع الصفقة: <code>{identity['trade_ref']}</code>{public_part}\n"
            f"{source_line}\n"
            + (f"🔗 مرجع التوصية المصدر: <code>{identity['source_ref']}</code>\n" if identity["source_ref"] else "")
            + f"⚙️ الوضع: <b>{arabic_mode_label(mode)}</b>\n"
            f"{detail}"
        )

    def _enqueue_trade_notice(self, session, trade, title, detail, mode, event_key=None,
                              follower_event=None, notice_event_seq=None):
        """Insert the durable private-notice row in the caller's current
        transaction (no commit): the event and its notice commit or roll
        back together. Returns True when a durable row was staged; False
        when no outbox/recipient exists (direct-send fallback stays)."""
        if getattr(self, 'outbox_service', None) is None:
            return False
        user = UserRepository(session).find_by_id(trade.user_id)
        chat_id = getattr(user, 'telegram_user_id', None)
        if type(chat_id) is not int or chat_id <= 0:
            return False
        try:
            text = self._trade_notice_text(session, trade, title, detail, mode)
        except Exception as exc:
            # Identity decoration must not lose the financial notice or
            # the event: the title/detail are the notice's substance.
            logger.error("Trade notice identity failed, plain notice staged: error_type=%s",
                         type(exc).__name__)
            raise _NoticeIdentityFailed from exc
        key = event_key or (
            f"trade-event:{trade.id}:"
            f"{hashlib.sha256((title + detail).encode('utf-8')).hexdigest()[:24]}")
        seq = notice_event_seq
        if type(seq) is not int:
            seq = self._trade_notice_event_seq(session, trade.id, follower_event)
        payload = {'supersede_scope': f"trade:{trade.id}",
                   'notice_event_at': self._notice_event_at(
                       session, UserTradeEvent, seq, follower_event)}
        if type(seq) is int:
            payload['notice_event_seq'] = seq
        self.outbox_service.enqueue_private_notice(
            session, recipient_chat_id=chat_id, text=text,
            event_key=key,
            recommendation_id=trade.source_recommendation_id,
            user_trade_id=trade.id,
            payload=payload)
        return True

    def _stage_trade_notice(self, session, trade, title, detail, mode="AUTO",
                            event_key=None, follower_event=None):
        """Queue a private notice to be inserted durably inside the same
        transaction that commits its event (see _commit_and_dispatch)."""
        info = getattr(session, "info", None)
        if isinstance(info, dict):
            info.setdefault(FOLLOWER_NOTICES_KEY, []).append(
                (trade, title, detail, mode, follower_event, event_key))
            return True
        return False

    def _store_notice_intent(self, session, trade, title, detail, mode,
                             event_key, follower_event,
                             notice_event_seq=None) -> bool:
        """Persist the send intent inside the event transaction when the
        notice row itself could not be inserted. The intent is a
        dedicated PRIVATE_NOTICE_INTENT event row in the same
        transaction, so it commits or rolls back atomically with the
        financial event: a crash after commit cannot lose it, and the
        outbox sweep enqueues it under its own event key
        (recover_private_notice_intents). No new delivery insert is
        attempted here, so the failure that blocked staging cannot block
        the intent."""
        key = event_key or (
            f"follower-event:{follower_event.id}" if getattr(follower_event, 'id', None)
            else f"trade-event:{trade.id}:"
                 f"{hashlib.sha256((title + detail).encode('utf-8')).hexdigest()[:24]}")
        chat_id = None
        try:
            with session.begin_nested():
                user = UserRepository(session).find_by_id(trade.user_id)
                candidate = getattr(user, 'telegram_user_id', None)
                if type(candidate) is int and candidate > 0:
                    chat_id = candidate
        except Exception as exc:
            logger.error("Notice intent recipient lookup failed: error_type=%s",
                         type(exc).__name__)
        watermark = 0
        try:
            with session.begin_nested():
                watermark = self._notice_watermark(
                    session, chat_id, trade.source_recommendation_id, trade.id)
        except Exception as exc:
            logger.error("Notice intent watermark failed: error_type=%s",
                         type(exc).__name__)
        intent = {'state': 'pending', 'title': title, 'detail': detail,
                  'mode': mode, 'event_key': key, 'recipient_chat_id': chat_id,
                  'recommendation_id': trade.source_recommendation_id,
                  'user_trade_id': trade.id,
                  'supersede_scope': f"trade:{trade.id}",
                  'notice_event_watermark': watermark,
                  'notice_event_seq': (notice_event_seq
                                       if type(notice_event_seq) is int
                                       else getattr(follower_event, 'id', None)),
                  'notice_event_at': self._notice_event_at(
                      session, UserTradeEvent,
                      notice_event_seq if type(notice_event_seq) is int
                      else getattr(follower_event, 'id', None),
                      follower_event),
                  'follower_event_id': getattr(follower_event, 'id', None)}
        try:
            with session.begin_nested():
                session.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type='PRIVATE_NOTICE_INTENT',
                    event_data={'private_notice_intent': intent}))
                session.flush()
            return True
        except Exception as exc:
            logger.error("Notice intent storage failed: error_type=%s",
                         type(exc).__name__)
            return False

    def _store_analyst_notice_intent(self, session, rec_id, chat_id, text,
                                     event_key, scope, notice_kind=None,
                                     edits=None, notice_event_seq=None,
                                     notice_event_at=None) -> bool:
        """Persist the analyst private-notice send intent inside the
        event transaction when its delivery insert failed. The intent
        merges into the latest RecommendationEvent's event_data (the
        financial event it belongs to), so it commits or rolls back
        atomically with that event without becoming a lifecycle event
        of its own; only when that event already carries a pending
        intent (or none exists) does it take a dedicated
        PRIVATE_NOTICE_INTENT row. The outbox sweep enqueues it under
        its own event key (recover_private_notice_intents), judged by
        its financial event, not by delivery row id."""
        watermark = 0
        try:
            with session.begin_nested():
                watermark = self._notice_watermark(session, chat_id, rec_id, None)
        except Exception as exc:
            logger.error("Analyst notice intent watermark failed: error_type=%s",
                         type(exc).__name__)
        intent = {'state': 'pending', 'title': text, 'detail': '',
                  'event_key': event_key, 'recipient_chat_id': chat_id,
                  'recommendation_id': rec_id, 'user_trade_id': None,
                  'supersede_scope': scope,
                  'notice_event_watermark': watermark,
                  'notice_event_seq': notice_event_seq,
                  'notice_event_at': (notice_event_at or self._notice_event_at(
                      session, RecommendationEvent, notice_event_seq))}
        if notice_kind:
            intent['notice_kind'] = notice_kind
        if edits:
            intent['edits'] = edits
        try:
            with session.begin_nested():
                latest = session.query(RecommendationEvent).filter(
                    RecommendationEvent.recommendation_id == rec_id,
                    RecommendationEvent.event_type != 'PRIVATE_NOTICE_INTENT',
                ).order_by(RecommendationEvent.id.desc()).first()
                carried = ((latest.event_data or {}).get('private_notice_intent')
                           if latest is not None else None)
                if latest is not None and not (
                        isinstance(carried, dict) and carried.get('state') == 'pending'):
                    latest.event_data = {**(latest.event_data or {}),
                                         'private_notice_intent': intent}
                else:
                    session.add(RecommendationEvent(
                        recommendation_id=rec_id,
                        event_type='PRIVATE_NOTICE_INTENT',
                        event_data={'private_notice_intent': intent}))
                session.flush()
            return True
        except Exception as exc:
            logger.error("Analyst notice intent storage failed: error_type=%s",
                         type(exc).__name__)
            return False

    def _stage_durable_notices(self, session):
        """Insert every queued private notice into the current transaction
        before its commit. A notice whose insert fails (staging failure
        isolated by savepoint) leaves a durable send intent in the same
        transaction instead of only an in-memory fallback; a notice with
        no outbox/recipient route at all keeps the post-commit direct
        fallback. It never rolls back the financial event, and a
        rolled-back event leaves no orphan notice or intent because both
        share the transaction."""
        info = getattr(session, "info", None)
        if not isinstance(info, dict) or not info.get(FOLLOWER_NOTICES_KEY):
            return
        remaining = []
        for notice in info.pop(FOLLOWER_NOTICES_KEY, []):
            trade, title, detail, mode = notice[:4]
            follower_event = notice[4] if len(notice) > 4 else None
            event_key = notice[5] if len(notice) > 5 else None
            if event_key is None and getattr(follower_event, 'id', None):
                event_key = f"follower-event:{follower_event.id}"
            if event_key is None and follower_event is not None:
                # The follower event row must exist to name the notice;
                # flushing it here keeps both in the one transaction.
                try:
                    session.flush()
                except Exception as exc:
                    _log_swallowed(logger, "lifecycle_service:follower_event_flush",
                                   exc, level=logging.WARNING)
                if getattr(follower_event, 'id', None):
                    event_key = f"follower-event:{follower_event.id}"
            # The financial-event mark is taken before staging is
            # attempted, so the saved notice and (on failure) its
            # durable intent carry the same event order.
            notice_event_seq = self._trade_notice_event_seq(
                session, trade.id, follower_event)
            staged = False
            staging_failed = False
            try:
                with session.begin_nested():
                    staged = self._enqueue_trade_notice(
                        session, trade, title, detail, mode, event_key,
                        follower_event=follower_event,
                        notice_event_seq=notice_event_seq)
            except _NoticeIdentityFailed:
                # Identity lookup poisoned its savepoint; stage the plain
                # substance in a fresh savepoint so the notice survives.
                try:
                    with session.begin_nested():
                        user = UserRepository(session).find_by_id(trade.user_id)
                        chat_id = getattr(user, 'telegram_user_id', None)
                        if self.outbox_service is not None and type(chat_id) is int and chat_id > 0:
                            key = event_key or (
                                f"trade-event:{trade.id}:"
                                f"{hashlib.sha256((title + detail).encode('utf-8')).hexdigest()[:24]}")
                            plain_payload = {'supersede_scope': f"trade:{trade.id}"}
                            if type(notice_event_seq) is int:
                                plain_payload['notice_event_seq'] = notice_event_seq
                            self.outbox_service.enqueue_private_notice(
                                session, recipient_chat_id=chat_id,
                                text=f"{title}\n{detail}",
                                event_key=key,
                                recommendation_id=trade.source_recommendation_id,
                                user_trade_id=trade.id,
                                payload=plain_payload)
                            staged = True
                except Exception as exc:
                    staging_failed = True
                    logger.error("Plain trade notice staging failed: error_type=%s",
                                 type(exc).__name__)
            except Exception as exc:
                staging_failed = True
                logger.error("Trade notice staging failed, durable intent kept: error_type=%s",
                             type(exc).__name__)
            if not staged:
                # Insert failure: durable intent in this transaction; the
                # in-memory entry remains only as a prompt to attempt
                # recovery right after commit, never as the sole record.
                intent_stored = staging_failed and self._store_notice_intent(
                    session, trade, title, detail, mode, event_key, follower_event,
                    notice_event_seq=notice_event_seq)
                remaining.append((*notice[:4], follower_event, event_key,
                                  intent_stored) if len(notice) <= 6 else notice)
        if remaining:
            info[FOLLOWER_NOTICES_KEY] = remaining

    async def _notify_trade_event(
        self,
        session: Session,
        trade: UserTrade,
        title: str,
        detail: str,
        mode: str = "AUTO",
        *,
        event_key: Optional[str] = None,
        commit_durable: bool = True,
        follower_event=None,
    ):
        # Non-fatal by contract: a failure here must not surface as an
        # operation failure to a user whose change already committed.
        # Durable path: the notice row is inserted and committed here only
        # for callers that did not stage it inside the event transaction.
        try:
            try:
                staged = self._enqueue_trade_notice(
                    session, trade, title, detail, mode, event_key,
                    follower_event=follower_event)
            except _NoticeIdentityFailed:
                staged = False
                text = f"{title}\n{detail}"
                await self._notify_user_trade_update(trade.user_id, text, session=session)
                return
            if staged:
                if commit_durable:
                    # Same fencing deferral as notify_reply: a wired
                    # tick's trade event commits with its result row
                    # in the lifecycle transaction, never before the
                    # generation check.
                    deferred = self._defer_tick_commit(session, trade)
                    if not deferred:
                        session.commit()
                return
            text = self._trade_notice_text(session, trade, title, detail, mode)
            await self._notify_user_trade_update(trade.user_id, text, session=session)
        except Exception as e:
            logger.error("Trade event notification failed (non-fatal): error_type=%s", type(e).__name__)
            try:
                session.rollback()
            except Exception:
                logger.error("Session rollback after notification failure also failed")

    @staticmethod
    def _native_follower_remaining(trade):
        stored = _to_decimal(trade.open_size_percent)
        exits = exits_from_events(trade.events, None, None)[:-1]
        if not exits:
            if stored != Decimal(100):
                raise _NativeFollowerResultOutOfRange('non-full open amount has no committed exits ledger')
            return stored
        prior = position_result(trade.entry, trade.side, exits)
        # Stored-scale transition, stepwise: two written 33.333% exits
        # store 33.34% (100 -> 66.67 -> 33.34), never the raw ledger
        # remainder quantized once (33.33%). The writer subtracts the
        # next written share from this stored remainder, exactly as the
        # recommendation writer does.
        stepwise = stored_open_after_shares(
            Decimal(100), [row.get('pct') for row in exits])
        if exits_ledger_open_pct(prior) is None or stepwise is None or stepwise != stored:
            raise _NativeFollowerResultOutOfRange('open amount does not match the committed exits ledger')
        return stepwise

    @staticmethod
    def _stuck_final_evidence(targets, events, open_size):
        """Stored hit evidence for a stuck final target, or None.

        Returns (index, price) when the final target is already recorded,
        the stored open size is 0.00 and no final close exists. The price
        is the recorded hit price, else the written final level, else
        None (unproven — never invented, never a later callback price).
        """
        targets = targets or []
        if not targets or _to_decimal(open_size) != 0:
            return None
        index = len(targets)
        recorded = next((e for e in (events or [])
                         if e.event_type == f'TP{index}_HIT'), None)
        if recorded is None or any(e.event_type == 'FINAL_CLOSE'
                                   for e in (events or [])):
            return None
        data = recorded.event_data if isinstance(recorded.event_data, dict) else {}
        recorded_price = _to_decimal(data.get('price'))
        final = targets[index - 1]
        written_price = _to_decimal(final.get('price')) if isinstance(final, dict) else Decimal(0)
        price = recorded_price if recorded_price > 0 else written_price
        return index, (price if price.is_finite() and price > 0 else None)

    @staticmethod
    def _stuck_settlement_ledger(targets, events, index, settle_price,
                                 *, partial_event_types=('PARTIAL',),
                                 prior_target_hits=False,
                                 recorded_amount_first=False,
                                 revision=None, native_mode=None):
        """The ONE settlement exits ledger for a stuck final target.

        Every writer that settles the same stored state — native
        recovery, the repeat target callback, the follower sync and
        the personal-trade callback — builds its ledger here, from
        the recorded evidence, so the same row always produces the
        same record. Precedence for the final allocation:

        1. the written final share, when stated (a recorded partial
           of that share at the settle price is counted once, never
           appended again);
        2. a recorded partial at the settle price, when the written
           share is unstated (raw [null] slot): that documented exit
           IS the final allocation — the arithmetic remainder
           (100 - 99.999 = 0.001) is never appended without evidence;
        3. the recorded final-target amount.

        There is no arithmetic-remainder fallback: a hit price alone
        never proves a share, and a documented 99.999% exit at another
        price never proves a 0.001% exit at the settle price. With no
        evidenced final allocation the ledger is unproven — the
        native recommendation writers save the explicit unproven
        state and write no FINAL_CLOSE, while the follower/personal
        writers keep their accepted close with the result
        unavailable (no share, no weighted return recorded); the
        personal recorded amount also outranks the written share
        (recorded_amount_first=True), as it always has.

        Precedence only selects the candidate: every share source
        must then agree with it, or the ledger is conflicting and
        unproven — no source is silently preferred over another.
        The written share, a documented partial at the settle price
        and the recorded hit amount are the same allocation, so a
        written or documented 99.999% beside a hit amount of 1% is a
        conflict, never a proven 99.999%. The stored-scale amounts
        (lifecycle / scalar partial) must be exactly what the
        partial writer records, min(share, stored open before it),
        dust step included, in the final hit and in every recorded
        exit row alike. A conflicting ledger carries no exits at
        all, so no writer can stamp a weighted return from it.
        Absent is not invalid: a present negative/unparseable share
        is conflict, never skipped. A partial tied to the final hit
        is linked to that hit before any comparison or summation and
        counted once at the final share on its writer's scale, so a
        0.001% partial beside a 99.999% hit never manufactures
        completeness and a stored 33.33% dust amount is recognised
        as the writer amount for its 33.333% target. A partial is
        evidence for this hit only when its linkage is proved: a
        native partial must carry the current acceptance revision
        (``revision``/``native_mode`` from the native writers), a
        stated revision never differs from the hit's, and a partial
        sharing the hit's sequence is that hit's own allocation —
        at another price it is conflicting evidence, never an
        independent exit completing 100%. A partial counted as the
        final allocation must prove its linkage outright: native
        type, current revision, and a sequence stated on both the
        partial and the hit and equal — no type, no revision, or
        no sequence on either side is unproven, with no close and
        no return; the fully documented partial remains. The
        sequence must be valid on both sides (the non-negative
        integer the writer records: empty/blank, negative or
        textual restatements never match), and a partial declaring
        another target staged as this hit's allocation, identity
        fields disagreeing within a row, or a hit declaring
        another target is a target-identity conflict, likewise
        unproven; a prior target's own partial before the hit at
        its own price remains an independent exit. Every stated
        target identity (target_index, target, plan_effect.target)
        on the hit, a prior hit, or a partial must be the integer
        target it names: true, 1.0 or "1" never equals target 1.

        Returns exits (recorded partials in order, final exit appended
        only when not already recorded), final_share, append_pct (the
        share a close_fields-style writer still has to append: 0 when
        the final exit is already in the ledger), reason and proven.
        Proven means an evidenced final share and a coherent exits
        ledger accounting for the whole position (within the stored
        dust tolerance): every row priced with a positive share, no
        over-allocation, no missing allocation invented to reach
        100%.
        """
        # Absent is not invalid: a share field that is present but
        # negative, over 100, zero where a share is stated, or
        # unparseable is conflicting evidence, never silently skipped
        # in favour of another source. Each quantity is compared on
        # its writer's scale: original/amount/remaining/declared are
        # the written share; lifecycle/scalar-partial are the partial
        # writer's stored-scale amount, min(share, stored open
        # before it), dust step included (33.33 recorded for a
        # written 33.333% final target after a 66.667% exit).
        def _share(value):
            """None absent, False present-but-invalid, else Decimal."""
            if value is None:
                return None
            if isinstance(value, bool):
                return False
            try:
                parsed = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                return False
            return parsed if parsed.is_finite() else False

        def _fields(data):
            commit = data.get('scalar_target_commit')
            return {
                'amount': data.get('amount'),
                'original': data.get('original_close_percent'),
                'remaining': data.get('remaining_close_percent'),
                'close_share': data.get('close_share'),
                'close_percent': data.get('close_percent'),
                'lifecycle': data.get('lifecycle_close_percent'),
                'notice': data.get('notice_remaining_pct'),
                'remaining_open': data.get(
                    'remaining_open_size_percent'),
                'declared': (commit.get('declared_close_percent')
                             if isinstance(commit, dict) else None),
                'partial': (commit.get('partial_close_percent')
                            if isinstance(commit, dict) else None),
            }

        _ORIGINAL_KEYS = ('amount', 'original', 'remaining',
                          'close_share', 'close_percent', 'declared')
        _WRITER_KEYS = ('lifecycle', 'partial')
        _NOTICE_KEYS = ('notice', 'remaining_open')

        def _target_identities(data):
            """Every target identity a row states, in stated order."""
            values = [data.get('target_index'), data.get('target')]
            effect = data.get('plan_effect')
            if isinstance(effect, dict):
                values.append(effect.get('target'))
            return [value for value in values if value is not None]

        hit_rows = []
        malformed_hit = False
        hit_linkage = []
        other_hit_identities = []
        exit_rows = []
        recorded_amount = Decimal(0)
        for event in sorted(events or [], key=lambda e: e.id or 0):
            data = event.event_data if isinstance(
                getattr(event, 'event_data', None), dict) else {}
            if event.event_type == f'TP{index}_HIT':
                # Every recorded hit is evidence, not only the last:
                # an earlier conflicting amount is never overwritten
                # by a later bare or agreeing hit.
                fields = _fields(data)
                hit_rows.append(fields)
                hit_linkage.append({
                    'mode': data.get('mode'),
                    'revision': data.get('revision'),
                    'sequence': data.get('sequence'),
                    'price': data.get('price'),
                    'contract_price': data.get('contract_price'),
                    'identities': _target_identities(data),
                })
                if recorded_amount <= 0:
                    for key in ('amount', 'original', 'declared',
                                'lifecycle', 'partial'):
                        value = _share(fields[key])
                        if isinstance(value, Decimal) and value > 0:
                            recorded_amount = value
                            break
            if _is_malformed_tp_hit(event.event_type):
                # A hit-like name no writer records (TP²_HIT, TP0_HIT,
                # TP01_HIT) beside a valid hit is conflicting evidence:
                # unproven, never skipped and never a crash.
                malformed_hit = True
            _hit_name_index = _tp_hit_index(event.event_type)
            if (_hit_name_index is not None
                    and _hit_name_index > len(targets or [])):
                # Canonical spelling, impossible index: no such
                # target exists in this settlement, so the hit is
                # conflicting evidence, never ignored.
                malformed_hit = True
            if _hit_name_index is not None and _hit_name_index != index:
                other_hit_identities.append((
                    _hit_name_index,
                    _target_identities(data)))
            is_partial = event.event_type in partial_event_types
            is_prior_hit = (
                prior_target_hits
                and _hit_name_index is not None
                and _hit_name_index != index)
            if is_partial or is_prior_hit:
                # Personal trades record each earlier target exit as
                # its TP hit amount (no separate partial event).
                identities = _target_identities(data)
                explicit_target = identities[0] if identities else None
                exit_rows.append({
                    'id': event.id or 0,
                    'type': event.event_type,
                    'mode': data.get('mode'),
                    'revision': data.get('revision'),
                    'sequence': data.get('sequence'),
                    'explicit_target': explicit_target,
                    'identities': identities,
                    'price': data.get('contract_price',
                                      data.get('price')),
                    'stated_price': data.get('price'),
                    'contract_price': data.get('contract_price'),
                    'fields': _fields(data),
                    'partial': is_partial,
                })
        targets = targets or []
        final = targets[index - 1] if 0 < index <= len(targets) else None
        written_raw = (final.get('close_percent')
                       if isinstance(final, dict) else None)
        written = _share(written_raw)
        written_share = (written if isinstance(written, Decimal)
                         and 0 < written <= 100 else Decimal(0))
        conflict = malformed_hit or (
            written_raw is not None and written_share == 0)
        settle = _to_decimal(settle_price)
        hit_ids = [event.id or 0 for event in (events or [])
                   if event.event_type == f'TP{index}_HIT']

        # Linkage before shares: a partial proves an allocation of
        # THIS position only when it belongs to the current
        # revision, and a partial sharing the final hit's sequence
        # is that hit's allocation, never an independent exit.
        def _valid_sequence(value):
            # A sequence proves linkage only as the venue sequence
            # the writer records: a non-negative integer. Empty or
            # blank text on both sides is absence, not a match, and
            # a negative or textual restatement is invalid on
            # either side, never a proved link.
            return type(value) is int and value >= 0

        def _same_sequence(left, right):
            return (_valid_sequence(left) and _valid_sequence(right)
                    and left == right)

        hit_revisions = {row['revision'] for row in hit_linkage
                         if row['revision'] is not None}
        hit_sequences = [row['sequence'] for row in hit_linkage
                         if _valid_sequence(row['sequence'])]
        for row in hit_linkage:
            if (revision is not None and row['revision'] is not None
                    and row['revision'] != revision):
                conflict = True
            if (row['price'] is not None
                    and row['contract_price'] is not None
                    and _to_decimal(row['price'])
                    != _to_decimal(row['contract_price'])):
                conflict = True
            if native_mode is not None and any(
                    type(identity) is not int or identity != index
                    for identity in row['identities']):
                # The hit row itself declaring another target, or
                # a non-integer identity (true, "1", 1.0), contradicts
                # the hit identity it is recorded as.
                conflict = True
        if native_mode is not None:
            for hit_index, identities in other_hit_identities:
                if identities and (
                        not 1 <= hit_index <= max(len(targets), index)
                        or any(type(identity) is not int
                               or identity != hit_index
                               for identity in identities)):
                    # A prior hit row stating a non-integer or
                    # another target identity is conflicting
                    # evidence for the whole ledger, never skipped
                    # because the final hit itself is documented.
                    conflict = True
        for row in exit_rows:
            if not row['partial']:
                continue
            mode = row['mode']
            if (row['stated_price'] is not None
                    and row['contract_price'] is not None
                    and _to_decimal(row['stated_price'])
                    != _to_decimal(row['contract_price'])):
                conflict = True
            if (revision is not None and row['revision'] is not None
                    and row['revision'] != revision):
                # Foreign-revision allocation: never sole evidence
                # for the current hit, never a prior exit of the
                # current position.
                conflict = True
            if hit_revisions and row['revision'] is not None \
                    and row['revision'] not in hit_revisions:
                conflict = True
            if native_mode is not None and mode is None:
                # A partial with no recorded type at all proves no
                # allocation of this acceptance, prior or final:
                # absence of linkage is unproven, never a return.
                # A documented manual/auto partial keeps its type
                # and stays an independent exit below.
                conflict = True
            if native_mode is not None \
                    and isinstance(mode, str) \
                    and mode.startswith('NATIVE_'):
                if mode != native_mode or row['revision'] != revision:
                    # A native partial without the current revision
                    # proves no allocation of this acceptance.
                    conflict = True
            if native_mode is not None \
                    and row['explicit_target'] is not None \
                    and (type(row['explicit_target']) is not int
                         or not 1 <= row['explicit_target']
                         <= max(len(targets), index)):
                conflict = True
            if native_mode is not None and any(
                    type(identity) is not int
                    or not 1 <= identity <= max(len(targets), index)
                    or identity != row['identities'][0]
                    for identity in row['identities']):
                # Target identity fields disagreeing within the
                # partial row itself, stated in a non-integer
                # type (true, "1", 1.0), or naming no valid
                # target, prove no single allocation.
                conflict = True
            if any(_same_sequence(row['sequence'], sequence)
                   for sequence in hit_sequences) \
                    and _to_decimal(row['price']) != settle:
                # Same revision/sequence observation at another
                # price: contradictory evidence for the final hit,
                # not an independent exit completing the position.
                conflict = True
            if row['explicit_target'] == index \
                    and (row['sequence'] is not None
                         or hit_sequences) \
                    and not any(_same_sequence(row['sequence'], sequence)
                                for sequence in hit_sequences):
                # Naming this target without the hit's sequence
                # does not prove the partial is this hit's exit.
                if native_mode is not None \
                        and isinstance(mode, str) \
                        and mode.startswith('NATIVE_'):
                    conflict = True

        def _original_scale(fields):
            """The one original-scale share a row states, or None."""
            stated = None
            for key in _ORIGINAL_KEYS:
                value = _share(fields.get(key))
                if isinstance(value, Decimal) and value > 0:
                    if stated is None:
                        stated = value
            return stated

        for row in exit_rows:
            stated = _original_scale(row['fields'])
            if stated is not None:
                row['pct'] = stated
            else:
                lifecycle = _share(row['fields'].get('lifecycle'))
                partial = _share(row['fields'].get('partial'))
                row['pct'] = (lifecycle if isinstance(lifecycle, Decimal)
                              else partial if isinstance(partial, Decimal)
                              else Decimal(0))
            row['linked'] = False
            row['recorded_final'] = False

        already_recorded = False
        if recorded_amount_first and recorded_amount > 0:
            # The final TP row itself is not in exits (only prior
            # hits are), so its recorded amount appends exactly once.
            final_share = recorded_amount
        elif written_share > 0:
            final_share = written_share
        else:
            matching = next(
                (row['pct'] for row in reversed(exit_rows)
                 if _to_decimal(row['price']) == settle
                 and row['pct'] > 0), None)
            if matching is not None:
                final_share = matching
                already_recorded = True
            elif recorded_amount > 0:
                final_share = recorded_amount
            else:
                final_share = Decimal(0)

        # Link each partial to its hit before comparing or summing:
        # the partial the final-target writer stages after the hit
        # (or one explicitly naming this target) IS that hit's
        # allocation, counted once at the final share — a 0.001%
        # partial tied to a 99.999% hit is not an independent exit
        # manufacturing completeness, and its stored-scale 33.33%
        # dust amount is the writer amount for the same target, not
        # another share. A manual partial, or one recorded before
        # the hit at another price, stays an independent exit.
        linked_rows = []
        for position, row in enumerate(exit_rows):
            if not row['partial']:
                continue
            explicit = row['explicit_target'] == index
            after_hit = (bool(hit_ids) and row['id'] > min(hit_ids)
                         and row['type'] != 'MANUAL_PARTIAL_CLOSE'
                         and row['mode'] != 'MANUAL')
            if explicit and _to_decimal(row['price']) != settle:
                conflict = True
            if (row['explicit_target'] is not None and not explicit
                    and native_mode is not None
                    and (after_hit
                         or _to_decimal(row['price']) == settle)):
                # A partial declaring another target (TP1) staged
                # as this hit's (TP2) allocation contradicts the
                # hit identity: unproven, never this exit. A prior
                # target's own partial before the hit at its own
                # price stays an independent exit.
                conflict = True
            if final_share > 0 and _to_decimal(row['price']) == settle:
                stored_before = stored_open_after_shares(
                    Decimal(100),
                    [prior['pct'] for prior in exit_rows[:position]])
                lifecycle = _share(row['fields'].get('lifecycle'))
                writer_amount = (
                    min(final_share, stored_before)
                    if stored_before is not None else None)
                dust_writer_row = (
                    _original_scale(row['fields']) is None
                    and isinstance(lifecycle, Decimal)
                    and writer_amount is not None
                    and lifecycle == writer_amount
                    and lifecycle != final_share)
                if explicit or after_hit or dust_writer_row:
                    row['linked'] = True
                    linked_rows.append(row)
        if len(linked_rows) > 1:
            conflict = True
        for row in linked_rows:
            stated = _original_scale(row['fields'])
            if stated is not None and stated != final_share:
                conflict = True
            row['pct'] = final_share
            row['recorded_final'] = True
            already_recorded = True
        if not already_recorded and final_share > 0 \
                and not recorded_amount_first:
            for row in exit_rows:
                if (_to_decimal(row['price']) == settle
                        and row['pct'] == final_share
                        and _original_scale(row['fields']) == final_share):
                    row['recorded_final'] = True
                    already_recorded = True
                    break
        for row in exit_rows:
            # A partial counted as the final allocation — linked,
            # recorded-final, or the sole matching evidence for an
            # unstated share — must prove it is this hit's exit in
            # the native writers: the native type, the current
            # revision, and a sequence stated on BOTH sides and
            # equal, against a hit carrying that same type,
            # revision and sequence. A partial with no type or no
            # revision, or with no sequence on either side, has no
            # proved linkage: unproven, no close and no return.
            # The fully documented partial remains counted once.
            counted_final = row['partial'] and final_share > 0 and (
                row['linked'] or row['recorded_final']
                or (_to_decimal(row['price']) == settle
                    and row['pct'] == final_share
                    and row['explicit_target'] in (None, index)))
            if counted_final and native_mode is not None and (
                    row['mode'] != native_mode
                    or revision is None
                    or row['revision'] != revision
                    or not any(
                        hit['mode'] == native_mode
                        and hit['revision'] == revision
                        and _same_sequence(row['sequence'],
                                           hit['sequence'])
                        for hit in hit_linkage)):
                conflict = True

        # No silent precedence: every share source must agree with
        # the candidate on its own scale, and every recorded exit
        # row's own share fields must agree with each other.
        for position, row in enumerate(exit_rows):
            fields = row['fields']
            stated = _original_scale(fields)
            for key in _ORIGINAL_KEYS:
                value = _share(fields.get(key))
                if value is False or (isinstance(value, Decimal)
                                      and not 0 < value <= 100):
                    conflict = True
                elif isinstance(value, Decimal) and value != stated:
                    conflict = True
            stored_before = stored_open_after_shares(
                Decimal(100),
                [prior['pct'] for prior in exit_rows[:position]])
            for key in _WRITER_KEYS:
                value = _share(fields.get(key))
                if value is False or (isinstance(value, Decimal)
                                      and not 0 < value <= 100):
                    conflict = True
                elif isinstance(value, Decimal):
                    if (stored_before is None
                            or value != min(row['pct'], stored_before)):
                        conflict = True
            for key in _NOTICE_KEYS:
                value = _share(fields.get(key))
                if value is False or (isinstance(value, Decimal)
                                      and not 0 <= value <= 100):
                    conflict = True
                elif isinstance(value, Decimal):
                    stored_after = stored_open_after_shares(
                        Decimal(100),
                        [prior['pct']
                         for prior in exit_rows[:position + 1]])
                    if stored_after is None or value != stored_after:
                        conflict = True
        if final_share > 0:
            if written_share > 0 and written_share != final_share:
                conflict = True
            final_row = next(
                (position for position, row in enumerate(exit_rows)
                 if row['recorded_final']), None)
            stored_before_final = stored_open_after_shares(
                Decimal(100),
                [row['pct'] for position, row in enumerate(exit_rows)
                 if position != final_row])
            stored_after_final = stored_open_after_shares(
                Decimal(100),
                [row['pct'] for row in exit_rows]
                + ([] if already_recorded else [final_share]))
            for fields in hit_rows:
                for key in _ORIGINAL_KEYS:
                    value = _share(fields.get(key))
                    if value is False or (isinstance(value, Decimal)
                                          and not 0 < value <= 100):
                        conflict = True
                    elif isinstance(value, Decimal) \
                            and value != final_share:
                        conflict = True
                for key in _WRITER_KEYS:
                    value = _share(fields.get(key))
                    if value is False or (isinstance(value, Decimal)
                                          and not 0 <= value <= 100):
                        conflict = True
                    elif isinstance(value, Decimal) and value > 0:
                        if (stored_before_final is None
                                or value != min(final_share,
                                                stored_before_final)):
                            conflict = True
                    elif isinstance(value, Decimal) and value == 0 \
                            and linked_rows:
                        # The hit states no writer amount, yet a
                        # partial tied to it records an allocation.
                        conflict = True
                for key in _NOTICE_KEYS:
                    value = _share(fields.get(key))
                    if value is False or (isinstance(value, Decimal)
                                          and not 0 <= value <= 100):
                        conflict = True
                    elif isinstance(value, Decimal):
                        if (stored_after_final is None
                                or value != stored_after_final):
                            conflict = True
        else:
            # No candidate share: present-but-invalid hit/exit
            # quantities are still conflict, not absence.
            for fields in hit_rows:
                for key in _ORIGINAL_KEYS + _WRITER_KEYS:
                    value = _share(fields.get(key))
                    if value is False or (isinstance(value, Decimal)
                                          and not 0 <= value <= 100):
                        conflict = True
        exits = [{'price': row['price'], 'pct': row['pct']}
                 for row in exit_rows]
        if conflict:
            return {
                'exits': [],
                'final_share': Decimal(0),
                'append_pct': Decimal(0),
                'proven': False,
                'conflict': True,
                'reason': ('PARTIAL_FINAL' if any(
                    e.event_type in partial_event_types
                    for e in (events or [])) else 'AUTO_FINAL'),
            }
        append_pct = Decimal(0)
        if not already_recorded and final_share > 0:
            exits.append({'price': settle_price, 'pct': final_share})
            append_pct = final_share
        proven = False
        if final_share > 0 and exits and settle > 0 and settle.is_finite():
            rows = [(_to_decimal(row.get('price')),
                     _to_decimal(row.get('pct'))) for row in exits]
            total = sum((share for _price, share in rows), Decimal(0))
            proven = bool(
                all(price.is_finite() and price > 0
                    and share.is_finite() and 0 < share <= 100
                    for price, share in rows)
                and total <= 100
                and Decimal(100) - total < Decimal('0.05'))
        return {
            'exits': exits,
            'final_share': final_share,
            'append_pct': append_pct,
            'proven': proven,
            'conflict': False,
            'reason': ('PARTIAL_FINAL' if any(
                e.event_type in partial_event_types for e in (events or []))
                else 'AUTO_FINAL'),
        }
    @staticmethod
    def _record_settlement_unproven(session, *, rec=None, trade=None, index):
        """Explicit durable unproven state, once: no guessed result."""
        if rec is not None:
            if any(e.event_type == 'LEGACY_SETTLEMENT_UNPROVEN'
                   for e in (rec.events or [])):
                return False
            session.add(RecommendationEvent(
                recommendation_id=rec.id,
                event_type='LEGACY_SETTLEMENT_UNPROVEN',
                event_data={'target_index': index,
                            'reason': 'FINAL_TARGET_PRICE_UNPROVEN',
                            'open_size_percent': '0.00',
                            'execution_evidence': False}))
            return True
        if any(e.event_type == 'LEGACY_SETTLEMENT_UNPROVEN'
               for e in (trade.events or [])):
            return False
        session.add(UserTradeEvent(
            user_trade_id=trade.id,
            event_type='LEGACY_SETTLEMENT_UNPROVEN',
            event_data={'target_index': index,
                        'reason': 'FINAL_TARGET_PRICE_UNPROVEN',
                        'open_size_percent': '0.00',
                        'execution_evidence': False}))
        return True

    async def _sync_tracked_trades_from_recommendation(
        self,
        session: Session,
        recommendation: Recommendation,
        event_type: str,
        event_data: Optional[Dict[str, Any]] = None,
        mode: str = "AUTO",
        title: str = "🔄 حُدّثت التوصية المصدر",
        defer_index: bool = False,
        pending_removals: list[tuple[str, int]] | None = None,
    ):
        """Mirror source lifecycle changes into open tracked UserTrade rows."""
        event_data = event_data or {}
        _info0 = getattr(session, "info", None)
        if isinstance(_info0, dict) and not defer_index and pending_removals is None:
            # Notices left by an earlier attempt that failed before reaching the commit are stale: that change
            # never committed, so nobody may be told about it.
            _info0.pop(FOLLOWER_NOTICES_KEY, None)
        reload_ledger = defer_index or pending_removals is not None
        if reload_ledger:
            # A compound target and close share one transaction. Reload the
            # follower's ledger after flushing, not its cached pre-partial list.
            session.flush()
        follower_query = session.query(UserTrade).options(
            selectinload(UserTrade.events),
            selectinload(UserTrade.user),
            selectinload(UserTrade.watched_channel),
        ).filter(
            UserTrade.source_recommendation_id == recommendation.id,
            UserTrade.source_type == "TRACKED_RECOMMENDATION",
            UserTrade.status != UserTradeStatusEnum.CLOSED,
        ).with_for_update()
        followers = (follower_query.populate_existing() if reload_ledger else follower_query).all()
        for trade in followers:
            trailing_notice_suppressed = False
            _trailing_old_stop = getattr(trade, 'stop_loss', None)
            follower_event_data = ({**event_data, 'stop_loss': str(event_data['stop_loss']), 'mode': mode}
                                   if isinstance(event_data.get('stop_loss'), Decimal)
                                   else {**event_data, 'mode': mode})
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
                notification_title = "🚫 أُلغيت التوصية المصدر"
                detail = "أُلغيت قبل التفعيل؛ لم يُسجّل دخول سوق أو نتيجة."
                if self.alert_service and not defer_index:
                    await self.alert_service.remove_single_trigger("user_trade", trade.id)
            elif event_type == "SOURCE_CLOSED" and trade.status in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST):
                # F-36: a follower that never activated has no position, so the source closing gives it no exit price
                # and no PnL. Same rule as SOURCE_CANCELLED (E-M2): it is cancelled, not rewritten as a closed trade.
                trade.status = UserTradeStatusEnum.CANCELLED
                trade.close_price = None
                trade.pnl_percentage = None
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                notification_title = "🚫 أُغلقت التوصية المصدر قبل الدخول"
                detail = "أُغلق المصدر قبل دخولك؛ لم يُسجّل دخول سوق أو نتيجة."
                if self.alert_service and not defer_index:
                    if pending_removals is None:
                        await self.alert_service.remove_single_trigger("user_trade", trade.id)
                    else:
                        pending_removals.append(("user_trade", trade.id))
            elif event_type == "SOURCE_CLOSED" and trade.status == UserTradeStatusEnum.CANCELLED:
                continue  # F-36: already terminal and never entered; closing the source must not rewrite it
            elif event_type == "SOURCE_CLOSED":
                # The follower's own stored hit evidence governs first:
                # a stuck final target closes at its recorded/written
                # price, not by source propagation alone; with neither
                # provable it stays open under an explicit unproven
                # state instead of inheriting a guessed result.
                _stuck = (self._stuck_final_evidence(
                    trade.targets, trade.events, trade.open_size_percent)
                    if trade.activated_at else None)
                if _stuck is not None and _stuck[1] is None:
                    self._record_settlement_unproven(
                        session, trade=trade, index=_stuck[0])
                    continue
                _exit_price = _stuck[1] if _stuck is not None else event_data.get("price")
                pnl = float(price_return_pct(trade.entry, _exit_price, trade.side)) if trade.activated_at else 0.0
                if _stuck is not None:
                    # Shared settlement ledger: the recorded final
                    # exit counted once, no unevidenced remainder —
                    # the same record the SOURCE_PARTIAL stuck writer
                    # and the recommendation writers produce. The
                    # deferred native validation still holds first.
                    if defer_index and trade.activated_at:
                        self._native_follower_remaining(trade)
                    _ledger = self._stuck_settlement_ledger(
                        trade.targets, trade.events, _stuck[0], _stuck[1],
                        partial_event_types=('SOURCE_PARTIAL',
                                             'MANUAL_PARTIAL_CLOSE'))
                    fields = _close_fields_from_exits(
                        trade.entry, trade.side, _ledger['exits'])
                elif defer_index and trade.activated_at:
                    # Validate the stored stepwise remainder, but the
                    # final exit allocation in the result ledger is the
                    # written remainder (100 - written exits), so
                    # written allocations are preserved exactly.
                    self._native_follower_remaining(trade)
                    _prior_exits = exits_from_events(trade.events, None, None)[:-1]
                    try:
                        remaining = Decimal(100) - sum(
                            Decimal(str(row.get('pct'))) for row in _prior_exits)
                    except (InvalidOperation, TypeError, ValueError):
                        remaining = trade.open_size_percent
                else:
                    remaining = trade.open_size_percent
                if _stuck is None:
                    fields = (_close_fields(trade.entry, trade.side, trade.events, _exit_price,
                                            remaining, Decimal(str(pnl))) if trade.activated_at
                              else {'pnl_percentage': Decimal(str(pnl))})
                if defer_index:
                    # NUMERIC(10,4) has six integer digits, for either result.
                    # Compare after rounding to the stored scale, before writing.
                    for key in ('pnl_percentage', 'last_exit_pnl_percentage'):
                        value = fields.get(key)
                        if value is not None and (not value.is_finite()
                                                  or value.copy_abs() >= Decimal('1000000')
                                                  or quantize_native_return(value).copy_abs() >= Decimal('1000000')):
                            raise _NativeFollowerResultOutOfRange(key)
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = _to_decimal(_exit_price)
                for key, value in fields.items():
                    setattr(trade, key, value)
                _result = (f"النتيجة: <b>{float(trade.pnl_percentage):.2f}%</b>"
                           if trade.pnl_percentage is not None
                           else "النتيجة غير متاحة؛ حصة الخروج غير مثبتة")
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                notification_title = "🏁 أُغلقت التوصية المصدر"
                # The notice matches the saved record, as the
                # personal-trade notice does: an unavailable result
                # is stated unavailable, never the last-exit return
                # relabelled as the result.
                detail = f"سعر الخروج: <code>{_format_price(_exit_price)}</code> · {_result}"
                if self.alert_service and not defer_index:
                    if pending_removals is None:
                        await self.alert_service.remove_single_trigger("user_trade", trade.id)
                    else:
                        pending_removals.append(("user_trade", trade.id))
            else:
                if "stop_loss" in event_data:
                    trade.stop_loss = event_data["stop_loss"]
                    _info = getattr(session, "info", None)
                    if isinstance(_info, dict):  # same commit scope: patched with the source edit after commit
                        _info.setdefault("cg_follower_stops", []).append(("user_trade", trade.id, trade.stop_loss, mode))
                if "targets" in event_data:
                    trade.targets = event_data["targets"]
                if "entry" in event_data and trade.status != UserTradeStatusEnum.ACTIVATED:
                    trade.entry = event_data["entry"]
                if event_type == "SOURCE_PARTIAL":
                    _stuck = self._stuck_final_evidence(
                        trade.targets, trade.events, trade.open_size_percent)
                    if _stuck is not None and trade.activated_at:
                        if _stuck[1] is None:
                            self._record_settlement_unproven(
                                session, trade=trade, index=_stuck[0])
                            continue
                        # Shared settlement ledger, as in the
                        # SOURCE_CLOSED stuck writer above.
                        _ledger = self._stuck_settlement_ledger(
                            trade.targets, trade.events, _stuck[0],
                            _stuck[1],
                            partial_event_types=('SOURCE_PARTIAL',
                                                 'MANUAL_PARTIAL_CLOSE'))
                        for _k, _v in _close_fields_from_exits(
                                trade.entry, trade.side,
                                _ledger['exits']).items():
                            setattr(trade, _k, _v)
                        trade.status = UserTradeStatusEnum.CLOSED
                        trade.close_price = _stuck[1]
                        trade.open_size_percent = Decimal("0")
                        trade.closed_at = datetime.now(timezone.utc)
                        notification_title = "🏁 تحقق الهدف الأخير"
                        detail = f"سعر الخروج: <code>{_format_price(_stuck[1])}</code>"
                        if self.alert_service and not defer_index:
                            if pending_removals is None:
                                await self.alert_service.remove_single_trigger("user_trade", trade.id)
                            else:
                                pending_removals.append(("user_trade", trade.id))
                    elif defer_index:
                        amount = _to_decimal(event_data.get("original_close_percent", event_data.get("lifecycle_close_percent")))
                        remaining = self._native_follower_remaining(trade)
                    else:
                        amount = _to_decimal(event_data.get("lifecycle_close_percent", event_data.get("amount")))
                        remaining = _to_decimal(trade.open_size_percent)
                    if not (_stuck is not None and trade.activated_at):
                        trade.open_size_percent = _stored_open_size(max(Decimal("0"), remaining - amount))
                        notification_title = "💰 إغلاق جزئي من المصدر"
                        detail = f"أبلغ المصدر عن إغلاق: <b>{amount:g}%</b> عند <code>{_format_price(event_data.get('price'))}</code>"
                else:
                    notification_title = title
                    # Named before/after for a source edit, never a generic
                    # "event recorded" (outputs-C follower map).
                    if event_type == "SOURCE_SL_UPDATED" and mode != "TRAILING":
                        notification_title = "✏️ عُدّل وقف التوصية المصدر"
                        detail = (f"وقفك: من <code>{_format_price(_trailing_old_stop)}</code> "
                                  f"إلى <code>{_format_price(event_data.get('stop_loss'))}</code>")
                    elif event_type == "SOURCE_TARGETS_UPDATED":
                        notification_title = "✏️ عُدّلت أهداف التوصية المصدر"
                        detail = "الأهداف الجديدة: " + "، ".join(
                            f"TP{i} <code>{_format_price(t.get('price'))}</code>"
                            for i, t in enumerate(event_data.get('targets') or [], 1)
                            if isinstance(t, dict))
                    else:
                        detail = f"الحدث: <b>{arabic_event_label(event_type)}</b>"
            if event_type == "SOURCE_SL_UPDATED" and mode == "TRAILING":
                # Per-audience threshold: this follower's last notified stop
                # (their join baseline until first notified), break-even once.
                _last_notified = None
                _be_notified = False
                for _ev in (trade.events or []):
                    _data = _ev.event_data if isinstance(_ev.event_data, dict) else {}
                    if _data.get('trailing_notified_stop') is not None:
                        _last_notified = _data['trailing_notified_stop']
                        _be_notified = bool(_data.get('trailing_breakeven_notified'))
                _be_baseline = _be_notified or (
                    _last_notified is None and _trailing_old_stop is not None
                    and ((str(trade.side).upper() == 'LONG' and _to_decimal(_trailing_old_stop) >= _to_decimal(trade.entry))
                         or (str(trade.side).upper() != 'LONG' and _to_decimal(_trailing_old_stop) <= _to_decimal(trade.entry))))
                _decision = trailing_notice_decision(
                    trade.side, trade.entry,
                    _last_notified if _last_notified is not None else _trailing_old_stop,
                    event_data.get('stop_loss'),
                    getattr(recommendation, 'profit_stop_trailing_value', None),
                    getattr(recommendation, 'profit_stop_trailing_unit', None),
                    _be_baseline)
                if _decision is None:
                    trailing_notice_suppressed = True
                    if _last_notified is None and _trailing_old_stop is not None:
                        # Pin this follower's baseline once: without it each
                        # small move would re-baseline to the previous stop
                        # and the 1.0x advance could never accumulate.
                        follower_event_data = {**follower_event_data,
                            'trailing_notified_stop': str(_trailing_old_stop),
                            'trailing_breakeven_notified': bool(_be_baseline),
                            'trailing_notice_kind': 'baseline'}
                else:
                    follower_event_data = {**follower_event_data,
                                  'trailing_notified_stop': str(event_data.get('stop_loss')),
                                  'trailing_breakeven_notified': bool(_be_baseline or _decision == 'breakeven')}
                    notification_title = ("🔐 وصل الوقف المتحرك إلى التعادل" if _decision == 'breakeven'
                                          else "🔐 تقدّم الوقف المتحرك")
                    detail = (f"وقفك الآن: <code>{_format_price(event_data.get('stop_loss'))}</code> · "
                              f"الدخول: <code>{_format_price(trade.entry)}</code>")
            follower_event = UserTradeEvent(
                user_trade_id=trade.id,
                event_type=event_type,
                event_data={"source_recommendation_id": recommendation.id, "mode": mode, **follower_event_data},
            )
            session.add(follower_event)
            if trailing_notice_suppressed:
                continue
            _info = getattr(session, "info", None)
            if isinstance(_info, dict):
                # Delivery-order fix: the follower's private notice goes out AFTER the commit (see
                # _commit_and_dispatch), never from inside this loop while the follower rows are locked and the
                # change is still uncommitted.
                _info.setdefault(FOLLOWER_NOTICES_KEY, []).append(
                    (trade, notification_title, detail, mode, follower_event))
            else:
                await self._notify_trade_event(session, trade, notification_title, detail, mode=mode,
                                               commit_durable=False,
                                               follower_event=follower_event)

    async def _flush_follower_notices(self, session: Session) -> None:
        """Send the follower notices queued by _sync_tracked_trades_from_recommendation. Runs after the commit;
        _notify_trade_event is non-fatal by contract, so a failing notice never changes the committed result."""
        _info = getattr(session, "info", None)
        notices = _info.pop(FOLLOWER_NOTICES_KEY, []) if isinstance(_info, dict) else []
        for notice in notices:
            trade, title, detail, mode = notice[:4]
            follower_event = notice[4] if len(notice) > 4 else None
            event_key = notice[5] if len(notice) > 5 else None
            intent_stored = notice[6] if len(notice) > 6 else False
            event_id = getattr(follower_event, 'id', None)
            if intent_stored:
                # The durable intent is the record: enqueue it now if the
                # outbox can, otherwise leave it pending for the sweep.
                # Never direct-send beside it, or recovery would duplicate.
                if self.outbox_service is not None:
                    try:
                        self.outbox_service.recover_private_notice_intents(session)
                        session.commit()
                    except Exception as exc:
                        logger.error("Notice intent immediate recovery failed: error_type=%s",
                                     type(exc).__name__)
                        try:
                            session.rollback()
                        except Exception as rollback_exc:
                            logger.error("Session rollback after intent recovery failure also failed: error_type=%s",
                                         type(rollback_exc).__name__)
                continue
            await self._notify_trade_event(
                session, trade, title, detail, mode=mode,
                event_key=event_key or (f"follower-event:{event_id}" if event_id else None),
                follower_event=follower_event)

    # --- Recommendation Lifecycle Actions ---

    @staticmethod
    def _stage_recommendation_close(session, rec, exit_price, *, reason, mode, evidence=None, event_at=None):
        if getattr(rec, 'native_order_kind', None) == 'PLAN' and (mode != 'NATIVE_PLAN' or not (evidence or {}).get('plan_effect')):
            raise ValueError('A structured plan needs an ordered exit proof.')
        rec.status = RecommendationStatusEnum.CLOSED
        rec.exit_price = exit_price
        rec.closed_at = event_at if event_at is not None else datetime.now(timezone.utc)
        rec.open_size_percent = Decimal(0)
        rec.profit_stop_active = False

        close_event_data = {
            "price": float(exit_price),
            "reason": reason,
            "mode": mode,
            **(evidence or {}),
        }
        session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="FINAL_CLOSE",
            event_data=close_event_data,
            **({"event_timestamp": event_at} if event_at is not None else {}),
        ))
        return close_event_data

    @staticmethod
    def _channel_total_notice(session, rec, icon, phrase, *, historical=False, unproven=False):
        """One-line close reply; the result shows only when Core measured it."""
        from capitalguard.application.services.result_card_service import recommendation_recorded_result, stored_result_card_model

        # A staged PARTIAL may not yet be present on an already loaded relationship.
        # Read the existing ledger after flush; use the canonical outcome, not a second formula.
        session.flush()
        events = (session.query(RecommendationEvent).filter_by(recommendation_id=rec.id).all()
                  if hasattr(session, 'query') else list(getattr(rec, 'events', None) or []))
        basis_record = SimpleNamespace(entry=effective_entry(rec), side=rec.side, exit_price=rec.exit_price,
                                       events=events, native_order_kind=getattr(rec, 'native_order_kind', None),
                                       native_acceptance_revision=getattr(rec, 'native_acceptance_revision', None),
                                       pnl_percentage=getattr(rec, 'pnl_percentage', None), pnl_basis=getattr(rec, 'pnl_basis', None))
        outcome = recommendation_recorded_result(basis_record)
        model = stored_result_card_model(pnl_percentage=outcome['value'], pnl_basis=outcome['basis'],
                                         exit_price=rec.exit_price, close_reason=None, market=rec.market,
                                         entry=basis_record.entry if outcome['derive_allowed'] else None,
                                         side=rec.side if outcome['derive_allowed'] else None)
        if model['availability'] == 'MEASURED':
            phrase += f" · النتيجة الكلية {face_percent(model['value'])}"
            if any(e.event_type == 'PARTIAL' for e in events):
                phrase += ' · الأساس: أسعار الخروج بحسب حصة كل جزء مغلق · الحجم المتبقي 0%'
        if historical:
            phrase += ' · سُجّل بمراجعة تاريخية'
        if unproven:
            phrase += ' · لا يثبت تنفيذ صفقة'
        return event_line(icon, rec.asset, rec.side, phrase)

    @staticmethod
    def _channel_partial_notice(session, rec, *, manual, closed_share):
        """One-line partial reply: share, realized on total, remaining."""
        from capitalguard.application.services.position_returns import active_partial_realized

        _flush = getattr(session, 'flush', None)
        if callable(_flush):
            _flush()
        try:
            events = session.query(RecommendationEvent).filter_by(recommendation_id=rec.id).all()
        except AttributeError:
            events = list(getattr(rec, 'events', None) or [])
        record = SimpleNamespace(entry=effective_entry(rec), entry_activation_price=None,
                                 side=rec.side, open_size_percent=rec.open_size_percent, events=events)
        realized = active_partial_realized(record)
        phrase = 'أُغلق جزء يدوياً' if manual else 'أُغلق جزء من التوصية'
        share = face_share(closed_share)
        if share:
            phrase += f' · الحصة {share}'
        if realized is not None:
            phrase += f" · المحقق على الكلي {face_percent(realized['realized_on_total_pct'])}"
        remaining = face_share(rec.open_size_percent)
        if remaining:
            phrase += f' · المتبقي {remaining}'
        return event_line('✋' if manual else '💰', getattr(rec, 'asset', None), getattr(rec, 'side', None), phrase)

    @staticmethod
    def _recommendation_partial_amount(rec, close_percent):
        return min(_to_decimal(close_percent), _to_decimal(rec.open_size_percent))

    @staticmethod
    def _stage_recommendation_partial(session, rec, close_percent, price, *, mode, evidence=None, event_at=None):
        if getattr(rec, 'native_order_kind', None) == 'PLAN' and (mode != 'NATIVE_PLAN' or not (evidence or {}).get('plan_effect')):
            raise ValueError('A structured plan needs an ordered exit proof.')
        curr_pct = _to_decimal(rec.open_size_percent)
        actual_close = LifecycleService._recommendation_partial_amount(rec, close_percent)

        rec.open_size_percent = _stored_open_size(curr_pct - actual_close)
        pnl = float(price_return_pct(effective_entry(rec), price, rec.side))

        partial_event_data = {
            "price": float(price),
            "lifecycle_close_percent": float(actual_close),
            "observed_return_pct": float(pnl),
            "mode": mode,
            **(evidence or {}),
            "execution_status": "NOT_FILLED",
            "execution_evidence": False,
        }
        session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="PARTIAL",
            event_data=partial_event_data,
            **({"event_timestamp": event_at} if event_at is not None else {}),
        ))
        return actual_close, pnl, partial_event_data

    @staticmethod
    def _stage_administrative_recommendation_close(session, rec, now, actor, key, ids):
        from capitalguard.domain.administrative_closure import EVENT, REASON

        event = RecommendationEvent(recommendation_id=rec.id, event_type=EVENT, event_timestamp=now,
            event_data={'mode': 'ADMINISTRATIVE', 'reason': REASON, 'market_result': False,
                        'owner_admin_id': actor, 'scope_key': key, 'scope_ids': list(ids),
                        'prior_status': rec.status.value, 'decision': 'OWNER_DIRECTED_ADMINISTRATIVE_CLOSE'})
        rec.status = RecommendationStatusEnum.CLOSED
        rec.closed_at = now
        rec.open_size_percent = Decimal(0)
        rec.profit_stop_active = False
        session.add(event)
        session.flush()
        return f'event:{event.id}'

    def administrative_spot(self, ids, *, actor, apply_key=None):
        from capitalguard.application.services.spot_administrative_closure import administrative_spot

        result = administrative_spot(self, ids, actor=actor, apply_key=apply_key)
        if result['status'] in ('CLOSED', 'ALREADY_CLOSED') and self.alert_service is not None:
            try:
                self.alert_service.schedule_administrative_index_refresh()
            except Exception as exc:
                logger.warning('Administrative closure index rebuild scheduling failed: %s', type(exc).__name__)
        return result

    async def close_recommendation_async(self, rec_id: int, user_id: Optional[str], exit_price: Decimal, 
                                         db_session: Optional[Session] = None, reason: str = "MANUAL_CLOSE", 
                                         rebuild_alerts: bool = True, *, venue_crossing: ScalarCrossing | None = None,
                                         trailing_fence: TrailingRecoveryFence | None = None,
                                         _pending_removals: list[tuple[str, int]] | None = None):
        """Close using the current row lock and scalar ledger.

        The scalar target writer supplies _pending_removals when it owns the
        compound commit and must not publish notices or remove triggers early.
        """
        if db_session is None:
             with session_scope() as s: 
                 return await self.close_recommendation_async(rec_id, user_id, exit_price, s, reason, rebuild_alerts,
                                                              venue_crossing=venue_crossing, trailing_fence=trailing_fence,
                                                              _pending_removals=_pending_removals)
        
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Rec not found")
        if trailing_fence is not None:
            trailing_fence.check_locked(db_session, rec)
        if rec.status == RecommendationStatusEnum.CLOSED: 
            return self.repo._to_entity(rec)

        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('A structured plan needs its own ordered exit proof.')

        # Protection closes check stored final-target evidence first
        # under this lock: a stuck ACTIVE 0.00 row settles at its
        # recorded/written price (or saves the explicit unproven
        # state), never closes at a newer stop/profit-stop price.
        if reason not in ("MANUAL_CLOSE", "PARTIAL_FINAL", "AUTO_FINAL"):
            stuck = self._stuck_final_evidence(
                rec.targets, rec.events, rec.open_size_percent)
            if stuck is not None:
                await self.process_tp_hit_event(
                    rec.id, stuck[0], stuck[1] or Decimal(0),
                    _stuck_recovery=True)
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
                title="🚫 أُلغيت التوصية المصدر",
            )
            if self.alert_service:
                await self.alert_service.remove_single_trigger("recommendation", rec.id)
            await self.notify_reply(
                rec.id,
                event_line('🚫', rec.asset, rec.side, 'أُلغيت قبل التفعيل · لا دخول ولا نتيجة'),
                db_session,
                operation="CLOSE",
            )
            await self._commit_and_dispatch(db_session, rec, rebuild_alerts=rebuild_alerts)
            return self.repo._to_entity(rec)

        trailing_stop_hit = self._is_trailing_stop_hit(db_session, rec, reason)  # read before the close clears profit_stop_active
        venue_crossing = _scoped_scalar_crossing(rec, venue_crossing)
        scalar_exit = reason in {"SL_HIT", "PROFIT_STOP_HIT", "TP_HIT", "AUTO_FINAL", "PARTIAL_FINAL", "AUTO_CLOSE_FINAL_TP"}
        crossing_fields = scalar_crossing_fields(venue_crossing) if venue_crossing is not None or scalar_exit else None
        close_event_data = self._stage_recommendation_close(db_session, rec, exit_price, reason=reason,
                                                            mode="AUTO" if is_system else "MANUAL", evidence=crossing_fields)
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_CLOSED",
            close_event_data,
            mode="AUTO" if is_system else "MANUAL",
            title="🏁 أُغلقت التوصية المصدر",
            **({'pending_removals': _pending_removals} if _pending_removals is not None else {}),
        )
        
        if self.alert_service:
            if _pending_removals is None:
                await self.alert_service.remove_single_trigger("recommendation", rec.id)
            else:
                _pending_removals.append(("recommendation", rec.id))

        _had_partial = any(e.event_type == 'PARTIAL' for e in (getattr(rec, 'events', None) or []))
        _remaining = 'أُغلق المتبقي' if _had_partial else 'أُغلقت'
        icon, title = (('🔐', f'{_remaining} بالوقف المتحرك') if trailing_stop_hit else
                       ('🛑', f'{_remaining} عند الوقف') if reason in {'SL_HIT', 'PROFIT_STOP_HIT'} else
                       ('🏆', 'أُغلقت عند الهدف الأخير') if reason in {'TP_HIT', 'AUTO_FINAL', 'AUTO_CLOSE_FINAL_TP'} else
                       ('✋', 'أُغلقت يدوياً') if reason == 'MANUAL_CLOSE' else
                       ('🏁', 'أُغلقت التوصية'))
        historical = getattr(venue_crossing, "source", None) == "ORDERED_REPLAY_AGGTRADE"
        # No outbox means no public delivery. Keep the existing notify_reply diagnostic
        # without making the lifecycle transaction load a result solely for that diagnostic.
        text = (self._channel_total_notice(
                    db_session, rec, icon, title, historical=historical,
                    unproven=((crossing_fields or {}).get('venue_crossing') or {}).get('status') == 'UNAVAILABLE')
                if self.outbox_service else event_line(icon, rec.asset, rec.side, title))
        await self.notify_reply(
            rec.id,
            text,
            db_session,
            operation="CLOSE",
            **({'defer_commit': True} if _pending_removals is not None else {}),
            **({'show_ref': False} if trailing_stop_hit else {}),
            **({'measure_pickup': True} if scalar_exit and venue_crossing is not None
               and venue_crossing.source == 'LIVE_AGGTRADE' else {}),
        )
        if _pending_removals is None:
            await self._commit_and_dispatch(db_session, rec, rebuild_alerts=rebuild_alerts)
        return self.repo._to_entity(rec)

    @staticmethod
    def _is_trailing_stop_hit(session, rec, reason) -> bool:
        """True only for a stop hit while a TRAILING strategy is active AND the engine has actually moved the stop
        (latest SL_UPDATED event mode TRAILING). Any other close keeps its existing notice."""
        if reason != "SL_HIT" or not getattr(rec, "profit_stop_active", False) or getattr(rec, "profit_stop_mode", None) != "TRAILING":
            return False
        try:
            last = (session.query(RecommendationEvent).filter_by(recommendation_id=rec.id, event_type="SL_UPDATED")
                    .order_by(RecommendationEvent.id.desc()).first())
            data = getattr(last, "event_data", None)
            return isinstance(data, dict) and data.get("mode") == "TRAILING"
        except Exception as exc:
            _log_swallowed(logger, "lifecycle_service:trailing_hit_probe", exc, level=logging.WARNING)
            return False

    async def partial_close_async(self, rec_id: int, user_id: str, close_percent: Decimal, 
                                  price: Decimal, db_session: Session, triggered_by: str = "MANUAL", *,
                                  venue_crossing: ScalarCrossing | None = None, _pending_removals: list[tuple[str, int]] | None = None):
        """Stage the existing partial result; commit unless the target writer owns it."""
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
        if triggered_by != "AUTO" and not share_precision_is_storable(close_percent):
            raise ValueError(SHARE_PRECISION_REFUSAL_AR)

        if user_id:
             user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
             if not user or rec.analyst_id != user.id: 
                 raise ValueError("Access Denied")
            
        actual_close, _, partial_event_data = self._stage_recommendation_partial(
            db_session, rec, close_percent, price, mode=triggered_by,
            evidence=scalar_crossing_fields(_scoped_scalar_crossing(rec, venue_crossing)) if triggered_by == "AUTO" else None,
        )
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_PARTIAL",
            partial_event_data,
            mode=triggered_by,
            title="💰 إغلاق جزئي من المصدر",
        )
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(
            rec.id, 
            self._channel_partial_notice(db_session, rec, manual=triggered_by == 'MANUAL',
                                         closed_share=actual_close),
            db_session,
            **({'defer_commit': True} if _pending_removals is not None else {}),
        )
        
        # Dust closing only where no declared remainder was promised open:
        # a written 99.95% target leaves a declared 0.05% that stays open.
        if dust_close_applies(rec.open_size_percent, rec.targets):
             return await self.close_recommendation_async(
                 rec.id, user_id, price, db_session, "PARTIAL_FINAL", rebuild_alerts=False,
                 **({'_pending_removals': _pending_removals} if _pending_removals is not None else {}),
             )
        
        if _pending_removals is None:
            await self._commit_and_dispatch(db_session, rec, rebuild_alerts=False)
        return self.repo._to_entity(rec)

    @staticmethod
    def stage_recommendation_audit_handoff(session, rec):
        stage_latch_release(session, rec)

    async def stage_verified_recommendation_closure(self, session, rec_id, candidate, candles, endpoint, end):
        """Recheck a complete plan under the existing writer's row lock; no commit or send here."""
        from capitalguard.application.services.recommendation_audit_evidence import reconstruct_initial_terms
        from capitalguard.application.services.stale_recommendation_closure_service import (
            MINUTE, verified_market_window, verified_replay_plan,
        )
        rec = self.repo.get_for_update(session, rec_id)
        if rec is None:
            return {'status': 'MISSING'}
        session.refresh(rec)
        if rec.status not in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE):
            return {'status': 'ALREADY_TERMINAL'}
        if rec.is_shadow or rec.native_order_kind is not None or is_native_spot_paper_revision(rec.native_acceptance_revision):
            return {'status': 'REFUSED', 'reason': 'EXISTING_OWNER_OR_HANDOFF_NOT_COMPLETE'}
        proof, refusal = reconstruct_initial_terms(rec, rec.events)
        if refusal or proof != candidate:
            return {'status': 'REFUSED', 'reason': refusal or 'EVIDENCE_CHANGED_UNDER_LOCK'}
        start, terms, origin = proof
        grid_start = start.replace(second=0, microsecond=0)
        rows = verified_market_window(candles=candles, symbol=terms['asset'], market=terms['market'],
                                      start=grid_start, end=end, endpoint=endpoint)
        if rows is None:
            return {'status': 'REFUSED', 'reason': 'PRICE_WINDOW_UNVERIFIED'}
        trigger = self.alert_service.build_trigger_data_from_orm(rec) if self.alert_service else None
        if trigger is None:
            return {'status': 'REFUSED', 'reason': 'LIVE_TRIGGER_UNAVAILABLE'}
        plan, refusal = verified_replay_plan(self.alert_service, trigger, terms, rows, rec.open_size_percent, start)
        if refusal or not plan:
            return {'status': 'REFUSED', 'reason': refusal} if refusal else {'status': 'OPEN_NO_TERMINAL_EVIDENCE'}
        channels = [msg.telegram_channel_id for msg in self.repo.get_published_messages(session, rec.id)]
        followers = session.query(UserTrade).filter(
            UserTrade.source_recommendation_id == rec.id, UserTrade.source_type == 'TRACKED_RECOMMENDATION',
            UserTrade.status.notin_((UserTradeStatusEnum.CLOSED, UserTradeStatusEnum.CANCELLED)),
        ).order_by(UserTrade.id).with_for_update().populate_existing().all()
        # A follower's position cannot inherit effects from before it existed
        # or before it independently entered. Its live/event history is not a
        # reconstruction of where it was inside the source observation window.
        first_effect = plan[0][3]
        for follower in followers:
            if (not follower.created_at or follower.created_at > first_effect
                    or (follower.status == UserTradeStatusEnum.ACTIVATED
                        and (not follower.activated_at or follower.activated_at > first_effect))
                    or any(event.event_timestamp > first_effect for event in follower.events)):
                return {'status': 'REFUSED', 'reason': 'FOLLOWER_TIMELINE_UNPROVEN'}
        if not self.outbox_service and (channels or followers):
            return {'status': 'REFUSED', 'reason': 'DURABLE_DELIVERY_UNAVAILABLE'}
        inputs = [[c.open_time.isoformat(), str(c.open), str(c.high), str(c.low), str(c.close)] for c in rows]
        digest = hashlib.sha256(json.dumps(inputs, separators=(',', ':')).encode()).hexdigest()
        evidence_key = f'audit:{origin}:{digest}'
        mode = 'HISTORICAL_REPLAY'
        for kind, price, index, at in plan:
            evidence = {'audit_key': evidence_key, 'evidence_window_start': at.isoformat(),
                        'evidence_window_end': (at + MINUTE).isoformat(), 'execution_evidence': False}
            if kind == 'ACTIVATE':
                self._stage_pending_recommendation_activation(session, rec, {'mode': mode, **evidence})
            elif kind == 'INVALIDATE':
                self._stage_pending_recommendation_invalidation(session, rec, {'mode': mode, **evidence})
            elif kind == 'TARGET':
                self._stage_recommendation_target(session, rec, index, price, mode, evidence=evidence)
                amount = Decimal(terms['targets'][index - 1]['close_percent'])
                if amount > 0:
                    _, _, partial = self._stage_recommendation_partial(session, rec, amount, price,
                                                                      mode=mode, evidence=evidence)
                    await self._sync_tracked_trades_from_recommendation(session, rec, 'SOURCE_PARTIAL', partial,
                                                                       mode=mode, defer_index=True)
            else:
                reason = 'SL_HIT' if kind == 'STOP' else ('PARTIAL_FINAL' if dust_close_applies(rec.open_size_percent, rec.targets) else 'AUTO_FINAL')
                close = self._stage_recommendation_close(session, rec, price, reason=reason, mode=mode, evidence=evidence)
                await self._sync_tracked_trades_from_recommendation(session, rec, 'SOURCE_CLOSED', close,
                                                                   mode=mode, defer_index=True)
        session.add(RecommendationEvent(recommendation_id=rec.id, event_type='VERIFIED_REPLAY_CLOSURE', event_data={
            'audit_key': evidence_key, 'origin_event_id': origin, 'market': terms['market'], 'symbol': terms['asset'],
            'endpoint': endpoint, 'eligibility_at': start.isoformat(),
            'window_start': grid_start.isoformat(), 'window_end': end.isoformat(),
            'candles_sha256': digest, 'count': len(rows), 'execution_evidence': False,
        }))
        if channels:
            text = self._channel_total_notice(session, rec, '🏁', 'أُغلقت التوصية', historical=True)
            self.outbox_service.enqueue_operation(session, rec.id, channels, 'CLOSE', evidence_key,
                                                  payload={'text': text})
            self.outbox_service.enqueue_operation(session, rec.id, channels, 'UPDATE', evidence_key)
        for sequence, _notice in enumerate(session.info.pop(FOLLOWER_NOTICES_KEY, [])):
            trade, title, detail, _mode = _notice[:4]
            # Resolve the actual verified follower relationship inside the
            # locked transaction. No Telegram calls from this transaction.
            user = session.get(User, trade.user_id)
            if user is None or not user.telegram_user_id:
                raise ValueError('Tracked follower notification destination missing')
            identity = self._trade_identity_context(session, trade)
            text = (f'{title}\nمرجع الصفقة: <code>{identity["trade_ref"]}</code>\n'
                    f'مراجعة تاريخية (لم يُثبت تنفيذ)\n{detail}')
            self.outbox_service.enqueue_operation(session, rec.id, [user.telegram_user_id], 'FOLLOWER_NOTICE',
                                                  f'{evidence_key}:{trade.id}:{sequence}', payload={'text': text})
        return {'status': 'STAGED', 'audit_key': evidence_key}

    @staticmethod
    def ordered_spot_published_destinations(session, recommendation_id):
        from sqlalchemy import and_
        from capitalguard.infrastructure.db.models import PublicationDelivery, PublishedMessage

        # The standing card may be the original CREATE or a confirmed
        # REPLACE: either is accepted only in its own channel and only
        # when its recorded message id is still the destination's current
        # published message (the join pins all three), so a superseded
        # original or a replacement in another channel never qualifies.
        rows = session.query(PublishedMessage.telegram_channel_id, PublishedMessage.telegram_message_id).join(PublicationDelivery, and_(
            PublicationDelivery.recommendation_id == PublishedMessage.recommendation_id,
            PublicationDelivery.telegram_channel_id == PublishedMessage.telegram_channel_id,
            PublicationDelivery.telegram_message_id == PublishedMessage.telegram_message_id,
        )).filter(PublishedMessage.recommendation_id == recommendation_id, PublishedMessage.telegram_channel_id < 0,
                  PublishedMessage.telegram_message_id > 0,
                  PublicationDelivery.operation.in_(('CREATE', 'REPLACE')),
                  PublicationDelivery.status == 'SENT').distinct().order_by(PublishedMessage.telegram_channel_id,
                                                                          PublishedMessage.telegram_message_id).all()
        if len({channel for channel, _ in rows}) != len(rows):
            return []  # never choose among multiple standing messages in one destination
        return [tuple(r) for r in rows]

    def stage_ordered_spot_reconciliation(self, session, rec_id, candidate, replay, *, reviewed_destinations):
        """Apply an already verified terminal Spot plan under the same scalar row lock.

        The existing service obtains/pins the immutable public archive proof
        before entering this transaction. The DB terms and history must still
        match the reviewed input here. No direct Telegram call or commit.
        """
        from capitalguard.application.services.recommendation_audit_evidence import reconstruct_initial_terms
        rec = self.repo.get_for_update(session, rec_id)
        if rec is None:
            return {'status': 'MISSING'}
        session.refresh(rec)
        if rec.status not in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE):
            return {'status': 'ALREADY_TERMINAL'}
        if rec.is_shadow or rec.native_order_kind is not None or is_native_spot_paper_revision(rec.native_acceptance_revision):
            return {'status': 'REFUSED', 'reason': 'EXISTING_OWNER_OR_HANDOFF_NOT_COMPLETE'}
        proof, refusal = reconstruct_initial_terms(rec, rec.events)
        if refusal or proof != candidate:
            return {'status': 'REFUSED', 'reason': refusal or 'EVIDENCE_CHANGED_UNDER_LOCK'}
        start, terms, origin = proof
        if terms['market'] != 'Spot' or not replay.effects:
            return {'status': 'REFUSED', 'reason': 'ORDERED_SPOT_SCALAR_ONLY'}
        # Refuse either linked population separately. A personal position and
        # a WATCH monitor have different ownership rules; neither timeline may
        # be backdated merely because the source recommendation was repaired.
        for personal in (True, False):
            if session.query(UserTrade.id).filter(
                UserTrade.source_recommendation_id == rec_id,
                UserTrade.is_personal.is_(personal),
                UserTrade.status.notin_((UserTradeStatusEnum.CLOSED, UserTradeStatusEnum.CANCELLED)),
            ).with_for_update().first() is not None:
                return {'status': 'REFUSED', 'reason': 'FOLLOWER_TIMELINE_UNPROVEN'}
        destinations = self.ordered_spot_published_destinations(session, rec.id)
        if destinations != reviewed_destinations:
            return {'status': 'REFUSED', 'reason': 'CHANNEL_BINDING_CHANGED_UNDER_LOCK'}
        if not destinations or not self.outbox_service:
            return {'status': 'REFUSED', 'reason': 'DURABLE_CHANNEL_DELIVERY_UNAVAILABLE'}

        key = f'ordered:{origin}:{replay.key}'
        mode = 'HISTORICAL_REPLAY'
        detected = datetime.now(timezone.utc)

        def notify(sequence, text, *, suffix='', operation='REPLY'):
            for channel_id, message_id in destinations:
                self.outbox_service.enqueue_operation(
                    session, rec.id, [channel_id], operation, f'{key}:{sequence}{suffix}',
                    payload={'text': text, 'ordered_spot_notice': True, 'ordered_spot_reply_to': message_id},
                )

        for sequence, effect in enumerate(replay.effects):
            at = effect.trade.observed_at
            evidence = {'audit_key': key, 'venue': 'BINANCE_SPOT', 'venue_aggregate_id': effect.trade.sequence,
                        'venue_trade_price': str(effect.trade.price), 'observed_at': at.isoformat(),
                        'late_detection_at': detected.isoformat(), 'execution_evidence': False}
            if effect.kind == 'ACTIVATE':
                if effect.price is not None:
                    rec.entry_activation_price = effect.price
                    rec.entry_activation_late = effect.late_activation
                    evidence.update(activation_price=str(effect.price), late=effect.late_activation)
                self._stage_pending_recommendation_activation(session, rec, {'mode': mode, **evidence}, event_at=at)
                notify(sequence, event_line('▶️', rec.asset, rec.side, f'تفعّلت التوصية عند {face_price(effect.price)} · سُجّل بمراجعة تاريخية'))
            elif effect.kind == 'INVALIDATE':
                self._stage_pending_recommendation_invalidation(session, rec, {'mode': mode, **evidence}, event_at=at)
                notify(sequence, event_line('⛔', rec.asset, rec.side, 'أُبطلت قبل التفعيل · لا دخول ولا نتيجة · سُجّل بمراجعة تاريخية'), operation='CLOSE')
            elif effect.kind == 'TARGET':
                self._stage_recommendation_target(session, rec, effect.target, effect.price, mode,
                                                  evidence=evidence, event_at=at)
                notify(sequence, event_line('✅', rec.asset, rec.side, f'تحقّق الهدف {effect.target} عند {face_price(effect.price)} · سُجّل بمراجعة تاريخية'))
                amount = Decimal(terms['targets'][effect.target - 1]['close_percent'])
                if amount > 0:
                    actual, _, _ = self._stage_recommendation_partial(session, rec, amount, effect.price, mode=mode,
                                                                         evidence=evidence, event_at=at)
                    notify(sequence, self._channel_partial_notice(session, rec, manual=False,
                           closed_share=actual) + ' · سُجّل بمراجعة تاريخية', suffix=':partial')
            else:
                if effect.kind not in ('STOP', 'FINAL_TARGET'):
                    raise ValueError('Unrecognized ordered Spot effect')
                reason = 'SL_HIT' if effect.kind == 'STOP' else 'AUTO_FINAL'
                self._stage_recommendation_close(session, rec, effect.price, reason=reason, mode=mode,
                                                 evidence=evidence, event_at=at)
                notify(sequence, self._channel_total_notice(
                       session, rec, '🛑' if effect.kind == 'STOP' else '🏆',
                       'أُغلقت عند الوقف' if effect.kind == 'STOP' else 'أُغلقت عند الهدف الأخير',
                       historical=True), operation='CLOSE')
        if rec.status != RecommendationStatusEnum.CLOSED:
            raise ValueError('Ordered Spot repair requires a terminal plan')
        session.add(RecommendationEvent(recommendation_id=rec.id, event_type='VERIFIED_ORDERED_SPOT_RECONCILIATION',
                                        event_data={'audit_key': key, 'proof_key': replay.key, 'origin_event_id': origin,
                                                    'eligibility_at': start.isoformat(), 'archives': replay.archives,
                                                    'late_detection_at': detected.isoformat(), 'execution_evidence': False}))
        for channel_id, message_id in destinations:
            self.outbox_service.enqueue_operation(session, rec.id, [channel_id], 'UPDATE', key,
                                                  payload={'ordered_spot_reply_to': message_id})
        return {'status': 'STAGED', 'audit_key': key}

    # --- Recommendation Updates ---

    async def update_sl_for_user_async(self, rec_id: int, user_id: str, new_sl: Decimal, 
                                       db_session: Optional[Session] = None, *, engine_mode: Optional[str] = None,
                                       trailing_point: TrailingPoint | None = None, trailing_state: dict | None = None,
                                       trailing_fence: TrailingRecoveryFence | None = None, trailing_expected_version: int | None = None):
        """`engine_mode` ("TRAILING" or "BREAK_EVEN") is passed only by the strategy engine's own stop moves: a profit-protecting
        stop may sit at or beyond entry (protection_policy.py), so the loss-side rule of a manual edit is skipped for it. Every other
        check (positive finite values, targets, closed trade) still runs. A manual edit never sets it."""
        if db_session is None: 
            with session_scope() as s: 
                return await self.update_sl_for_user_async(rec_id, user_id, new_sl, s, engine_mode=engine_mode,
                                                           trailing_point=trailing_point, trailing_state=trailing_state,
                                                           trailing_fence=trailing_fence, trailing_expected_version=trailing_expected_version)
        
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        if trailing_fence is not None:
            trailing_fence.check_locked(db_session, rec)
        _require_rec_owner(db_session, rec, user_id)
        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')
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

        # A live action still uses the unchanged financial writer. Only certify its
        # checkpoint if the observed index version is still current under the row lock.
        certify = (engine_mode == 'TRAILING' and trailing_point is not None and trailing_state
                   and trailing_state.get('rec_id') == rec.id and trailing_state.get('last_trailing_sl') == str(new_sl)
                   and (trailing_fence is not None or latest_event_id(db_session, rec.id) == trailing_expected_version))
        _sl_mode = engine_mode if engine_mode in _ENGINE_SL_MODES else "MANUAL"
        _info_mode = getattr(db_session, "info", None)
        if isinstance(_info_mode, dict):
            _info_mode["cg_stop_mode"] = _sl_mode
        before = effective_terms(rec)
        rec.stop_loss = new_sl
        # Carry the replaced stop on committed stop edits only:
        # after a restart with no snapshot the first edit's "old" is
        # the origin point, so replay never judges pre-edit prints
        # with the new stop. Engine moves (TRAILING/BREAK_EVEN) are
        # excluded from stop history by design, so their exact
        # event data stays {"new", "mode"} with no "old".
        sl_event_data = {"new": str(new_sl)}
        if _sl_mode not in _ENGINE_SL_MODES:
            sl_event_data["old"] = (
                str(before.get('stop_loss'))
                if before.get('stop_loss') is not None else None)
        durable_data = {**sl_event_data, 'mode': _sl_mode}
        if certify and (trailing_point.market, trailing_point.symbol) == (index_market(rec.market), str(rec.asset).upper()):
            # Assign before the audit lookup can autoflush the recommendation.
            # This piggybacks the checkpoint on the stop's existing row UPDATE.
            rec.trailing_restart_checkpoint = checkpoint_payload(trailing_point, trailing_state, new_sl)
            durable_data['trailing_resume_seq'] = trailing_point.sequence
        # Trailing threshold (owner 18:42): channel card, channel event and
        # analyst private move only at 1.0x from the last notified stop,
        # plus one break-even crossing per strategy version. Every move
        # stays an exact SL_UPDATED record regardless.
        trailing_decision = None
        if _sl_mode == "TRAILING":
            last_notified = None
            be_notified = False
            prior_query_ok = True
            try:
                # No fixed window: the last notified stop may sit behind
                # more than 200 small moves; scan in batches until found
                # so the 1.0x advance is measured from it, not from the
                # previous move. (Analyst private shares this decision.)
                offset = 0
                while last_notified is None:
                    batch = (db_session.query(RecommendationEvent.event_data)
                             .filter_by(recommendation_id=rec.id)
                             .order_by(RecommendationEvent.id.desc())
                             .offset(offset).limit(500).all())
                    if not batch:
                        break
                    for (data,) in batch:
                        notice = data.get('trailing_notice') if isinstance(data, dict) else None
                        if isinstance(notice, dict) and notice.get('notified_stop') is not None:
                            last_notified = notice['notified_stop']
                            be_notified = bool(notice.get('breakeven_notified'))
                            break
                    if len(batch) < 500:
                        break
                    offset += len(batch)
            except Exception:
                prior_query_ok = False
            baseline = last_notified if last_notified is not None else before.get('stop_loss')
            if last_notified is None and baseline is not None:
                base_d, entry_d = _to_decimal(baseline), _to_decimal(rec.entry)
                if base_d is not None and entry_d is not None:
                    be_notified = (base_d >= entry_d if str(rec.side).upper() == 'LONG'
                                   else base_d <= entry_d)
            trailing_decision = trailing_notice_decision(
                rec.side, rec.entry, baseline, new_sl,
                getattr(rec, 'profit_stop_trailing_value', None),
                getattr(rec, 'profit_stop_trailing_unit', None), be_notified)
            if trailing_decision is not None:
                durable_data = {**durable_data, 'trailing_notice': {
                    'notified_stop': str(new_sl),
                    'breakeven_notified': bool(be_notified or trailing_decision == 'breakeven'),
                    'kind': trailing_decision}}
            elif last_notified is None and prior_query_ok and baseline is not None:
                # Legacy trailing strategy with no activation record: pin
                # the baseline once so the threshold can ever be crossed.
                durable_data = {**durable_data, 'trailing_notice': {
                    'notified_stop': str(baseline),
                    'breakeven_notified': bool(be_notified),
                    'kind': 'baseline'}}
        stage_terms_amendment(db_session, rec, before, 'SL_UPDATED')
        move_event = RecommendationEvent(recommendation_id=rec.id, event_type='SL_UPDATED', event_data=durable_data)
        db_session.add(move_event)
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_SL_UPDATED",
            {"stop_loss": new_sl, **sl_event_data},
            mode=_sl_mode,
        )

        if _sl_mode != "TRAILING":
            await self.notify_reply(
                rec.id, event_line('✏️', rec.asset, rec.side,
                    f"عُدّل وقف الخسارة من {face_price(before.get('stop_loss'))} إلى {face_price(new_sl)}"),
                db_session, notice_kind='analyst_edit',
                edits=[{'field': 'stop_loss', 'label': 'عُدّل وقف الخسارة',
                        'before': face_price(before.get('stop_loss')),
                        'after': face_price(new_sl)}])
        elif trailing_decision == 'breakeven':
            await self.notify_reply(rec.id, event_line('🔐', rec.asset, rec.side,
                f"تقدّم الوقف المتحرك إلى التعادل عند {face_price(new_sl)}"), db_session)
        elif trailing_decision == 'progress':
            await self.notify_reply(rec.id, event_line('🔐', rec.asset, rec.side,
                f"تقدّم الوقف المتحرك إلى {face_price(new_sl)}"), db_session)
        await self._commit_and_dispatch(
            db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True,
            card_update=(_sl_mode != "TRAILING" or trailing_decision is not None))
        if trailing_fence is not None:
            # Only the just-committed event advances a replay writer's version.
            trailing_fence.revision = move_event.id
            if certify:
                trailing_fence.sequence = trailing_point.sequence
        return self.repo._to_entity(rec)

    async def update_targets_for_user_async(self, rec_id: int, user_id: str, 
                                            new_targets: List[Dict], db_session: Session):
        """✅ FIXED: Restored validation from v106."""
        rec = self.repo.get_for_update(db_session, rec_id)
        if not rec: 
            raise ValueError("Not found")
        _require_rec_owner(db_session, rec, user_id)
        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')
        if rec.status == RecommendationStatusEnum.CLOSED: 
            raise ValueError("Closed")
        
        targets_validated = [
            {'price': _to_decimal(t['price']), 'close_percent': t.get('close_percent', 0.0)}
            for t in new_targets
        ]
        # The locked event ledger, not the replaceable list, owns a hit slot.
        require_preserved_hit_targets(rec.events, targets_validated)
        try:
            _validate_recommendation_data(
                rec.side, _to_decimal(rec.entry), 
                _to_decimal(rec.stop_loss), targets_validated
            )
            # F-24: only a target EDIT is capped at 100 total. The shared validator is also used by SL and
            # breakeven moves over stored targets, so it must not reject legacy rows that total more.
            precision_error = targets_share_precision_error(targets_validated)
            if precision_error:
                raise ValueError(precision_error)
            if not close_percent_total_is_valid(targets_validated):
                raise ValueError("Targets close percentages must total at most 100.")
        except ValueError as e:
            if str(e) == SHARE_PRECISION_REFUSAL_AR:
                raise  # the declared precision limit reaches the user as written
            raise ValueError(f"Invalid Targets: {e}")
             
        before = effective_terms(rec)
        affected = target_edit_affected_slots(rec.targets, targets_validated)
        rec.targets = [
            {'price': str(t['price']), 'close_percent': t['close_percent']}
            for t in targets_validated
        ]
        # The stored exit contract follows the written shares: a declared
        # remainder (written total below 100) stays open after the final
        # target; an unstated share keeps the D close-at-final rule.
        _remainder = declared_remainder_percent(rec.targets)
        rec.exit_strategy = (ExitStrategyEnum.MANUAL_CLOSE_ONLY
                             if _remainder and _remainder > 0
                             else ExitStrategyEnum.CLOSE_AT_FINAL_TP)
        stage_terms_amendment(db_session, rec, before, "TP_UPDATED")
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="TP_UPDATED",
            event_data={"mode": "MANUAL", "affected_target_slots_v1": affected},
        ))
        await self._sync_tracked_trades_from_recommendation(
            db_session,
            rec,
            "SOURCE_TARGETS_UPDATED",
            {"targets": rec.targets},
            mode="MANUAL",
        )
        
        # ✅ FIXED: Added await (from v106)

        def _targets_text(targets):
            parts = []
            for index, target in enumerate(targets or [], 1):
                price = target.get('price') if isinstance(target, dict) else None
                share = target.get('close_percent') if isinstance(target, dict) else None
                parts.append(f"TP{index} {face_price(price)}"
                             + (f" · Close {face_share(share)}" if face_share(share) else ''))
            return '، '.join(parts)
        await self.notify_reply(
            rec.id, event_line('✏️', rec.asset, rec.side,
                f"عُدّلت الأهداف من {_targets_text(before.get('targets'))} إلى {_targets_text(rec.targets)}"),
            db_session, notice_kind='analyst_edit',
            edits=[{'field': 'targets', 'label': 'عُدّلت الأهداف',
                    'before': _targets_text(before.get('targets')),
                    'after': _targets_text(rec.targets)}])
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
        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')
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
                before = effective_terms(rec)
                entry_before = rec.entry
                rec.entry = new_entry
                stage_terms_amendment(db_session, rec, before, "ENTRY_UPDATED")
                updated = True
        if new_notes is not None:
             rec.notes = new_notes
             updated = True
        
        if updated:
            db_session.add(RecommendationEvent(
                recommendation_id=rec.id, 
                event_type="DATA_UPDATED"
            ))
            # A material field gets its named before/after phrase; a notes
            # change alone is record-only, never a channel event.
            if new_entry is not None and 'entry_before' in locals():
                await self.notify_reply(
                    rec.id, event_line('✏️', rec.asset, rec.side,
                        f"عُدّل الدخول من {face_price(entry_before)} إلى {face_price(new_entry)}"),
                    db_session, notice_kind='analyst_edit',
                    edits=[{'field': 'entry', 'label': 'عُدّل الدخول',
                            'before': face_price(entry_before), 'after': face_price(new_entry)}])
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
        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')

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
        before = effective_terms(rec)
        rec.profit_stop_mode = str(mode).upper()
        rec.profit_stop_active = active
        if price is not None:
            rec.profit_stop_price = price
        if trailing_value is not None:
            rec.profit_stop_trailing_value = trailing_value
            rec.profit_stop_trailing_unit = trailing_unit if trailing_unit in ("percentage", "price_distance") else "legacy_guess"

        # Legacy rows may not have an audit revision for strategy edits. Invalidate the
        # in-row marker here as part of the existing update; an ABA edit cannot revive it.
        if ('TRAILING' in (before['profit_stop_mode'], rec.profit_stop_mode)
                and before != effective_terms(rec)):
            rec.trailing_restart_checkpoint = null()
        stage_terms_amendment(session, rec, before, "PROTECTION_UPDATED")
        if rec.profit_stop_mode == "TRAILING" and active:
            # New strategy version: the activation notice is the last
            # notified stop; break-even already passed is not re-announced.
            _stop_d, _entry_d = _to_decimal(rec.stop_loss), _to_decimal(rec.entry)
            _be = bool(_stop_d is not None and _entry_d is not None and (
                _stop_d >= _entry_d if str(rec.side).upper() == 'LONG' else _stop_d <= _entry_d))
            session.add(RecommendationEvent(
                recommendation_id=rec.id, event_type="PROTECTION_UPDATED",
                event_data={"mode": "TRAILING", "active": True,
                            "trailing_value": str(rec.profit_stop_trailing_value)
                            if rec.profit_stop_trailing_value is not None else None,
                            "trailing_unit": rec.profit_stop_trailing_unit,
                            "trailing_notice": {"notified_stop": str(rec.stop_loss),
                                                "breakeven_notified": _be,
                                                "kind": "activation"}}))
        _strategy_ref = True
        if not active:
            msg = event_line('🔐', rec.asset, rec.side, 'أُلغي إعداد وقف الحماية')
        elif rec.profit_stop_mode == "TRAILING":
            from capitalguard.domain.protection_policy import describe_trailing_ar
            _value_phrase = ' · ' + describe_trailing_ar(
                getattr(rec, 'profit_stop_trailing_value', None), rec.side,
                unit=getattr(rec, 'profit_stop_trailing_unit', None))
            msg = event_line('🔐', rec.asset, rec.side,
                             f'فُعّل الوقف المتحرك عند {face_price(rec.stop_loss)}' + _value_phrase)
            _strategy_ref = False
        else:
            msg = event_line('🔒', rec.asset, rec.side, 'عُدّل إعداد وقف الحماية · السجل محدّث')
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(rec.id, msg, session, show_ref=_strategy_ref)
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
        pre = db_session.query(Recommendation.asset, Recommendation.market, Recommendation.native_order_kind).filter(
            Recommendation.id == rec_id).first()
        if pre and getattr(pre, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')
        pre_asset, pre_market = (pre[0], pre[1]) if pre else (None, None)
        be_price = await self._fetch_breakeven_price(pre_asset, pre_market or "Futures")

        rec = self.repo.get_for_update(db_session, rec_id)
        if rec:
            _require_rec_owner(db_session, rec, user_id)
        if not rec or rec.status != RecommendationStatusEnum.ACTIVE:
            raise ValueError("Only ACTIVE trades.")
        if getattr(rec, 'native_order_kind', None) == 'PLAN':
            raise ValueError('Structured plan terms are immutable after their reviewed acceptance.')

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
        before = effective_terms(rec)
        rec.stop_loss = new_sl
        _info_mode = getattr(db_session, "info", None)
        if isinstance(_info_mode, dict):
            _info_mode["cg_stop_mode"] = "BREAK_EVEN"
        stage_terms_amendment(db_session, rec, before, "BREAK_EVEN")
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id,
            event_type="SL_UPDATED",
            event_data={"reason": "BreakEven", "new": str(new_sl),
                        "old": str(before.get('stop_loss'))
                        if before.get('stop_loss') is not None else None,
                        "mode": "MANUAL"}
        ))
        
        # ✅ FIXED: Added await (from v106)
        await self.notify_reply(rec.id, event_line('🔒', rec.asset, rec.side,
            f'نُقل الوقف إلى التعادل عند {face_price(new_sl)}'), db_session)
        await self._commit_and_dispatch(db_session, rec, rebuild_alerts=True, post_commit_notify_nonfatal=True)
        return self.repo._to_entity(rec)

    # --- Event Processors (System) ---

    @staticmethod
    def _stage_recommendation_target(session, rec, index, price, mode, evidence=None, event_at=None):
        session.add(RecommendationEvent(recommendation_id=rec.id, event_type=f'TP{index}_HIT',
                                        event_data={'price': float(price), 'mode': mode, **(evidence or {})},
                                        **({'event_timestamp': event_at} if event_at is not None else {})))

    async def process_tp_hit_event(self, item_id: int, target_index: int, price: Decimal, *, venue_crossing: ScalarCrossing | None = None,
                                   trailing_fence: TrailingRecoveryFence | None = None, expected_terms=None,
                                   _stuck_recovery: bool = False):
        # An unusable price cannot produce an ordinary target event:
        # refuse it before any session is opened. Proven stuck
        # recovery is a separate internal path (the stop/protection
        # writers that already read the stored final-target evidence
        # under lock); it settles at the recorded/written price, and
        # the ordinary guard below still applies if no stuck row is
        # actually there.
        if not _stuck_recovery and (
                not isinstance(price, Decimal) or not price.is_finite()
                or price <= 0):
            raise ValueError("Exit price invalid.")
        with session_scope() as s:
            rec_orm = self.repo.get_for_update(s, item_id)
            if not rec_orm or rec_orm.status != RecommendationStatusEnum.ACTIVE:
                return

            event_type = f"TP{target_index}_HIT"
            recorded = next((e for e in rec_orm.events if e.event_type == event_type), None)
            if recorded is not None:
                # Locked legacy settlement first, before any newer
                # stop/target judgement and whatever the repeat
                # callback's price is: the final target is already
                # recorded and the stored open size is 0.00, yet the
                # row stayed ACTIVE. One FINAL_CLOSE at the recorded
                # hit price (else the written final level), followers
                # synced by their own evidence, never a duplicate
                # target/partial, never a declared remainder settled
                # away. With neither price provable the explicit
                # unproven state is saved — no guessed result, and no
                # silent ACTIVE 0.00.
                stuck = self._stuck_final_evidence(
                    rec_orm.targets, rec_orm.events, rec_orm.open_size_percent)
                if stuck is not None and stuck[0] == target_index:
                    if trailing_fence is not None:
                        trailing_fence.check_locked(s, rec_orm)
                    settle_price = stuck[1]
                    if settle_price is None:
                        if self._record_settlement_unproven(
                                s, rec=rec_orm, index=target_index):
                            await self._commit_and_dispatch(
                                s, rec_orm, rebuild_alerts=False)
                        return
                    analyst_uid = str(rec_orm.analyst.telegram_user_id) if rec_orm.analyst else None
                    reason = ("PARTIAL_FINAL" if any(e.event_type == "PARTIAL" for e in rec_orm.events)
                              else "AUTO_FINAL")
                    removals = []
                    if getattr(rec_orm, 'native_order_kind', None) == 'PLAN':
                        # Only fully matching final-target proof may
                        # close: same revision as the row, same price
                        # as the recorded settle price, same target,
                        # the written final share, and a result
                        # contract that recomputes exactly from the
                        # evidenced exits. Proof from an older
                        # revision, at another price, or without a
                        # result basis/weighted return is not proof
                        # for this row — the explicit unproven state
                        # is saved instead, with no FINAL_CLOSE and
                        # no foreign return stamped with the current
                        # revision.
                        def _written_level(index):
                            targets = rec_orm.targets or []
                            if not 1 <= index <= len(targets):
                                return None
                            target = targets[index - 1]
                            if not isinstance(target, dict):
                                return None
                            level = (_to_decimal(target.get('price')),
                                     _to_decimal(target.get('close_percent')))
                            return level if (level[0] > 0
                                             and 0 < level[1] <= 100) else None

                        def _matching_plan_proof(event):
                            data = event.event_data
                            if event.event_type != 'PARTIAL' or not isinstance(data, dict):
                                return None
                            # Every stated target identity must be
                            # the integer target itself, on the
                            # proof row and on the recorded hit
                            # alike: true/1.0/"1" never equals 1,
                            # exactly as the recovery ledger rules.
                            _hit_data = (recorded.event_data
                                         if isinstance(
                                             recorded.event_data, dict)
                                         else {})
                            _hit_effect = _hit_data.get('plan_effect')
                            _hit_identities = [
                                _hit_data.get('target_index'),
                                _hit_data.get('target'),
                                (_hit_effect.get('target')
                                 if isinstance(_hit_effect, dict)
                                 else None)]
                            if any(type(_identity) is not int
                                   or _identity != target_index
                                   for _identity in _hit_identities
                                   if _identity is not None):
                                return None
                            if any(type(_identity) is not int
                                   or _identity != target_index
                                   for _identity in (
                                       data.get('target_index'),
                                       data.get('target'))
                                   if _identity is not None):
                                return None
                            effect = data.get('plan_effect')
                            revision = data.get('revision')
                            written = _written_level(target_index)
                            if (data.get('mode') != 'NATIVE_PLAN'
                                    or not isinstance(revision, str)
                                    or not revision
                                    or revision != rec_orm.native_acceptance_revision
                                    or not isinstance(effect, dict)
                                    or effect.get('kind') != 'TARGET'
                                    or type(effect.get('target')) is not int
                                    or effect.get('target') != target_index
                                    or written is None
                                    # Share and price must match the
                                    # written final level exactly: a
                                    # 1% proof never settles a target
                                    # whose written share is 99.999%.
                                    or written[0] != settle_price
                                    or _to_decimal(effect.get('close_share')) != written[1]
                                    or _to_decimal(data.get('price')) != settle_price
                                    or _to_decimal(effect.get('price')) != settle_price
                                    or data.get('result_basis') != 'WEIGHTED_EXITS'):
                                return None
                            # Any share the proof itself restates must
                            # agree with the effect share, and a stated
                            # remaining size must be the stored 0.00
                            # this stuck row already carries. The
                            # lifecycle share is checked below against
                            # the partial writer's own stored-scale
                            # amount, which may sit a dust step below
                            # the written share (33.33 recorded for a
                            # written 33.333% final target).
                            for _key in ('original_close_percent',
                                         'remaining_close_percent'):
                                if (data.get(_key) is not None
                                        and _to_decimal(data.get(_key)) != written[1]):
                                    return None
                            if (data.get('notice_remaining_pct') is not None
                                    and _to_decimal(
                                        data.get('notice_remaining_pct')) != 0):
                                return None
                            weighted_raw = data.get('weighted_price_return_pct')
                            if not isinstance(weighted_raw, str):
                                return None
                            try:
                                weighted = Decimal(weighted_raw)
                            except InvalidOperation:
                                return None
                            entry_basis = _to_decimal(data.get('entry_basis'))
                            funded_share = _to_decimal(data.get('funded_share'))
                            if (not weighted.is_finite()
                                    or weighted.copy_abs() >= Decimal('1e22')
                                    or weighted != quantize_native_return(weighted)
                                    or entry_basis <= 0
                                    or not 0 < funded_share <= 100):
                                return None
                            # Result contract consistency: recompute
                            # the weighted return from every evidenced
                            # current-revision plan exit. Each exit
                            # must match its written level, no target
                            # may repeat, the proof must be the last
                            # evidenced exit, and the exits must
                            # account for the whole position — a
                            # return that does not follow from the
                            # evidenced shares/prices/entry basis is
                            # not proof.
                            # The basis/funded are bound to the
                            # documented fills: the last fill before
                            # the first exit fixes them (no leg
                            # fills after exits begin), so a final
                            # proof restating another basis/funded
                            # than the fills is conflicting proof
                            # even when every exit agrees with it.
                            _ordered = sorted(rec_orm.events,
                                              key=lambda e: e.id or 0)
                            # Every recorded target hit used in this
                            # settlement, not only the final one:
                            # each TPn hit's stated identities must
                            # be the integer n itself.
                            for _ev in _ordered:
                                if _is_malformed_tp_hit(_ev.event_type):
                                    # Malformed hit name (TP²_HIT,
                                    # TP0_HIT, TP01_HIT): unproven,
                                    # never a crash, never skipped.
                                    return None
                                _hit_index = _tp_hit_index(_ev.event_type)
                                if _hit_index is None:
                                    continue
                                if _hit_index > len(
                                        rec_orm.targets or []):
                                    # Out-of-range index (TP99_HIT
                                    # beside a two-target plan):
                                    # unproven, never ignored.
                                    return None
                                _hit_data = _ev.event_data
                                if not isinstance(_hit_data, dict):
                                    return None
                                _hit_effect = _hit_data.get('plan_effect')
                                _identities = [
                                    _hit_data.get('target_index'),
                                    _hit_data.get('target'),
                                    (_hit_effect.get('target')
                                     if isinstance(_hit_effect, dict)
                                     else None)]
                                if any(type(_identity) is not int
                                       or _identity != _hit_index
                                       for _identity in _identities
                                       if _identity is not None):
                                    return None
                            _first_exit_id = next(
                                (_ev.id for _ev in _ordered
                                 if _ev.event_type == 'PARTIAL'), None)
                            # The fill is verified against the plan
                            # itself, not merely present: its leg
                            # must be a leg of this plan, its price
                            # a price that leg permits (a buy-limit
                            # leg at 1900 never fills at 2000), and
                            # the entry basis / funded share are
                            # derived from the proven fills before
                            # the first exit — a recorded basis that
                            # does not follow from the fill prices
                            # (1880 fill, 1900 basis) is conflicting
                            # proof, however consistently the exits
                            # restate it. Recovery therefore needs
                            # the trusted plan terms themselves, in
                            # the canonical form the writer stored,
                            # with fills and exits of this same
                            # revision proving against them: with
                            # the terms absent or untrusted, leg
                            # weights and permitted prices are
                            # unknown — two fills at 1900/1880 could
                            # restate any basis between them, and a
                            # 2000 fill could pass unchecked — so
                            # there is no close and no return.
                            from capitalguard.domain.entry_plan import (
                                EntryPlan)
                            _terms = getattr(
                                rec_orm, 'entry_plan_terms', None)
                            if not isinstance(_terms, dict):
                                return None
                            try:
                                _plan = EntryPlan.from_terms(
                                    _terms['legs'],
                                    _terms['close_interval_ms'],
                                    _terms['close_inclusive'])
                            except (ArithmeticError, KeyError, TypeError,
                                    ValueError):
                                return None
                            if _plan.as_terms() != _terms:
                                return None
                            _fills = []
                            _filled_legs = {}
                            _fill_ids = set()
                            _last_fill_position = None
                            _derived_basis = None
                            _derived_funded = None
                            for _ev in _ordered:
                                if _ev.event_type not in (
                                        'ACTIVATED', 'ENTRY_LEG_FILLED'):
                                    continue
                                _data = _ev.event_data
                                if not isinstance(_data, dict):
                                    continue
                                _effect = _data.get('plan_effect')
                                if (_data.get('mode') != 'NATIVE_PLAN'
                                        and not isinstance(_effect, dict)):
                                    continue
                                # A documented fill is a FILL effect
                                # of this revision: a target/stop
                                # effect (or no effect) recorded as
                                # the activation, a foreign revision,
                                # a fill after exits began, or a fill
                                # with no usable basis/funded is
                                # conflicting proof, never skipped.
                                # No fill at all is likewise unproven:
                                # exits alone never prove entry.
                                if (_data.get('mode') != 'NATIVE_PLAN'
                                        or not isinstance(_effect, dict)
                                        or _effect.get('kind') != 'FILL'
                                        or any(_data.get(_key) is not None
                                               for _key in (
                                                   'target_index',
                                                   'target',
                                                   'result_basis',
                                                   'weighted_price_return_pct',
                                                   'last_exit_basis',
                                                   'last_exit_price_return_pct'))):
                                    return None
                                if (_data.get('revision') != revision
                                        or (_first_exit_id is not None
                                            and (_ev.id or 0)
                                            > _first_exit_id)
                                        or _to_decimal(
                                            _data.get('entry_basis')) <= 0
                                        or not 0 < _to_decimal(
                                            _data.get('funded_share')) <= 100
                                        or (_data.get('notice_remaining_pct')
                                            is not None
                                            and _to_decimal(_data.get(
                                                'notice_remaining_pct'))
                                            != 100)):
                                    return None
                                # The writer stages the first fill as
                                # the activation and later leg fills
                                # as ENTRY_LEG_FILLED, in effect order.
                                if _ev.event_type != (
                                        'ACTIVATED' if not _fills
                                        else 'ENTRY_LEG_FILLED'):
                                    return None
                                _leg = _effect.get('leg')
                                if (type(_leg) is not int
                                        or _leg in _filled_legs
                                        or not 0 <= _leg < len(_plan.legs)
                                        or _effect.get('target') is not None
                                        or _effect.get(
                                            'close_share') is not None
                                        or _effect.get('unfilled_at_stop')
                                        or _effect.get(
                                            'stop_exception') is not None
                                        or _effect.get(
                                            'final_candle') is not None
                                        or (_data.get(
                                            'cancelled_entry_legs')
                                            not in (None, []))):
                                    return None
                                _position = _effect.get('position')
                                if _position is not None:
                                    if (type(_position) is not int
                                            or (_last_fill_position
                                                is not None
                                                and _position
                                                <= _last_fill_position)):
                                        return None
                                    _last_fill_position = _position
                                _effect_id = _effect.get('id')
                                if _effect_id is not None:
                                    if (not isinstance(_effect_id, str)
                                            or not _effect_id
                                            or _effect_id in _fill_ids):
                                        return None
                                    _fill_ids.add(_effect_id)
                                _effect_price = _effect.get('price')
                                _data_price = _data.get('price')
                                if (_effect_price is not None
                                        and _data_price is not None
                                        and _to_decimal(_effect_price)
                                        != _to_decimal(_data_price)):
                                    return None
                                _fill_price = _to_decimal(
                                    _effect_price
                                    if _effect_price is not None
                                    else _data_price)
                                if (_fill_price <= 0
                                        or not _plan.legs[_leg]
                                        .permits_fill_price(_fill_price)):
                                    return None
                                _filled_legs[_leg] = _fill_price
                                _derived_funded = sum(
                                    _plan.legs[_index].share
                                    for _index in _filled_legs)
                                _derived_basis = sum(
                                    _plan.legs[_index].share * _price
                                    for _index, _price
                                    in _filled_legs.items()
                                ) / _derived_funded
                                if (_to_decimal(
                                        _data.get('entry_basis'))
                                        != _derived_basis
                                        or _to_decimal(
                                            _data.get('funded_share'))
                                        != _derived_funded):
                                    return None
                                _fills.append(_data)
                            if not _fills:
                                return None
                            _last_fill = _fills[-1]
                            if (_to_decimal(_last_fill.get('entry_basis'))
                                    != entry_basis
                                    or _to_decimal(_last_fill.get(
                                        'funded_share')) != funded_share):
                                return None
                            if (_derived_basis != entry_basis
                                    or _derived_funded != funded_share):
                                return None
                            exits = []
                            seen_targets = set()
                            _seen_effect_ids = set(_fill_ids)
                            _last_effect_position = _last_fill_position
                            last_exit_event_id = None
                            for _ev in sorted(rec_orm.events,
                                              key=lambda e: e.id or 0):
                                if _ev.event_type != 'PARTIAL':
                                    continue
                                _data = _ev.event_data
                                # A partial outside this revision's
                                # evidenced exits is a conflicting
                                # allocation, never silently ignored
                                # while the rest recomputes to 100%.
                                if (not isinstance(_data, dict)
                                        or _data.get('mode') != 'NATIVE_PLAN'
                                        or _data.get('revision') != revision):
                                    return None
                                _effect = _data.get('plan_effect')
                                if (not isinstance(_effect, dict)
                                        or _effect.get('kind') != 'TARGET'
                                        or type(_effect.get('target')) is not int
                                        or _effect.get('target') in seen_targets):
                                    return None
                                if any(type(_identity) is not int
                                       or _identity != _effect['target']
                                       for _identity in (
                                           _data.get('target_index'),
                                           _data.get('target'))
                                       if _identity is not None):
                                    return None
                                # One ordered effect sequence: exit
                                # positions follow the fills and each
                                # other, effect ids never repeat.
                                _position = _effect.get('position')
                                if _position is not None:
                                    if (type(_position) is not int
                                            or (_last_effect_position
                                                is not None
                                                and _position
                                                <= _last_effect_position)):
                                        return None
                                    _last_effect_position = _position
                                _effect_id = _effect.get('id')
                                if _effect_id is not None:
                                    if (not isinstance(_effect_id, str)
                                            or not _effect_id
                                            or _effect_id
                                            in _seen_effect_ids):
                                        return None
                                    _seen_effect_ids.add(_effect_id)
                                _level = _written_level(_effect['target'])
                                if (_level is None
                                        or _to_decimal(_effect.get('price')) != _level[0]
                                        or _to_decimal(_effect.get('close_share')) != _level[1]
                                        or _to_decimal(_data.get('price')) != _level[0]):
                                    return None
                                # Every exit, not only the final
                                # candidate: the entry basis and
                                # funded share are fixed once exits
                                # begin (no leg fills after the first
                                # exit), so a basis/funded change
                                # between exits is conflicting proof,
                                # never a new basis for the return.
                                # Share fields restated in any exit
                                # must likewise agree with its written
                                # level, lifecycle at the partial
                                # writer's stored-scale amount.
                                if (_to_decimal(_data.get('entry_basis'))
                                        != entry_basis
                                        or _to_decimal(_data.get('funded_share'))
                                        != funded_share):
                                    return None
                                for _key in ('original_close_percent',
                                             'remaining_close_percent',
                                             'amount', 'close_share',
                                             'close_percent'):
                                    if (_data.get(_key) is not None
                                            and _to_decimal(_data.get(_key))
                                            != _level[1]):
                                        return None
                                _commit = _data.get('scalar_target_commit')
                                if isinstance(_commit, dict):
                                    _stored_before_commit = (
                                        stored_open_after_shares(
                                            Decimal(100),
                                            [row['pct'] for row in exits]))
                                    if ((_commit.get(
                                            'declared_close_percent')
                                            is not None
                                            and _to_decimal(_commit.get(
                                                'declared_close_percent'))
                                            != _level[1])
                                            or (_commit.get(
                                                'partial_close_percent')
                                                is not None
                                                and (_stored_before_commit
                                                     is None
                                                     or _to_decimal(
                                                         _commit.get(
                                                             'partial_close_percent'))
                                                     != min(
                                                         _level[1],
                                                         _stored_before_commit)))):
                                        return None
                                if _data.get('lifecycle_close_percent') is not None:
                                    _stored_before = stored_open_after_shares(
                                        Decimal(100),
                                        [row['pct'] for row in exits])
                                    if (_stored_before is None
                                            or _to_decimal(_data.get(
                                                'lifecycle_close_percent'))
                                            != min(_level[1], _stored_before)):
                                        return None
                                for _key in ('notice_remaining_pct',
                                             'remaining_open_size_percent'):
                                    if _data.get(_key) is not None:
                                        _stored_after = (
                                            stored_open_after_shares(
                                                Decimal(100),
                                                [row['pct'] for row in exits]
                                                + [_level[1]]))
                                        if (_stored_after is None
                                                or _to_decimal(_data.get(_key))
                                                != _stored_after):
                                            return None
                                # The result classification and its
                                # values at every step must match the
                                # exits ledger up to that exit, as
                                # the plan writer records them: an
                                # incomplete prefix (first 50% exit)
                                # is EXITS_INCOMPLETE with no weighted
                                # value, never WEIGHTED_EXITS; only a
                                # complete ledger carries the weighted
                                # return, recomputed on the same basis.
                                _prefix = exits + [{'price': _level[0],
                                                    'pct': _level[1]}]
                                _prefix_result = position_result(
                                    entry_basis, rec_orm.side, _prefix)
                                if (_data.get('result_basis')
                                        != _prefix_result['basis']):
                                    return None
                                _raw = _data.get(
                                    'weighted_price_return_pct')
                                if _prefix_result['basis'] != 'WEIGHTED_EXITS':
                                    if _raw is not None:
                                        return None
                                else:
                                    try:
                                        _stated = (Decimal(_raw)
                                                   if isinstance(_raw, str)
                                                   else None)
                                    except InvalidOperation:
                                        return None
                                    _expected = _expected_plan_weighted(
                                        _data, entry_basis, rec_orm.side, _prefix, funded_share)
                                    if _expected is None:
                                        return None
                                    if (_stated is None
                                            or not _stated.is_finite()
                                            or quantize_native_return(_expected) != _stated):
                                        return None
                                if (_data.get('last_exit_basis') is not None
                                        and _data.get(
                                            'last_exit_price_return_pct')
                                        is None):
                                    return None
                                if _data.get('last_exit_price_return_pct') is not None:
                                    _raw = _data.get(
                                        'last_exit_price_return_pct')
                                    try:
                                        _stated = (Decimal(_raw)
                                                   if isinstance(_raw, str)
                                                   else None)
                                    except InvalidOperation:
                                        return None
                                    if (_data.get('last_exit_basis') is not None
                                            and _data.get('last_exit_basis')
                                            != 'LAST_EXIT_ONLY'):
                                        return None
                                    if (_stated is None
                                            or not _stated.is_finite()
                                            or quantize_native_return(
                                                price_return_pct(
                                                    entry_basis, _level[0],
                                                    rec_orm.side)) != _stated):
                                        return None
                                seen_targets.add(_effect['target'])
                                exits.append({'price': _level[0],
                                              'pct': _level[1]})
                                last_exit_event_id = _ev.id
                            if (not exits or target_index not in seen_targets
                                    or last_exit_event_id != event.id):
                                return None
                            if data.get('lifecycle_close_percent') is not None:
                                # The partial writer records
                                # min(written share, stored open
                                # before it): exactly that amount,
                                # dust step included, or conflict.
                                _stored_before = stored_open_after_shares(
                                    Decimal(100),
                                    [row['pct'] for row in exits[:-1]])
                                if (_stored_before is None
                                        or _to_decimal(data.get(
                                            'lifecycle_close_percent'))
                                        != min(written[1], _stored_before)):
                                    return None
                            result = position_result(
                                entry_basis, rec_orm.side, exits)
                            _expected = _expected_plan_weighted(
                                data, entry_basis, rec_orm.side, exits, funded_share)
                            if (result['basis'] != 'WEIGHTED_EXITS'
                                    or _expected is None
                                    or quantize_native_return(_expected) != weighted):
                                return None
                            if data.get('last_exit_basis') is not None:
                                if data.get('last_exit_basis') != 'LAST_EXIT_ONLY':
                                    return None
                                last_raw = data.get('last_exit_price_return_pct')
                                try:
                                    last = Decimal(last_raw)
                                except (InvalidOperation, TypeError):
                                    return None
                                if (not isinstance(last_raw, str)
                                        or quantize_native_return(
                                            result['last_exit_price_return_pct']) != last):
                                    return None
                            return data, effect

                        # Exactly one current-revision final-target
                        # candidate, fully matching. A conflicting
                        # candidate is never skipped in favour of an
                        # earlier one: conflict means unproven.
                        _candidates = [
                            _event for _event in sorted(
                                rec_orm.events, key=lambda e: e.id or 0)
                            if _event.event_type == 'PARTIAL'
                            and isinstance(_event.event_data, dict)
                            and _event.event_data.get('mode') == 'NATIVE_PLAN'
                            and _event.event_data.get('revision')
                            == rec_orm.native_acceptance_revision
                            and isinstance(
                                _event.event_data.get('plan_effect'), dict)
                            and _event.event_data['plan_effect'].get('kind')
                            == 'TARGET'
                            and _event.event_data['plan_effect'].get('target')
                            == target_index]
                        _proof_event = None
                        _proof = plan_effect = None
                        if len(_candidates) == 1:
                            _matched = _matching_plan_proof(_candidates[0])
                            if _matched is not None:
                                _proof_event = _candidates[0]
                                _proof, plan_effect = _matched
                        if _proof_event is None:
                            if self._record_settlement_unproven(
                                    s, rec=rec_orm, index=target_index):
                                await self._commit_and_dispatch(
                                    s, rec_orm, rebuild_alerts=False)
                            return
                        # Matching final proof carries its own
                        # revision and result contract into
                        # FINAL_CLOSE, as the native result reader
                        # requires.
                        _detail = {'plan_effect': plan_effect,
                                   'settlement': 'STUCK_FINAL_TARGET',
                                   'price': str(settle_price),
                                   'revision': _proof['revision']}
                        for _key in ('result_basis', 'weighted_price_return_pct',
                                     'last_exit_basis',
                                     'last_exit_price_return_pct', 'entry_basis',
                                     'funded_share', 'notice_remaining_pct'):
                            if _proof.get(_key) is not None:
                                _detail[_key] = _proof[_key]
                        _detail['original_close_percent'] = plan_effect['close_share']
                        _detail['remaining_close_percent'] = plan_effect['close_share']
                        close_data = self._stage_recommendation_close(
                            s, rec_orm, settle_price, reason=reason,
                            mode='NATIVE_PLAN', evidence=_detail)
                        await self._sync_tracked_trades_from_recommendation(
                            s, rec_orm, "SOURCE_CLOSED", close_data,
                            mode="NATIVE_PLAN", pending_removals=removals)
                        removals.append(("recommendation", rec_orm.id))
                        await self.notify_reply(
                            rec_orm.id,
                            event_line('🏆', rec_orm.asset, rec_orm.side,
                                       'أُغلقت عند الهدف الأخير'),
                            s, operation="CLOSE")
                    elif getattr(rec_orm, 'native_order_kind', None) in ('BREAKOUT', 'LIMIT'):
                        # Native writer under the same lock: FINAL_CLOSE
                        # carries NATIVE_<kind>, the acceptance revision
                        # and the weighted result basis, never the
                        # scalar AUTO/MANUAL writer.
                        kind = rec_orm.native_order_kind
                        revision = rec_orm.native_acceptance_revision
                        # Shared settlement ledger (same builder as
                        # native recovery): the recorded final exit is
                        # counted once and no unevidenced arithmetic
                        # remainder is appended.
                        ledger = self._stuck_settlement_ledger(
                            rec_orm.targets, rec_orm.events, target_index,
                            settle_price, revision=revision,
                            native_mode=f'NATIVE_{kind}')
                        if not ledger['proven']:
                            # Hit price alone proves no share, and a
                            # documented exit at another price proves
                            # no remainder at this one: explicit
                            # unproven state once, still ACTIVE, no
                            # FINAL_CLOSE and no weighted return.
                            if self._record_settlement_unproven(
                                    s, rec=rec_orm, index=target_index):
                                await self._commit_and_dispatch(
                                    s, rec_orm, rebuild_alerts=False)
                            return
                        exits = ledger['exits']
                        written_share = ledger['final_share']
                        reason = ledger['reason']
                        result = position_result(
                            effective_entry(rec_orm), rec_orm.side, exits)
                        detail = {'revision': revision,
                                  'settlement': 'STUCK_FINAL_TARGET',
                                  'price': str(settle_price),
                                  'remaining_close_percent': str(written_share),
                                  'original_close_percent': str(written_share),
                                  'result_basis': result['basis'],
                                  'entry_basis': str(effective_entry(rec_orm)),
                                  'last_exit_basis': 'LAST_EXIT_ONLY'}
                        if result.get('last_exit_price_return_pct') is not None:
                            detail['last_exit_price_return_pct'] = str(
                                quantize_native_return(result['last_exit_price_return_pct']))
                        if result.get('weighted_price_return_pct') is not None:
                            detail['weighted_price_return_pct'] = str(
                                quantize_native_return(result['weighted_price_return_pct']))
                        close_data = self._stage_recommendation_close(
                            s, rec_orm, settle_price, reason=reason,
                            mode=f'NATIVE_{kind}', evidence=detail)
                        await self._sync_tracked_trades_from_recommendation(
                            s, rec_orm, "SOURCE_CLOSED", close_data,
                            mode=f'NATIVE_{kind}', defer_index=True,
                            pending_removals=removals)
                        removals.append(("recommendation", rec_orm.id))
                        await self.notify_reply(
                            rec_orm.id,
                            event_line('🏆', rec_orm.asset, rec_orm.side,
                                       'أُغلقت عند الهدف الأخير'),
                            s, operation="CLOSE")
                    else:
                        await self.close_recommendation_async(
                            rec_orm.id, analyst_uid, settle_price, s, reason,
                            rebuild_alerts=False, _pending_removals=removals)
                    await self._commit_and_dispatch(s, rec_orm, rebuild_alerts=False)
                    if self.alert_service is not None:
                        for kind, removal_id in removals:
                            await self.alert_service.remove_single_trigger(kind, removal_id)
                return
            if getattr(rec_orm, 'native_order_kind', None) == 'PLAN':
                return
            # An unusable price cannot produce a new target event.
            if not isinstance(price, Decimal) or not price.is_finite() \
                    or price <= 0:
                raise ValueError("Exit price invalid.")
            current = scalar_target_terms(rec_orm.targets, rec_orm.events).candidate(target_index)
            if current is None or current.level[0] != price or (expected_terms is not None and current != expected_terms):
                return False
            if trailing_fence is not None:
                trailing_fence.check_locked(s, rec_orm)

            _raw_share = rec_orm.targets[target_index - 1].get('close_percent')
            close_percent = _to_decimal(_raw_share)
            analyst_uid = str(rec_orm.analyst.telegram_user_id) if rec_orm.analyst else None
            actual = self._recommendation_partial_amount(rec_orm, close_percent) if analyst_uid and close_percent > 0 else Decimal(0)
            declared = current.level[1]
            declared = str(declared) if isinstance(declared, Decimal) and 0 <= declared <= 100 else None
            venue_crossing = _scoped_scalar_crossing(rec_orm, venue_crossing)
            self._stage_recommendation_target(s, rec_orm, target_index, price, "AUTO", evidence={
                **scalar_crossing_fields(venue_crossing),
                'scalar_target_commit': {'price': str(price), 'declared_close_percent': declared,
                                         'partial_close_percent': str(actual)},
            })
            # Declared remainder contract: written shares totalling below
            # 100 leave the declared remainder open after the final target
            # (the creation promise). An unstated share is a different
            # contract (D): its remainder closes at the final target.
            # The notice is derived from the stored result of this very
            # transaction, never from the written remainder alone: a
            # legacy 99.999% share stores a 0.00 remainder and closes, so
            # its 0.001% is never promised open; a stored 0.01% remainder
            # is promised as the stored 0.01%, as written nowhere.
            remainder = declared_remainder_percent(rec_orm.targets)
            declared_remainder = remainder if remainder and remainder > 0 else None
            partial_will_run = bool(analyst_uid and close_percent > 0)
            stored_after = (stored_open_after_shares(rec_orm.open_size_percent, [actual])
                            if partial_will_run
                            else _to_decimal(rec_orm.open_size_percent))
            will_close = bool(
                (current.final and declared_remainder is None
                 and rec_orm.exit_strategy == ExitStrategyEnum.CLOSE_AT_FINAL_TP)
                or dust_close_applies(stored_after, rec_orm.targets))
            if current.final and declared_remainder is not None and stored_after is None:
                remainder_notice = ' · لا وعد ببقية مفتوحة بعد الأهداف'
            elif current.final and declared_remainder is not None and will_close:
                remainder_notice = (
                    f' · البقية المعلنة {face_share(declared_remainder)} لا تبقى مفتوحة؛ '
                    f'الحجم المحفوظ بعد الهدف {face_share(stored_after)} وتُغلق التوصية')
            elif current.final and declared_remainder is not None and partial_will_run:
                remainder_notice = (
                    f' · البقية المحفوظة {face_share(stored_after)} تبقى مفتوحة بعد الأهداف')
            elif current.final and declared_remainder is not None and close_percent <= 0:
                remainder_notice = (
                    f' · البقية المحفوظة {face_share(stored_after)} تبقى مفتوحة بعد الأهداف')
            elif current.final and declared_remainder is not None:
                # No partial will run (no analyst to authorise it): the row
                # stays open, but no remainder amount is promised.
                remainder_notice = ' · تبقى التوصية مفتوحة بعد الأهداف'
            else:
                remainder_notice = ''
            await self.notify_reply(
                rec_orm.id,
                event_line('✅', rec_orm.asset, rec_orm.side,
                           f'تحقّق الهدف {target_index} عند {face_price(price)}'
                           + (' · الحصة غير مذكورة؛ تُغلق البقية عند الهدف الأخير'
                              if _raw_share is None and current.final
                              and rec_orm.exit_strategy == ExitStrategyEnum.CLOSE_AT_FINAL_TP
                              else ' · الحصة غير مذكورة، لا إغلاق جزئي' if _raw_share is None
                              else remainder_notice
                              if remainder_notice
                              else ' · لا إغلاق' if close_percent <= 0 else '')
                           + (' · سُجّل بمراجعة تاريخية'
                              if getattr(venue_crossing, 'source', None) == 'ORDERED_REPLAY_AGGTRADE' else '')),
                db_session=s, defer_commit=True,
                **({'measure_pickup': True} if venue_crossing is not None
                   and venue_crossing.source == 'LIVE_AGGTRADE' else {}),
            )

            removals = []
            if analyst_uid and close_percent > 0:
                await self.partial_close_async(
                    rec_orm.id, analyst_uid, close_percent, price, s, triggered_by="AUTO",
                    _pending_removals=removals,
                    **({"venue_crossing": venue_crossing} if venue_crossing is not None else {}),
                )

            should_close = (rec_orm.exit_strategy == ExitStrategyEnum.CLOSE_AT_FINAL_TP
                            and current.final and declared_remainder is None)
            if (should_close or dust_close_applies(rec_orm.open_size_percent, rec_orm.targets)) and rec_orm.status == RecommendationStatusEnum.ACTIVE:
                await self.close_recommendation_async(
                    rec_orm.id, analyst_uid, price, s, "AUTO_FINAL", rebuild_alerts=False, _pending_removals=removals,
                    **({"venue_crossing": venue_crossing} if venue_crossing is not None else {}),
                )
            # The existing lock covers the hit, its authorised exits and their outbox rows.
            await self._commit_and_dispatch(s, rec_orm, rebuild_alerts=False)
            if self.alert_service is not None:
                for kind, item_id in removals:
                    await self.alert_service.remove_single_trigger(kind, item_id)

    async def process_sl_hit_event(self, item_id: int, price: Decimal):
         # Stored final-target evidence settles before a newer stop:
         # a stuck ACTIVE 0.00 row never closes SL_HIT at the stop.
         with session_scope() as s:
             rec = self.repo.get_for_update(s, item_id)
             if rec and rec.status == RecommendationStatusEnum.ACTIVE:
                 stuck = self._stuck_final_evidence(
                     rec.targets, rec.events, rec.open_size_percent)
                 if stuck is not None:
                     await self.process_tp_hit_event(item_id, stuck[0], stuck[1] or Decimal(0),
                                                     _stuck_recovery=True)
                     return
                 await self.close_recommendation_async(
                     rec.id, None, price, s, "SL_HIT", rebuild_alerts=False
                 )

    async def bind_native_spot_sequence(self, session, item_id, *, revision, fence, paper_analyst):
        """Persist the exclusive venue horizon, never a lifecycle effect."""
        from capitalguard.application.services.native_stage_b_recovery import is_native_spot_sequence_fence

        rec = self.repo.get_for_update(session, item_id)
        if rec is None:
            return False
        session.refresh(rec, attribute_names=['status', 'is_shadow', 'native_order_kind', 'native_price_policy',
                                              'native_acceptance_revision', 'native_entry_progress', 'market', 'asset', 'analyst_id'])
        if (rec.status is not RecommendationStatusEnum.PENDING or rec.is_shadow
                or rec.native_order_kind != 'BREAKOUT' or rec.native_price_policy != 'WRITTEN_FIXED'
                or rec.market != 'Spot' or not revision or rec.native_acceptance_revision != revision
                or rec.native_entry_progress is not None or not is_native_spot_sequence_fence(fence, rec.asset)
                or not self._native_spot_in_paper_scope(session, rec, paper_analyst)):
            return False
        rec.native_entry_progress = {'sequence_fence': {'revision': revision, 'point': self._native_stage_b_point_record(fence)}}
        session.info.setdefault('stage_b_sequence_binds', {})[item_id] = session.get_transaction()
        return True

    def _native_spot_in_paper_scope(self, session, rec, paper_analyst):
        from capitalguard.domain.entities import UserType
        from capitalguard.domain.native_spot_paper import is_native_spot_paper_revision
        from capitalguard.infrastructure.db.models import User

        return bool(paper_analyst is not None
                    and is_native_spot_paper_revision(rec.native_acceptance_revision)
                    and session.query(User.id).filter_by(id=rec.analyst_id, telegram_user_id=paper_analyst,
                                                        user_type=UserType.ANALYST).with_for_update(read=True).first()
                    and not self._has_linked_recommendation_delivery_or_follower(session, rec.id))

    def _plan_projections_disagree(self, session, rec_id, plan_terms):
        # A PLAN may have a plan-aware public card or read-only linked monitors. Do not
        # permit an existing scalar position to follow the recommendation's ordered writes.
        copies = session.query(UserTrade).filter_by(source_recommendation_id=rec_id).with_for_update().all()
        return any(copy.entry_plan_terms != plan_terms or copy.tracking_kind != 'WATCH'
                   or copy.source_type != 'TRACKED_RECOMMENDATION' for copy in copies)

    def _has_linked_recommendation_delivery_or_follower(self, session, rec_id):
        """Exact-recommendation existence check, with no portfolio reads or writes."""
        from capitalguard.infrastructure.db.models import PublicationDelivery

        return bool(self.repo.get_published_messages(session, rec_id)
                    or session.query(PublicationDelivery.id).filter_by(recommendation_id=rec_id).first()
                    or session.query(UserTrade.id).filter_by(source_recommendation_id=rec_id).first())

    @staticmethod
    def _native_acceptance_order_marker(revision, stored, window, *, effect_event, effect_sequence):
        """Boundary validation (fence re-proven) plus the durable effect, recorded together.

        v2: tied to the committed lifecycle event (aggregation requires a matching
        revision-carrying event row), so markers the short-lived dispatch-side write
        (#731, no 'v') never count.
        """
        return {'v': 2, 'revision': revision, 'fence_sequence': stored.original.prior.sequence,
                'verified_through': window.through, 'by_sequence': stored.eligible_at_ms is None,
                'effect': {'event': effect_event, 'sequence': effect_sequence}}

    @staticmethod
    def _native_stage_b_point_record(point):
        price = format(point.price, 'f')
        if '.' in price:
            price = price.rstrip('0').rstrip('.')
        return {'sequence': point.sequence, 'venue_ts_ms': point.venue_ts_ms, 'price': price,
                **({'venue_ts_us': point.venue_ts_us} if point.venue_ts_us is not None else {}),
                **({'first_trade_id': point.first_trade_id, 'last_trade_id': point.last_trade_id}
                   if point.first_trade_id is not None else {})}

    def record_plan_evidence_hold(self, session, item_id, revision, reason):
        """Record a held ordered-evidence stream durably, owner-only.

        Owner decision 2026-12-30 08:04: system gaps never appear to
        the user/analyst/follower -- no card line, no reply, no
        notice. The durable event (with its reason) is the owner
        record; recovery is automatic via ordered replay, so no
        analyst action is asked for. Deduplicated per
        revision+reason until ordered writing resumes."""
        if not isinstance(reason, str) or not reason:
            return False
        rec = self.repo.get_for_update(session, item_id)
        if (rec is None or rec.native_order_kind != 'PLAN'
                or rec.native_acceptance_revision != revision
                or rec.status not in (RecommendationStatusEnum.PENDING,
                                      RecommendationStatusEnum.ACTIVE)):
            return False
        last_held_id = None
        recovered = False
        for ev in sorted(rec.events or [], key=lambda row: row.id or 0):
            data = ev.event_data or {}
            if (ev.event_type == 'PLAN_EVIDENCE_HELD' and data.get('revision') == revision
                    and data.get('reason') == reason):
                last_held_id, recovered = ev.id, False
            elif last_held_id is not None and isinstance(data.get('plan_effect'), dict):
                recovered = True  # ordered writing resumed; a fresh hold re-arms
        if last_held_id is not None and not recovered:
            return False
        from capitalguard.infrastructure.db.models import RecommendationEvent
        row = RecommendationEvent(
            recommendation_id=rec.id, event_type='PLAN_EVIDENCE_HELD',
            event_data={'mode': 'NATIVE_PLAN', 'revision': revision,
                        'reason': reason, 'owner_only': True})
        session.add(row)
        session.flush()
        return True

    def bind_live_plan_fence(self, session, item_id, revision, owner, fence_point=_FENCE_NOT_CAPTURED):
        """Cut on the authenticated venue sequence after the source observed a committed approval."""
        from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
        from capitalguard.domain.entry_plan import EntryPlan

        if not isinstance(owner, BoundedLivePlanEvidence) or not isinstance(revision, str) or not revision.startswith('telegram-plan:'):
            return None
        rec = self.repo.get_for_update(session, item_id)
        if (rec is None or rec.is_shadow or rec.native_order_kind != 'PLAN' or rec.native_price_policy != 'ENGINE_PLAN'
                or rec.status not in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE)
                or rec.native_acceptance_revision != revision or (rec.market, rec.asset) != owner.key):
            return None
        try:
            terms = rec.entry_plan_terms
            plan = EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            return None
        if plan.close_interval_ms not in (None, owner.step):
            return None
        previous = rec.native_entry_progress
        if isinstance(previous, dict) and previous.get('plan_fence') is not None:
            return previous['plan_fence'], plan.close_interval_ms
        if previous is not None or rec.native_eligible_at is not None or rec.status is not RecommendationStatusEnum.PENDING:
            return None
        if not any(ev.event_type == 'CREATED_PENDING' and (ev.event_data or {}).get('revision') == revision
                   and (ev.event_data or {}).get('reviewed_entry_plan') is True for ev in (rec.events or [])):
            return None
        # The alert path captures the point on the loop that owns the
        # evidence owner's dict before offloading this DB segment to a
        # worker thread; only legacy inline callers read it here.
        point = owner.live_fence() if fence_point is _FENCE_NOT_CAPTURED else fence_point
        if point is None:
            return None
        from datetime import timedelta

        marker = owner.live_fence_record(revision, point)
        rec.native_eligible_at = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=point.venue_ts_ms + 1)
        rec.native_entry_progress = {'plan_fence': marker}
        return marker, plan.close_interval_ms

    def rebind_live_plan_evidence(self, session, item_id, revision, owner):
        """Durable re-attach after restart (blocker 2, 2026-12-30):
        the in-memory registry starts empty, so an activated plan
        must rebind from its committed fence/cut/checkpoint or it
        never recovers. Read-only; seeds only durably verified
        points into the owner. Returns True when bound."""
        from capitalguard.application.services.native_stage_b_recovery import (
            BoundedLivePlanEvidence, StageBPoint, StageBSeries)
        from capitalguard.domain.entry_plan import EntryPlan

        if not isinstance(owner, BoundedLivePlanEvidence) \
                or not isinstance(revision, str) \
                or not revision.startswith('telegram-plan:'):
            return False
        rec = session.get(Recommendation, item_id)
        if (rec is None or rec.is_shadow
                or rec.native_order_kind != 'PLAN'
                or rec.native_price_policy != 'ENGINE_PLAN'
                or rec.status not in (RecommendationStatusEnum.PENDING,
                                      RecommendationStatusEnum.ACTIVE)
                or rec.native_acceptance_revision != revision
                or (rec.market, rec.asset) != owner.key):
            return False
        try:
            terms = rec.entry_plan_terms
            plan = EntryPlan.from_terms(
                terms['legs'], terms['close_interval_ms'],
                terms['close_inclusive'])
        except (ArithmeticError, KeyError, TypeError, ValueError):
            return False
        if plan.close_interval_ms not in (None, owner.step):
            return False
        previous = rec.native_entry_progress
        if not isinstance(previous, dict):
            return False
        series = StageBSeries(
            BoundedLivePlanEvidence.SOURCES[rec.market], rec.market,
            rec.asset, 'TRADE', 0)

        def point(record):
            if not isinstance(record, dict):
                return None
            try:
                return StageBPoint(
                    series, record.get('sequence'),
                    Decimal(str(record.get('price'))),
                    record.get('venue_ts_ms'),
                    first_trade_id=record.get('first_trade_id'),
                    last_trade_id=record.get('last_trade_id'))
            except (ArithmeticError, TypeError, ValueError):
                return None

        cut = previous.get('cut')
        if isinstance(cut, dict):
            return owner.rebind_durable(
                item_id, revision,
                eligible_at_ms=cut.get('eligible_at_ms'),
                interval_ms=plan.close_interval_ms,
                prior=point(cut.get('prior')),
                first_eligible=point(cut.get('first_eligible')),
                checkpoint=point(previous.get('checkpoint')))
        fence = previous.get('plan_fence')
        if isinstance(fence, dict) \
                and fence.get('revision') == revision:
            prior = point(fence)
            if prior is None:
                return False
            return owner.rebind_durable(
                item_id, revision,
                eligible_at_ms=prior.venue_ts_ms + 1,
                interval_ms=plan.close_interval_ms,
                prior=prior, first_eligible=None, checkpoint=None)
        return False

    async def stage_native_spot_exit_suffix(self, session, item_id, *, revision, points, paper_analyst):
        """Resume Spot exits from a committed, completely evaluated cursor.

        The immutable acceptance fence identifies the case; the separate
        cursor identifies the exact next unprocessed print. Neither can fill
        a hole in the supplied venue sequence. For legacy ACTIVE rows the
        last effect itself, not the larger verified horizon, can seed a resume
        only after matching the committed event and its exact point.
        """
        from capitalguard.application.services.native_stage_b_evidence import find_stage_b_exit_evidence
        from capitalguard.application.services.native_stage_b_spot_sequence import spot_point_from_record
        from capitalguard.application.services.native_stage_b_recovery import verify_stage_b_continuity

        if not points:
            return False
        rec = self.repo.get_for_update(session, item_id)
        if rec is None:
            return False
        session.refresh(rec)
        previous = rec.native_entry_progress
        if (rec.status is not RecommendationStatusEnum.ACTIVE or rec.is_shadow
                or (rec.market, rec.asset, rec.native_order_kind, rec.native_price_policy)
                != ('Spot', 'BTCUSDT', 'BREAKOUT', 'WRITTEN_FIXED')
                or rec.native_acceptance_revision != revision or not isinstance(previous, dict)
                or not self._native_spot_in_paper_scope(session, rec, paper_analyst)):
            return False
        fence = previous.get('sequence_fence')
        cut = previous.get('cut')
        marker = previous.get('acceptance_order')
        cursor = previous.get('spot_exit_cursor')
        if not all(isinstance(value, dict) for value in (fence, cut, marker)):
            return False
        prior = spot_point_from_record(fence.get('point'))
        first = spot_point_from_record(cut.get('first_eligible'))
        effect = spot_point_from_record(previous.get('checkpoint'))
        if (prior is None or first is None or effect is None
                or fence.get('revision') != revision or cut.get('revision') != revision
                or cut.get('recommendation_id') != item_id or cut.get('version') != 2
                or cut.get('eligible_at_ms') is not None or cut.get('prior') != fence.get('point')
                or first.sequence != prior.sequence + 1 or first.venue_ts_us < prior.venue_ts_us
                or not first.sequence <= effect.sequence
                or effect.venue_ts_us < first.venue_ts_us
                or marker.get('v') != 2 or marker.get('revision') != revision
                or marker.get('by_sequence') is not True or marker.get('fence_sequence') != prior.sequence):
            return False
        if cursor is None and 'spot_exit_cursor' not in previous:
            # verified_through on older ACTIVE rows covered transport, not
            # consumption. Re-evaluate everything strictly after the last
            # committed financial effect, even inside that old horizon.
            stamped = marker.get('effect')
            bound = previous.get('bound_through')
            verified = previous.get('verified_through')
            if (not isinstance(stamped, dict) or stamped.get('sequence') != effect.sequence
                    or type(bound) is not int or type(verified) is not int
                    or not first.sequence <= bound <= verified or not effect.sequence <= verified
                    or marker.get('verified_through') != verified):
                return False
            event_kind = {'ACTIVATED': 'ACTIVATED', 'PARTIAL': 'PARTIAL', 'EXIT_BATCH': 'PARTIAL'}.get(stamped.get('event'))
            matching = []
            for event in session.query(RecommendationEvent).filter_by(recommendation_id=item_id,
                                                                      event_type=event_kind).all():
                data = event.event_data or {}
                if (data.get('revision') == revision and data.get('mode') == 'NATIVE_BREAKOUT'
                        and data.get('sequence') == effect.sequence and data.get('venue_ts_ms') == effect.venue_ts_ms
                        and _to_decimal(data.get('observation_price')) == effect.price):
                    matching.append(event)
            if event_kind is None or len(matching) != 1:
                return False
            consumed = effect
            chain = hashlib.sha256(json.dumps({'revision': revision, 'fence': prior.sequence,
                'event_id': matching[0].id, 'point': previous['checkpoint']}, sort_keys=True).encode()).hexdigest()
        else:
            if (not isinstance(cursor, dict) or cursor.get('revision') != revision
                    or cursor.get('fence_sequence') != prior.sequence):
                return False
            consumed = spot_point_from_record(cursor.get('point'))
            if (consumed is None or consumed.sequence < effect.sequence
                    or consumed.venue_ts_us < effect.venue_ts_us):
                return False
            chain = cursor.get('sha256')
        if not isinstance(chain, str) or len(chain) != 64 or any(c not in '0123456789abcdef' for c in chain):
            return False
        if any(point != consumed for point in points if point.sequence == consumed.sequence):
            return False
        suffix = tuple(point for point in points if point.sequence > consumed.sequence)
        if not suffix or suffix[0].venue_ts_us is None or suffix[0].venue_ts_us < consumed.venue_ts_us:
            return False
        checked = verify_stage_b_continuity(series=consumed.series, eligible_at_ms=None,
            after=consumed.sequence, through=suffix[-1].sequence, points=suffix)
        if checked is None or checked.points != suffix:
            return False
        for point in suffix:
            record = json.dumps(self._native_stage_b_point_record(point), sort_keys=True, separators=(',', ':'))
            chain = hashlib.sha256((chain + record).encode()).hexdigest()
        from capitalguard.application.services.native_stage_b_spot_trace import timed_effect_savepoint

        try:
            with timed_effect_savepoint(), session.begin_nested():
                staged = await self._stage_native_ordinary_exits(
                    session, rec, revision, previous, suffix[-1].sequence, chain, suffix, effect,
                    self._native_stage_b_point_record, find_stage_b_exit_evidence,
                    spot_cursor=self._native_spot_exit_cursor(revision, prior.sequence, suffix[-1], chain),
                )
                if staged:
                    progress = rec.native_entry_progress
                    rec.native_entry_progress = {**progress, 'acceptance_order': {
                        **marker, 'verified_through': suffix[-1].sequence,
                        'effect': {'event': ('EXIT_BATCH' if rec.status is RecommendationStatusEnum.CLOSED else 'PARTIAL'),
                                   'sequence': progress['checkpoint']['sequence']},
                    }}
                return staged
        except _NativeFollowerResultOutOfRange as exc:
            session.info.pop(FOLLOWER_NOTICES_KEY, None)
            logger.warning('Native Spot exit suffix held: follower accounting cannot be persisted (%s)', type(exc).__name__)
            return False

    async def stage_native_spot_entry_suffix(self, session, item_id, *, revision, points, paper_analyst):
        """Continue a paper entry check after an examined no-entry prefix."""
        from capitalguard.application.services.native_stage_b_evidence import find_stage_b_entry_evidence
        from capitalguard.application.services.native_stage_b_recovery import verify_stage_b_continuity
        from capitalguard.application.services.native_stage_b_spot_sequence import spot_point_from_record
        from capitalguard.application.services.native_stage_b_spot_trace import note_activation, note_timed_effect

        rec = self.repo.get_for_update(session, item_id)
        if rec is None:
            return False
        session.refresh(rec)
        if self._expire_if_validity_passed(session, rec):
            return True
        progress = rec.native_entry_progress
        if (rec.status is not RecommendationStatusEnum.PENDING or rec.is_shadow
                or (rec.market, rec.asset, rec.native_order_kind, rec.native_price_policy)
                != ('Spot', 'BTCUSDT', 'BREAKOUT', 'WRITTEN_FIXED')
                or rec.native_acceptance_revision != revision or not isinstance(progress, dict)
                or progress.get('checkpoint') is not None
                or not self._native_spot_in_paper_scope(session, rec, paper_analyst)):
            return False
        fence, cut, cursor = (progress.get(k) for k in ('sequence_fence', 'cut', 'spot_entry_cursor'))
        if not all(isinstance(value, dict) for value in (fence, cut, cursor)):
            return False
        prior = spot_point_from_record(fence.get('point'))
        first = spot_point_from_record(cut.get('first_eligible'))
        consumed = spot_point_from_record(cursor.get('point'))
        chain = cursor.get('sha256')
        if (prior is None or first is None or consumed is None or first.sequence != prior.sequence + 1
                or not prior.venue_ts_us <= first.venue_ts_us <= consumed.venue_ts_us
                or not first.sequence <= consumed.sequence or cut.get('prior') != fence.get('point')
                or cut.get('version') != 2 or cut.get('eligible_at_ms') is not None
                or cut.get('recommendation_id') != item_id or cut.get('revision') != revision
                or fence.get('revision') != revision or cursor.get('revision') != revision
                or cursor.get('fence_sequence') != prior.sequence or cursor.get('side') != rec.side
                or _to_decimal(cursor.get('entry')) != rec.entry or consumed.price == rec.entry
                or not isinstance(chain, str) or len(chain) != 64 or any(c not in '0123456789abcdef' for c in chain)):
            return False
        if any(point != consumed for point in points if point.sequence == consumed.sequence):
            return False
        suffix = tuple(point for point in points if point.sequence > consumed.sequence)
        if not suffix:
            return False
        checked = verify_stage_b_continuity(series=consumed.series, eligible_at_ms=None,
            after=consumed.sequence - 1, through=suffix[-1].sequence, points=(consumed, *suffix))
        if checked is None or checked.points != (consumed, *suffix):
            return False
        evidence = find_stage_b_entry_evidence(series=consumed.series, eligible_at_ms=None,
            after=consumed.sequence - 1, through=suffix[-1].sequence, points=(consumed, *suffix),
            side=rec.side, entry=rec.entry, order_kind='BREAKOUT')
        effect = None if evidence is None else evidence.observation
        for point in suffix:
            encoded = json.dumps(self._native_stage_b_point_record(point), sort_keys=True, separators=(',', ':'))
            chain = hashlib.sha256((chain + encoded).encode()).hexdigest()
            if point == effect:
                break
        if evidence is None:
            rec.native_entry_progress = {**progress, 'spot_entry_cursor': {
                **cursor, 'point': self._native_stage_b_point_record(suffix[-1]), 'sha256': chain,
            }}
            return False
        rec.native_entry_progress = {**{k: v for k, v in progress.items() if k != 'spot_entry_cursor'},
            'verified_through': suffix[-1].sequence, 'verified_prefix_sha256': chain,
            'checkpoint': self._native_stage_b_point_record(effect),
            'spot_exit_cursor': self._native_spot_exit_cursor(revision, prior.sequence, effect, chain),
            'acceptance_order': {'v': 2, 'revision': revision, 'fence_sequence': prior.sequence,
                'verified_through': suffix[-1].sequence, 'by_sequence': True,
                'effect': {'event': 'ACTIVATED', 'sequence': effect.sequence}},
        }
        self._retain_native_spot_activation_receipt(rec)
        self._stage_pending_recommendation_activation(session, rec, {
            'mode': 'NATIVE_BREAKOUT', 'revision': revision, 'contract_price': str(evidence.written_price),
            'observation_price': str(effect.price), 'sequence': effect.sequence, 'venue_ts_ms': effect.venue_ts_ms,
            'exact_touch': evidence.exact_touch, 'verified_through': suffix[-1].sequence,
        })
        note_timed_effect('ACTIVATED', effect)
        note_activation(evidence.exact_touch)
        return True

    @staticmethod
    def _retain_native_spot_activation_receipt(rec):
        # In the same transaction as the original activation, keep the exact
        # proof independently of the checkpoint that exits must advance.
        # Never reconstruct it from a later effect or from market history.
        progress = rec.native_entry_progress
        rec.native_entry_progress = {**progress, 'spot_activation_receipt': {
            key: progress[key] for key in (
                'acceptance_order', 'checkpoint', 'verified_through', 'verified_prefix_sha256',
            )
        }}

    def _native_spot_exit_cursor(self, revision, fence_sequence, point, digest):
        return {'revision': revision, 'fence_sequence': fence_sequence, 'point': self._native_stage_b_point_record(point),
                'sha256': digest}

    async def stage_native_stage_b(self, session: Session, item_id: int, *, revision: str,
                                        evidence_item_id: int, stored, window, points, paper_analyst=None, final_candle=None,
                                        plan_checkpoint=None) -> bool:
        """Bind the cut first, then stage ordered effects on a later committed read.

        `True` means a lifecycle transition was staged; `False` may have staged a no-effect bind.
        The caller commits the bind before the next evaluation, as for other writes.
        """
        from capitalguard.application.services.native_stage_b_evidence import (
            find_stage_b_entry_evidence, find_stage_b_pre_entry_stop, find_stage_b_exit_evidence, find_ordered_entry_plan_effects,
        )
        from capitalguard.application.services.native_stage_b_recovery import (
            recover_stage_b_acceptance, StageBStoredAcceptance, StageBEligibilityBoundary,
            stage_b_eligibility_limits, is_native_spot_sequence_fence, verify_stage_b_continuity,
            StageBPoint, StageBRecoveryWindow,
        )

        from capitalguard.application.services.native_stage_b_spot_trace import (
            Coverage, Match, note, note_activation, note_timed_effect, timed_effect_savepoint,
        )

        if type(evidence_item_id) is not int or evidence_item_id != item_id:
            return False
        rec = self.repo.get_for_update(session, item_id)
        if rec is None:
            return False
        # A prior read in this Session must not let its identity map overwrite
        # the winning bind or activate a row another transaction has advanced.
        session.refresh(rec, attribute_names=['status', 'is_shadow', 'native_order_kind', 'native_price_policy',
                                              'native_entry_progress', 'native_acceptance_revision',
                                               'native_eligible_at', 'market', 'asset', 'side', 'entry', 'entry_activation_price',
                                               'stop_loss', 'targets', 'open_size_percent', 'exit_strategy', 'profit_stop_mode', 'analyst_id',
                                              'profit_stop_active'])
        if self._expire_if_validity_passed(session, rec):
            return True
        if (rec.status not in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE) or rec.is_shadow
                or rec.native_order_kind not in ('BREAKOUT', 'LIMIT', 'PLAN')
                or rec.native_price_policy != ('ENGINE_PLAN' if rec.native_order_kind == 'PLAN' else 'WRITTEN_FIXED')
                or not isinstance(stored, StageBStoredAcceptance)
                or not revision or rec.native_acceptance_revision != revision or stored.revision != revision):
            return False
        previous = rec.native_entry_progress
        point_record = self._native_stage_b_point_record
        if not isinstance(stored.original, StageBEligibilityBoundary):
            return False
        by_sequence = stored.eligible_at_ms is None
        fence_marker = None
        if by_sequence:
            if (rec.market != 'Spot' or rec.native_order_kind != 'BREAKOUT'
                    or not is_native_spot_sequence_fence(stored.original.prior, rec.asset)
                    or not isinstance(previous, dict)
                    or not self._native_spot_in_paper_scope(session, rec, paper_analyst)
                    or session.info.get('stage_b_sequence_binds', {}).get(item_id) is session.get_transaction()):
                return False
            fence_marker = {'revision': revision, 'point': point_record(stored.original.prior)}
            if previous.get('sequence_fence') != fence_marker:
                return False
        else:
            limits = stage_b_eligibility_limits(rec.native_eligible_at)
            if limits is None or stored.eligible_at_ms != limits[1] or stored.original.prior.venue_ts_ms >= limits[0]:
                return False
        runtime_plan = rec.native_order_kind == 'PLAN' and isinstance(revision, str) and revision.startswith('telegram-plan:')
        if plan_checkpoint is not None:
            if (not runtime_plan or not isinstance(previous, dict) or not isinstance(plan_checkpoint, StageBPoint)
                    or not isinstance(window, StageBRecoveryWindow) or (window.series, window.revision, window.eligible_at_ms)
                    != (stored.series, stored.revision, stored.eligible_at_ms)
                    or previous.get('checkpoint') != point_record(plan_checkpoint)
                    or previous.get('verified_through') != plan_checkpoint.sequence
                    or not isinstance(previous.get('verified_prefix_sha256'), str)
                    or len(previous['verified_prefix_sha256']) != 64
                    or plan_checkpoint.sequence <= stored.original.exclusive_cut):
                return False
            recovered = verify_stage_b_continuity(series=stored.series, eligible_at_ms=stored.eligible_at_ms,
                after=plan_checkpoint.sequence - 1, through=window.through, points=points, checkpoint=plan_checkpoint)
        else:
            if runtime_plan and isinstance(previous, dict) and previous.get('checkpoint') is not None:
                return False  # No re-binding an approved runtime plan after losing the compact prefix.
            recovered = recover_stage_b_acceptance(stored=stored, window=window, points=points)
        if recovered is None or (stored.series.market, stored.series.symbol) != (rec.market, rec.asset):
            return False
        if runtime_plan:
            # Individual intervals never overlap; a forward jump on
            # Futures is the documented insurance/ADL omission in
            # aggTrade, not missing evidence (agg contiguity above
            # is the proof). Spot carries every trade: jump refuses.
            left = plan_checkpoint or stored.original.prior
            for right in recovered.points:
                if (type(left.last_trade_id) is not int or type(right.first_trade_id) is not int
                        or type(right.last_trade_id) is not int
                        or right.first_trade_id <= left.last_trade_id
                        or (right.first_trade_id != left.last_trade_id + 1
                            and rec.market != 'Futures')
                        or right.last_trade_id < right.first_trade_id):
                    return False
                left = right

        def prefix_digest(through):
            digest = hashlib.sha256()
            for point in recovered.points[:through - stored.original.exclusive_cut]:
                digest.update(json.dumps(point_record(point), sort_keys=True, separators=(',', ':')).encode())
            return digest.hexdigest()

        supplied_cut = {
            'version': 2 if by_sequence else 1, 'recommendation_id': item_id, 'revision': revision,
            'eligible_at_ms': stored.eligible_at_ms,
            'series': {'source': stored.series.source, 'market': stored.series.market,
                       'symbol': stored.series.symbol, 'price_type': stored.series.price_type,
                       'generation': stored.series.generation},
            'prior': point_record(stored.original.prior),
            'first_eligible': point_record(stored.original.first_eligible),
        }
        transaction = session.get_transaction()
        bind_tx, bound_here = session.info.get('stage_b_binding', (None, None))
        if bind_tx is not transaction:
            bound_here = set()
            session.info['stage_b_binding'] = (transaction, bound_here)
        plan_fence = previous.get('plan_fence') if rec.native_order_kind == 'PLAN' and isinstance(previous, dict) else None
        if plan_fence is not None:
            from capitalguard.application.services.native_stage_b_recovery import BoundedLivePlanEvidence
            if plan_fence != BoundedLivePlanEvidence.live_fence_record(revision, stored.original.prior):
                return False
        if (rec.native_order_kind == 'PLAN' and revision.startswith('telegram-plan:') and plan_fence is None):
            return False  # Runtime plans require the committed venue watermark, not a synthetic time-only cut.
        if (previous is None or (by_sequence and previous == {'sequence_fence': fence_marker})
                or (plan_fence is not None and previous == {'plan_fence': plan_fence})):
            if rec.status is not RecommendationStatusEnum.PENDING:
                return False
            # This is a structural bind from the configured owner, not proof that
            # a production owner/source/horizon has been approved.
            rec.native_entry_progress = {'cut': supplied_cut, 'bound_through': window.through,
                                         'bound_prefix_sha256': prefix_digest(window.through), 'checkpoint': None,
                                         **({'sequence_fence': fence_marker} if by_sequence else {}),
                                         **({'plan_fence': plan_fence} if plan_fence is not None else {})}
            bound_here.add(item_id)
            if by_sequence and rec.native_order_kind == 'BREAKOUT':
                note(Coverage.CUT_STAGED)
            return False
        if (not isinstance(previous, dict) or previous.get('cut') != supplied_cut
                or 'checkpoint' not in previous
                or type(previous.get('bound_through')) is not int
                or not stored.original.first_eligible.sequence <= previous['bound_through'] <= window.through
                or (plan_checkpoint is None and previous.get('bound_prefix_sha256') != prefix_digest(previous['bound_through']))):
            return False
        # Do not let a flush in this transaction make the initial bind count as
        # committed. A retry may only enter after observing it in a new unit of work.
        if item_id in bound_here:
            return False
        cut = previous['cut']
        if rec.native_order_kind == 'PLAN':
            from capitalguard.domain.entry_plan import EntryPlan
            if (not isinstance(rec.entry_plan_terms, dict) or rec.native_price_policy != 'ENGINE_PLAN'
                    or cut['eligible_at_ms'] is None):
                return False
            verified = previous.get('verified_through')
            if plan_checkpoint is None and verified is not None and (type(verified) is not int or verified > window.through
                    or previous.get('verified_prefix_sha256') != prefix_digest(verified)):
                return False
            try:
                terms = rec.entry_plan_terms
                plan = EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
                levels = tuple((i, _to_decimal(t['price']), _to_decimal(t['close_percent']))
                               for i, t in enumerate(rec.targets, 1))
                prior = self._read_ordered_plan_events(rec, revision) if plan_checkpoint is not None else ()
                if prior is None:
                    return False
                effect_points = points if plan_checkpoint is not None else recovered.points
                assessment = find_ordered_entry_plan_effects(
                    plan=plan, series=stored.series, eligible_at_ms=cut['eligible_at_ms'],
                    after=plan_checkpoint.sequence - 1 if plan_checkpoint is not None else cut['prior']['sequence'],
                    through=window.through, points=effect_points,
                    side=rec.side, stop=rec.stop_loss, targets=levels, final_candle=final_candle,
                    prior=prior, checkpoint=plan_checkpoint,
                )
            except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
                return False
            if assessment.status == 'ORDER_UNPROVED':
                if previous.get('last_unproven_reason') != assessment.reason:
                    rec.native_entry_progress = {**previous, 'last_unproven_reason': assessment.reason}
                return False
            if assessment.status == 'PROVED':
                if not self._stage_ordered_entry_plan_locked(session, rec, revision, assessment.effects,
                                                               effect_points=effect_points):
                    return False
            elif not runtime_plan or assessment.status != 'NO_EFFECT':
                return False
            if runtime_plan:
                if not recovered.points:
                    return False
                # Hash only newly verified points into the durable evidence chain. The immutable
                # cut and event ledger remain separate from this reversible no-effect progress.
                digest = previous['verified_prefix_sha256'] if plan_checkpoint is not None else '0' * 64
                for point in recovered.points:
                    digest = hashlib.sha256((digest + json.dumps(point_record(point), sort_keys=True,
                                                                 separators=(',', ':'))).encode()).hexdigest()
                rec.native_entry_progress = {**{k: v for k, v in previous.items() if k != 'last_unproven_reason'},
                    'checkpoint': point_record(recovered.points[-1]), 'verified_through': window.through,
                    'verified_prefix_sha256': digest}
                return assessment.status == 'PROVED'
            rec.native_entry_progress = {**{k: v for k, v in previous.items() if k != 'last_unproven_reason'},
                                         'verified_through': window.through,
                                         'verified_prefix_sha256': prefix_digest(window.through)}
            return True
        if rec.status is RecommendationStatusEnum.ACTIVE:
            consumed = previous['checkpoint']
            last_through = previous.get('verified_through')
            if (not isinstance(consumed, dict) or type(consumed.get('sequence')) is not int
                    or type(last_through) is not int
                    or not stored.original.first_eligible.sequence <= consumed['sequence'] <= last_through <= window.through
                    or previous.get('verified_prefix_sha256') != prefix_digest(last_through)):
                return False
            checkpoint = recovered.points[consumed['sequence'] - stored.original.first_eligible.sequence]
            if point_record(checkpoint) != consumed:
                return False
            suffix = recover_stage_b_acceptance(stored=stored, window=window, points=points, checkpoint=checkpoint)
            if suffix is None or not suffix.points:
                return False
            try:
                # Savepoint only: the caller still owns the one durable commit.
                # A late follower range refusal must also discard any staged TP,
                # outbox row and source close from this same candidate batch.
                with timed_effect_savepoint(), session.begin_nested():
                    staged = await self._stage_native_ordinary_exits(
                        session, rec, revision, previous, window.through, prefix_digest(window.through),
                        suffix.points, checkpoint, point_record, find_stage_b_exit_evidence,
                        spot_cursor=(self._native_spot_exit_cursor(revision, stored.original.prior.sequence,
                                     suffix.points[-1], prefix_digest(window.through)) if by_sequence else None),
                    )
                if staged:
                    # The one place the acceptance-order marker may be written: an explicit
                    # staged outcome under this lock, in the caller's commit. Guard
                    # rejections above never reach it. The effect sequence must be the staged
                    # checkpoint observation the exit events carry; without that persisted
                    # point there is no marker at all - never a page-end substitute.
                    progress_now = rec.native_entry_progress or previous
                    checkpoint_seq = (progress_now.get('checkpoint') or {}).get('sequence')
                    if type(checkpoint_seq) is int:
                        rec.native_entry_progress = {**progress_now,
                                                     'acceptance_order': self._native_acceptance_order_marker(
                                                         revision, stored, window,
                                                         effect_event=('EXIT_BATCH' if rec.status is RecommendationStatusEnum.CLOSED
                                                                       else 'PARTIAL') if by_sequence else 'EXIT_BATCH',
                                                         effect_sequence=checkpoint_seq)}
                return staged
            except _NativeFollowerResultOutOfRange as exc:
                session.info.pop(FOLLOWER_NOTICES_KEY, None)
                logger.warning('Native Stage B exit batch held: follower accounting cannot be persisted (%s)', exc)
                return False
        if previous['checkpoint'] is not None:
            return False
        kind = rec.native_order_kind
        if kind == 'LIMIT' and (not isinstance(rec.entry, Decimal) or not rec.entry.is_finite()
                               or not isinstance(rec.stop_loss, Decimal) or not rec.stop_loss.is_finite()
                               or rec.stop_loss <= 0 or rec.side not in ('LONG', 'SHORT')
                               or (rec.stop_loss >= rec.entry if rec.side == 'LONG' else rec.stop_loss <= rec.entry)):
            return False
        evidence = find_stage_b_entry_evidence(
            series=stored.series, eligible_at_ms=cut['eligible_at_ms'], after=cut['prior']['sequence'],
            through=window.through, points=recovered.points, side=rec.side, entry=rec.entry, order_kind=kind,
        )
        if evidence is None:
            if (by_sequence and kind == 'BREAKOUT' and rec.side in ('LONG', 'SHORT')
                    and isinstance(rec.entry, Decimal) and rec.entry.is_finite() and rec.entry > 0):
                memo = self._native_spot_exit_cursor(revision, stored.original.prior.sequence,
                                                     recovered.points[-1], prefix_digest(window.through))
                rec.native_entry_progress = {**previous, 'spot_entry_cursor': {
                    **memo, 'entry': str(rec.entry), 'side': rec.side,
                }}
                note(Match.NO_ELIGIBLE_ENTRY)
            return False

        stop = (find_stage_b_pre_entry_stop(points=recovered.points, side=rec.side,
                                            entry=evidence, stop=rec.stop_loss) if kind == 'LIMIT' else None)
        terminal_point = stop if stop is not None else evidence.observation
        rec.native_entry_progress = {**previous, 'verified_through': window.through,
                                     'verified_prefix_sha256': prefix_digest(window.through),
                                     'checkpoint': point_record(terminal_point),
                                     'acceptance_order': self._native_acceptance_order_marker(
                                         revision, stored, window,
                                         effect_event='INVALIDATED' if stop is not None else 'ACTIVATED',
                                         effect_sequence=terminal_point.sequence)}
        if stop is not None:
            self._stage_pending_recommendation_invalidation(session, rec, {
                'mode': 'NATIVE_LIMIT', 'revision': revision, 'sequence': stop.sequence,
                'venue_ts_ms': stop.venue_ts_ms, 'observation_price': str(stop.price),
                'later_entry_sequence': evidence.observation.sequence,
            })
            return True

        # The horizon was verified, but points after the entry decision have
        # not been consumed by a target/stop evaluator. Do not checkpoint them.
        if by_sequence and kind == 'BREAKOUT':
            self._retain_native_spot_activation_receipt(rec)
        self._stage_pending_recommendation_activation(session, rec, {
            'mode': f'NATIVE_{kind}', 'revision': revision, 'contract_price': str(evidence.written_price),
            'observation_price': str(evidence.observation.price), 'sequence': evidence.observation.sequence,
            'venue_ts_ms': evidence.observation.venue_ts_ms, 'exact_touch': evidence.exact_touch,
            'verified_through': window.through,
        })
        if by_sequence and kind == 'BREAKOUT':
            note_timed_effect('ACTIVATED', evidence.observation)
            note_activation(evidence.exact_touch)
        return True

    async def _stage_native_ordinary_exits(self, session, rec, revision, previous, through, digest,
                                           points, checkpoint, point_record, planner, *, spot_cursor=None):
        from capitalguard.application.services.native_stage_b_spot_trace import note_timed_effect

        # Only ordinary stops are decided; do not silently replace profit-stop semantics.
        if rec.profit_stop_active or rec.profit_stop_mode != 'NONE' or not rec.targets:
            return False
        if (not isinstance(rec.open_size_percent, Decimal) or not rec.open_size_percent.is_finite()
                or not 0 <= rec.open_size_percent <= 100):
            return False
        events = session.query(RecommendationEvent).filter_by(recommendation_id=rec.id).all()
        # Stuck stored result first: ACTIVE 0.00 with the final target
        # already recorded settles at the recorded/written price (or
        # saves the explicit unproven state) instead of being refused
        # for a zero open size or judged by a newer stop/target.
        stuck = self._stuck_final_evidence(rec.targets, events, rec.open_size_percent)
        if stuck is not None:
            if stuck[1] is None:
                self._record_settlement_unproven(session, rec=rec, index=stuck[0])
                return True
            basis_entry = effective_entry(rec)
            mode = f'NATIVE_{rec.native_order_kind}'
            # Shared settlement ledger (same builder as the repeat
            # target callback): identical state, identical record.
            ledger = self._stuck_settlement_ledger(
                rec.targets, events, stuck[0], stuck[1],
                revision=revision, native_mode=mode)
            if not ledger['proven']:
                # Same evidence rule as the repeat callback: no
                # arithmetic share, no weighted return, no
                # FINAL_CLOSE — one explicit unproven state.
                self._record_settlement_unproven(
                    session, rec=rec, index=stuck[0])
                return True
            exits = ledger['exits']
            written_share = ledger['final_share']
            result = position_result(basis_entry, rec.side, exits)
            detail = {'revision': revision, 'settlement': 'STUCK_FINAL_TARGET',
                      'price': str(stuck[1]),
                      'remaining_close_percent': str(written_share),
                      'result_basis': result['basis'],
                      'entry_basis': str(basis_entry),
                      'original_close_percent': str(written_share),
                      'last_exit_basis': 'LAST_EXIT_ONLY'}
            if result.get('last_exit_price_return_pct') is not None:
                detail['last_exit_price_return_pct'] = str(
                    quantize_native_return(result['last_exit_price_return_pct']))
            if result.get('weighted_price_return_pct') is not None:
                detail['weighted_price_return_pct'] = str(
                    quantize_native_return(result['weighted_price_return_pct']))
            terminal = self._stage_recommendation_close(
                session, rec, stuck[1],
                reason=ledger['reason'],
                mode=mode, evidence=detail)
            await self._sync_tracked_trades_from_recommendation(
                session, rec, 'SOURCE_CLOSED', terminal, mode=mode, defer_index=True)
            channels = [msg.telegram_channel_id
                        for msg in self.repo.get_published_messages(session, rec.id)]
            if channels and self.outbox_service is not None:
                self.outbox_service.enqueue_operation(
                    session, rec.id, channels, 'CLOSE',
                    f'native:{revision}:stuck-final:{stuck[0]}',
                    payload={'text': event_line(
                        '🏆', rec.asset, rec.side, 'أُغلقت عند الهدف الأخير')})
            session.info.pop(FOLLOWER_NOTICES_KEY, None)
            return True
        if rec.open_size_percent == 0:
            return False
        done = {e.event_type for e in events}
        if 'ACTIVATED' not in done or 'FINAL_CLOSE' in done:
            return False
        # No order policy is assumed for a target reached on the entry observation.
        levels = []
        shares = {}
        for index, target in enumerate(rec.targets, 1):
            if not isinstance(target, dict):
                return False
            price, share = _to_decimal(target.get('price')), _to_decimal(target.get('close_percent'))
            # Legacy policy: a finer-than-stored written share never
            # refuses the whole exit plan (stop included); it executes
            # as written and the stored open result decides terminal
            # state below, exactly as the scalar writer does.
            if not price.is_finite() or not share.is_finite() or not 0 < share <= 100:
                return False
            levels.append((index, price))
            shares[index] = share
        plan = planner(points=(), side=rec.side, stop=rec.stop_loss, pending_targets=tuple(levels))
        if plan is None:
            return False
        if not any(e.event_type.startswith('TP') and e.event_type.endswith('_HIT') for e in events):
            if planner(points=(checkpoint,), side=rec.side, stop=rec.stop_loss, pending_targets=tuple(levels)):
                return False
        pending = tuple(level for level in levels if f'TP{level[0]}_HIT' not in done)
        plan = planner(points=points, side=rec.side, stop=rec.stop_loss, pending_targets=pending)
        if plan is None or (not plan and spot_cursor is None):
            return False
        # Start with committed allocations, not target milestones or current
        # target configuration. Old native partials retain their stored prices.
        basis_entry = effective_entry(rec)
        mode = f'NATIVE_{rec.native_order_kind}'
        activation = [event.event_data or {} for event in events if event.event_type == 'ACTIVATED']
        if (len(activation) != 1 or activation[0].get('revision') != revision or activation[0].get('mode') != mode
                or _to_decimal(activation[0].get('contract_price')) != basis_entry):
            return False
        exits = []
        for event in sorted(events, key=lambda e: e.id):
            if event.event_type != 'PARTIAL':
                continue
            data = event.event_data or {}
            if (data.get('revision') != revision or data.get('mode') != mode
                    or ('entry_basis' in data and _to_decimal(data['entry_basis']) != basis_entry)):
                return False
            exits.append({'price': data.get('contract_price', data.get('price')),
                          'pct': data.get('original_close_percent', data.get('lifecycle_close_percent'))})
        prior = position_result(basis_entry, rec.side, exits)
        # The stored open size is the stepwise stored result of the prior
        # shares (33.333% twice stores 33.34), not the raw ledger remainder
        # quantized once (33.33) — the latter refused legacy exit plans.
        _prior_stored = stored_open_after_shares(
            Decimal(100), [exit_row['pct'] for exit_row in exits]) if exits else None
        if exits and (exits_ledger_open_pct(prior) is None or _prior_stored != rec.open_size_percent):
            return False
        if not exits and rec.open_size_percent != Decimal(100):
            return False
        if not plan:
            if spot_cursor is not None:
                rec.native_entry_progress = {**previous, 'spot_exit_cursor': spot_cursor}
            return False
        # Compute the complete batch before writes: a malformed allocation must
        # not let a valid-looking prefix advance the checkpoint.
        remaining = prior['open_pct'] if exits else rec.open_size_percent
        stored_remaining = rec.open_size_percent
        staged = []
        for item in plan:
            # Declared remainder (written shares below 100) stays open after
            # the final target here too; only a stop or a fully allocated
            # position is terminal. Legacy finer shares classify by the
            # stored open result of the share (99.999% stores 0.00 and is
            # terminal; 33.333% x3 stores 0.01 and stays declared-open),
            # never by the raw ledger remainder.
            _remainder = declared_remainder_percent(rec.targets)
            stored_before = stored_remaining
            stored_after = (stored_open_after_shares(stored_before, [shares[item.target_index]])
                            if item.kind == 'TARGET' else stored_before)
            terminal = item.kind == 'STOP' or (dust_close_applies(stored_after, rec.targets) or (
                rec.exit_strategy == ExitStrategyEnum.CLOSE_AT_FINAL_TP and item.target_index == len(levels)
                and not (_remainder and _remainder > 0)
            ))
            # Written target allocation is preserved exactly, terminal
            # or not (99.999% / the third 33.333% never become the raw
            # ledger remainder); only a stop allocates the remainder.
            allocated = (remaining if item.kind == 'STOP'
                         else min(shares[item.target_index], remaining))
            exits.append({'price': item.written_price, 'pct': allocated})
            result = position_result(basis_entry, rec.side, exits)
            if exits_ledger_open_pct(result) is None or result['open_pct'] != remaining - allocated:
                return False
            staged.append((item, terminal, allocated, result, stored_before))
            remaining -= allocated
            stored_remaining = stored_after
            if terminal:
                break
        channels = [msg.telegram_channel_id for msg in self.repo.get_published_messages(session, rec.id)]
        if channels and self.outbox_service is None:
            return False
        session.info.pop(FOLLOWER_NOTICES_KEY, None)
        last = None
        for item, terminal_target, allocated, result, stored_before in staged:
            observed, written = item.observation, item.written_price
            detail = {'revision': revision, 'sequence': observed.sequence, 'venue_ts_ms': observed.venue_ts_ms,
                      'contract_price': str(written), 'observation_price': str(observed.price)}
            accounting = {'result_basis': result['basis'], 'entry_basis': str(basis_entry),
                          'original_close_percent': str(allocated),
                          'last_exit_basis': 'LAST_EXIT_ONLY',
                          'last_exit_price_return_pct': str(quantize_native_return(result['last_exit_price_return_pct']))}
            if result['weighted_price_return_pct'] is not None:
                accounting['weighted_price_return_pct'] = str(quantize_native_return(result['weighted_price_return_pct']))
            last = observed
            if item.kind == 'TARGET':
                self._stage_recommendation_target(session, rec, item.target_index, written, mode, detail)
                note_timed_effect(f'TP{item.target_index}_HIT', observed)
                if not terminal_target:
                    # The partial writer subtracts from the stored open
                    # size before this share; deriving it back from the
                    # raw ledger remainder would mis-store legacy finer
                    # shares (33.34 before the third 33.333%, not 33.33).
                    rec.open_size_percent = stored_before
                    _, _, partial = self._stage_recommendation_partial(
                        session, rec, allocated, written, mode=mode, evidence={**detail, **accounting, 'price': str(written)},
                    )
                    note_timed_effect('PARTIAL', observed)
                    await self._sync_tracked_trades_from_recommendation(
                        session, rec, 'SOURCE_PARTIAL', partial, mode=mode, defer_index=True,
                    )
                    self._enqueue_native_exit_notice(session, rec, channels, item, 'REPLY', result, allocated)
                    continue
                # The terminal target milestone records no allocation itself.
                # FINAL_CLOSE owns the full remaining share, including for
                # followers, so weighted accounting sees a nonzero final exit.
                reason = 'AUTO_FINAL'
            else:
                reason = 'SL_HIT'
            detail.update(accounting)
            detail['remaining_close_percent'] = str(allocated)
            detail['price'] = str(written)
            terminal = self._stage_recommendation_close(session, rec, written, reason=reason, mode=mode, evidence=detail)
            note_timed_effect('FINAL_CLOSE', observed)
            await self._sync_tracked_trades_from_recommendation(
                session, rec, 'SOURCE_CLOSED', terminal, mode=mode, defer_index=True,
            )
            self._enqueue_native_exit_notice(session, rec, channels, item, 'CLOSE', result, allocated)
            break
        rec.native_entry_progress = {**previous, 'verified_through': through, 'verified_prefix_sha256': digest,
                                     'checkpoint': point_record(last),
                                     **({'spot_exit_cursor': spot_cursor} if spot_cursor is not None else {})}
        # Durable follower rows/events are staged; private delivery is not yet
        # wired for this disabled native path. Never send pre-commit.
        session.info.pop(FOLLOWER_NOTICES_KEY, None)
        return True

    @staticmethod
    def _read_ordered_plan_events(rec, revision):
        from capitalguard.domain.entry_plan import EntryPlanEffect

        prior = []
        for event in sorted(rec.events or [], key=lambda row: row.id):
            data = event.event_data or {}
            if 'plan_effect' not in data:
                if event.event_type == 'PLAN_EVIDENCE_HELD' and data.get('mode') == 'NATIVE_PLAN' \
                        and data.get('revision') == revision:
                    continue  # tracking metadata, never an ordered effect
                if event.event_type != 'CREATED_PENDING' and not (
                        event.event_type.startswith('TP') and event.event_type.endswith('_HIT') and data.get('mode') == 'NATIVE_PLAN'):
                    return None
                continue
            if data.get('mode') != 'NATIVE_PLAN' or data.get('revision') != revision:
                return None
            prior.append(EntryPlanEffect.from_record(data['plan_effect']))
        return tuple(prior)

    def stage_selective_recovery_plan_effects(self, session, item_id, effects) -> bool:
        """Stage candle-proven plan effects on the existing writer.

        Selective recovery proved the crossing from final candles
        (single influencer, no competitor, written level governs);
        this only binds the row lock + committed revision and
        delegates to the one ordered entry-plan writer.  No scalar
        fallback, no invented price: the reducer re-validates the
        complete effect prefix against committed events.
        """
        rec = self.repo.get_for_update(session, item_id)
        if rec is None:
            return False
        revision = rec.native_acceptance_revision
        if not revision:
            return False
        return self._stage_ordered_entry_plan_locked(
            session, rec, revision, tuple(effects))

    def _stage_ordered_entry_plan_locked(self, session, rec, revision, effects, *, effect_points=()):
        """Stage one pre-verified effect suffix on the existing recommendation writer.

        The caller holds the same recommendation row lock as the other native
        lifecycle actions, after binding a complete venue order to acceptance.
        Plan allocations are reconstructed from the committed lifecycle events.
        """
        from capitalguard.domain.entry_plan import EntryPlan, EntryPlanEffect, ordered_entry_plan
        from capitalguard.application.services.native_stage_b_recovery import stage_b_eligibility_limits

        if rec is not None and self._expire_if_validity_passed(session, rec):
            return True
        if (rec is None or rec.native_order_kind != 'PLAN' or not revision or rec.native_acceptance_revision != revision
                or rec.status not in (RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE,
                                      RecommendationStatusEnum.CLOSED)
                or rec.profit_stop_active or rec.profit_stop_mode != 'NONE'
                or rec.is_shadow or not isinstance(rec.entry_plan_terms, dict) or not isinstance(effects, tuple)
                or not all(isinstance(e, EntryPlanEffect) for e in effects)):
            return False
        # Do not represent advanced terms through followers/channel notices that still carry only scalar entry.
        from capitalguard.domain.entry_plan import reviewed_plan_terms

        authorized_projection = reviewed_plan_terms(rec.native_order_kind, revision, rec.entry_plan_terms) is not None
        if (self._plan_projections_disagree(session, rec.id, rec.entry_plan_terms) if authorized_projection
                else self._has_linked_recommendation_delivery_or_follower(session, rec.id)):
            return False
        limits = stage_b_eligibility_limits(rec.native_eligible_at)
        if limits is None:
            return False
        terms = rec.entry_plan_terms
        try:
            plan = EntryPlan.from_terms(terms['legs'], terms['close_interval_ms'], terms['close_inclusive'])
            levels = {index: (_to_decimal(t['price']), _to_decimal(t['close_percent']))
                      for index, t in enumerate(rec.targets, 1)}
            # Legacy policy, as in the ordinary planner: a finer-than-
            # stored written share (33.333 + 66.667, total exactly 100)
            # never refuses the ordered plan — stop included — before
            # the planner sees it. It executes as written and the
            # stored open result decides terminal state.
            if (not levels or any(not p.is_finite() or not w.is_finite() or p <= 0 or not 0 < w <= 100
                                  for p, w in levels.values())
                    or not 0 < sum(w for _, w in levels.values()) <= Decimal(100)):
                return False
            prior = self._read_ordered_plan_events(rec, revision)
            if prior is None:
                return False
            for event in effects:
                if event.kind == 'TARGET' and levels.get(event.target) != (event.price, event.close_share):
                    return False
            bound = dict(symbol=rec.asset, market=rec.market, side=rec.side, stop=rec.stop_loss, eligible_at_ms=limits[1])
            initial = ordered_entry_plan(plan, tuple(prior), **bound)
            outcome = ordered_entry_plan(plan, (*prior, *effects), **bound)
            if initial is None or outcome is None or initial.events == outcome.events:
                return False
            expected = (RecommendationStatusEnum.CLOSED if initial.closed_share == 100
                        else RecommendationStatusEnum.ACTIVE if initial.fills else RecommendationStatusEnum.PENDING)
            # Stored stepwise remainder, not the raw written remainder:
            # a prior 33.333% exit stores 66.67%.
            _initial_stored = stored_open_after_shares(
                Decimal(100), [q for _p, q in initial.exits])
            if (rec.status != expected or _initial_stored is None
                    or rec.open_size_percent != _initial_stored):
                return False
            staged = []
            points_by_position = {point.sequence * 2: point for point in effect_points}
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            for prefix_end in range(len(initial.events) + 1, len(outcome.events) + 1):
                event = outcome.events[prefix_end - 1]
                if event.price >= Decimal('1e12') or event.price != event.price.quantize(Decimal('0.00000001')):
                    return False  # Do not publish a rounded or unrepresentable proven price.
                state = ordered_entry_plan(plan, outcome.events[:prefix_end], **bound)
                remaining = Decimal(100) - state.closed_share
                # The scalar column stores the stepwise stored result
                # of the written shares; a raw finer remainder
                # (66.667% after 33.333%) is stored 66.67%, never a
                # reason to refuse the planned effect.
                stored_remaining = stored_open_after_shares(
                    Decimal(100), [q for _p, q in state.exits])
                if stored_remaining is None:
                    return False
                accounting = {}
                if state.exits:
                    result = position_result(state.entry_basis, rec.side, [{'price': p, 'pct': q} for p, q in state.exits])
                    if exits_ledger_open_pct(result) is None or result['open_pct'] != remaining:
                        return False
                    accounting.update(result_basis=result['basis'],
                                      last_exit_basis='LAST_EXIT_ONLY',
                                      last_exit_price_return_pct=str(quantize_native_return(result['last_exit_price_return_pct'])),
                                      # One governing basis on planned capital
                                      # (owner 2026-12-23), present and
                                      # historical: per-leg capital-weighted,
                                      # identical to replay measurement;
                                      # unfunded declared, never normalized.
                                      result_capital_basis='PLANNED',
                                      result_accounting='PLANNED_PER_LEG_V1',
                                      entry_fills=[[str(price), str(plan.legs[index].share)]
                                                   for index, price in state.fills],
                                      unfunded_share=str(Decimal(100) - state.funded_share))
                    if result['weighted_price_return_pct'] is not None:
                        planned = state.planned_return_pct(plan, rec.side)
                        if planned is None:
                            return False
                        accounting['weighted_price_return_pct'] = str(quantize_native_return(planned))
                detail = {'revision': revision, 'plan_effect': event.as_record(), 'price': str(event.price),
                          'entry_basis': str(state.entry_basis), 'funded_share': str(state.funded_share),
                          'notice_remaining_pct': str(stored_remaining),
                          'cancelled_entry_legs': list(state.cancelled), **accounting}
                point = points_by_position.get(event.position)
                if event.final_candle is not None:
                    detail['plan_venue_clock'] = {'basis': 'FINAL_CANDLE_END', 'utc': (
                        epoch + timedelta(milliseconds=event.final_candle.end_ms)).isoformat()}
                elif point is not None and event.evidence_id == f'{point.series.source}:trade:{point.sequence}':
                    stamp = point.venue_ts_us
                    if stamp is None and type(point.venue_ts_ms) is int:
                        stamp = point.venue_ts_ms * 1000
                    if type(stamp) is int and stamp > 0:
                        detail['plan_venue_clock'] = {'basis': 'VENUE_POINT', 'utc': (
                            epoch + timedelta(microseconds=stamp)).isoformat()}
                staged.append((event, state, detail))
        except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
            return False
        # The complete prefix was valid. Only now stage the existing lifecycle transitions.
        prior_event_id = max((row.id for row in rec.events), default=0)
        for event, state, detail in staged:
            if event.kind == 'FILL':
                if rec.status == RecommendationStatusEnum.PENDING:
                    self._stage_pending_recommendation_activation(session, rec, {'mode': 'NATIVE_PLAN', **detail})
                else:
                    session.add(RecommendationEvent(recommendation_id=rec.id, event_type='ENTRY_LEG_FILLED',
                                                    event_data={'mode': 'NATIVE_PLAN', **detail}))
                continue
            if event.kind == 'TARGET':
                # The TP<n>_HIT row is a derived marker of the same logical
                # transition the partial/close below records; plan_effect
                # belongs to that row alone (_read_ordered_plan_events
                # reconstructs prior effects from plan_effect rows and
                # explicitly skips TP hits, so duplicating it here would
                # double-count the target effect).  Carry only the venue
                # clock, so /events can name this event's own time instead
                # of only the shared save time.
                self._stage_recommendation_target(
                    session, rec, event.target, event.price, 'NATIVE_PLAN',
                    evidence=({'plan_venue_clock': detail['plan_venue_clock']}
                              if 'plan_venue_clock' in detail else None))
            if state.closed_share == 100:
                self._stage_recommendation_close(session, rec, event.price,
                    reason='SL_HIT' if event.kind == 'STOP' else 'AUTO_FINAL', mode='NATIVE_PLAN', evidence=detail)
            else:
                self._stage_recommendation_partial(session, rec, event.close_share, event.price,
                                                    mode='NATIVE_PLAN', evidence={**detail, 'observed_return_pct':
                                                        float(price_return_pct(state.entry_basis, event.price, rec.side))})
        session.flush()
        if authorized_projection and getattr(self, 'outbox_service', None):
            channels = [msg.telegram_channel_id for msg in self.repo.get_published_messages(session, rec.id)]
            if channels:
                rows = session.query(RecommendationEvent).filter(
                    RecommendationEvent.recommendation_id == rec.id,
                    RecommendationEvent.id > prior_event_id,
                ).order_by(RecommendationEvent.id).all()
                for row in rows:
                    if row.event_type.startswith('TP') and row.event_type.endswith('_HIT'):
                        # Target and its derived partial/close are one logical target transition.
                        continue
                    self.outbox_service.enqueue_operation(session, rec.id, channels, 'REPLY',
                        f'plan-event:{row.id}', payload={'plan_event_id': row.id})
                    analyst_chat = (session.query(User.telegram_user_id)
                                    .join(Recommendation, Recommendation.analyst_id == User.id)
                                    .filter(Recommendation.id == rec.id).scalar())
                    if type(analyst_chat) is int and analyst_chat > 0:
                        self.outbox_service.enqueue_operation(
                            session, rec.id, [analyst_chat], 'FOLLOWER_NOTICE',
                            f'analyst:plan-event:{row.id}',
                            payload={'plan_event_id': row.id,
                                     'notice_event_seq': row.id,
                                     'supersede_scope': f'analyst:{rec.id}'})
                self.outbox_service.enqueue_operation(session, rec.id, channels, 'UPDATE',
                    f'plan:{revision}:{staged[-1][0].position}')
        return True

    def _enqueue_native_exit_notice(self, session, rec, channels, item, operation, result, allocated):
        if channels:
            key = f'native:{rec.native_acceptance_revision}:{item.observation.sequence}:{item.target_index or "stop"}'
            weighted = result.get('weighted_price_return_pct')
            result_suffix = f' · النتيجة الكلية {face_percent(weighted)}' if weighted is not None else ''
            if item.kind == 'STOP':
                icon = '🛑'
                phrase = ('أُغلق المتبقي عند الوقف' if allocated is not None and result.get('closed_pct') not in (None, allocated)
                          else 'أُغلقت عند الوقف') + result_suffix
            elif operation == 'CLOSE':
                icon, phrase = '🏆', 'أُغلقت عند الهدف الأخير' + result_suffix
            else:
                icon = '✅'
                phrase = f'تحقّق الهدف {item.target_index} عند {face_price(item.written_price)}'
            text = event_line(icon, rec.asset, rec.side, phrase)
            self.outbox_service.enqueue_operation(session, rec.id, channels, operation, key, payload={'text': text})

    @staticmethod
    def expire_pending_locked(session, rec_id, now) -> bool:
        """Locked validity transition for the sweep: recheck under the row
        lock so a rec activated before validity is never closed."""
        rec = (session.query(Recommendation)
               .filter(Recommendation.id == rec_id)
               .with_for_update().populate_existing().first())
        if (rec is None or rec.status != RecommendationStatusEnum.PENDING
                or rec.valid_until is None):
            return False
        valid_until = rec.valid_until if rec.valid_until.tzinfo else rec.valid_until.replace(tzinfo=timezone.utc)
        if valid_until > now:
            return False
        rec.status = RecommendationStatusEnum.CLOSED
        rec.closed_at = valid_until
        session.flush()
        return True

    def _expire_if_validity_passed(self, session, rec) -> bool:
        """Stage EXPIRED instead of activation at/after analyst validity.

        Inline staging (no commit) so locked native/plan transactions keep
        their atomicity; a rec activated before validity is never closed.
        """
        if rec is None or rec.status != RecommendationStatusEnum.PENDING:
            return False
        valid_until = getattr(rec, 'valid_until', None)
        if valid_until is None:
            return False
        valid_until = valid_until if valid_until.tzinfo else valid_until.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) < valid_until:
            return False
        rec.status = RecommendationStatusEnum.CLOSED
        rec.closed_at = valid_until
        session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type='EXPIRED',
            event_data={'valid_until': valid_until.isoformat()}))
        _flush = getattr(session, 'flush', None)
        if callable(_flush):
            _flush()  # no autoflush in production sessions
        # Durable with the transition itself: channel reply + card update
        # are staged in this same transaction, so no crash window can
        # leave the card showing pending after expiry commits.
        try:
            from capitalguard.infrastructure.db.models import PublishedMessage
            from capitalguard.application.services.publication_outbox_service import PublicationOutboxService
            from capitalguard.interfaces.formatting.channel_lifecycle import event_line
            channels = [m.telegram_channel_id for m in session.query(PublishedMessage)
                        .filter_by(recommendation_id=rec.id).all()]
            if channels and getattr(self, 'notifier', None) is not None:
                outbox = PublicationOutboxService(self.repo, self.notifier)
                outbox.enqueue_operation(
                    session, rec.id, channels, "REPLY", f"expired:{rec.id}",
                    payload={"text": event_line(
                        '⌛', rec.asset, rec.side,
                        'انتهت صلاحية التوصية دون دخول · لا نتيجة')})
                outbox.enqueue_operation(
                    session, rec.id, channels, "UPDATE", f"expired-card:{rec.id}")
        except Exception:
            logger.exception("expiry channel staging failed rec=%s", rec.id)
            raise
        return True

    @staticmethod
    def _stage_pending_recommendation_activation(session: Session, rec: Recommendation, event_data: dict, *, event_at=None) -> None:
        """The sole activation transition; callers already hold the locked pending row."""
        rec.status = RecommendationStatusEnum.ACTIVE
        rec.activated_at = event_at if event_at is not None else datetime.now(timezone.utc)
        session.add(RecommendationEvent(recommendation_id=rec.id, event_type='ACTIVATED', event_data=event_data,
                                        **({'event_timestamp': event_at} if event_at is not None else {})))

    async def process_activation_event(self, item_id: int, activation_price=None, late: bool = False, *, venue_crossing: ScalarCrossing | None = None):
        with session_scope() as s:
            rec = self.repo.get_for_update(s, item_id)
            if rec is None or rec.status != RecommendationStatusEnum.PENDING or getattr(rec, 'native_order_kind', None) is not None:
                return
            _valid_until = getattr(rec, 'valid_until', None)
            if _valid_until is not None:
                _valid_until = _valid_until if _valid_until.tzinfo else _valid_until.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= _valid_until:
                    from capitalguard.application.services.pending_reminder_service import expire_due_pending
                    expire_due_pending(s, datetime.now(timezone.utc), self.notifier)
                    return
            venue_crossing = _scoped_scalar_crossing(rec, venue_crossing)
            event_data = {"mode": "AUTO", **scalar_crossing_fields(venue_crossing)}
            if activation_price is not None:
                rec.entry_activation_price = _to_decimal(activation_price)
                rec.entry_activation_late = bool(late)
                event_data.update({"activation_price": str(activation_price), "late": bool(late)})
            self._stage_pending_recommendation_activation(s, rec, event_data)

            # H2 keeps its existing re-seed and notification behavior.
            _alerts = getattr(self, "alert_service", None)
            if _alerts:
                _alerts.reseed_engine_state_for_recommendation(rec)
            await self.notify_reply(rec.id, event_line(
                '▶️', rec.asset, rec.side,
                f"تفعّلت التوصية عند {face_price(getattr(rec, 'entry_activation_price', None) or rec.entry)}"
                + (' · سُجّل بمراجعة تاريخية'
                   if getattr(venue_crossing, 'source', None) == 'ORDERED_REPLAY_AGGTRADE' else '')),
                db_session=s)
            await self._commit_and_dispatch(s, rec, rebuild_alerts=True)

    @staticmethod
    def _stage_pending_recommendation_invalidation(session: Session, rec: Recommendation, event_data: dict, *, event_at=None) -> None:
        rec.status = RecommendationStatusEnum.CLOSED
        rec.closed_at = event_at if event_at is not None else datetime.now(timezone.utc)
        session.add(RecommendationEvent(recommendation_id=rec.id, event_type='INVALIDATED', event_data=event_data,
                                        **({'event_timestamp': event_at} if event_at is not None else {})))

    async def process_invalidation_event(self, item_id: int):
         with session_scope() as s:
             rec = self.repo.get_for_update(s, item_id)
             if rec and rec.status == RecommendationStatusEnum.PENDING and getattr(rec, 'native_order_kind', None) is None:
                 self._stage_pending_recommendation_invalidation(s, rec, {"mode": "AUTO"})
                 
                 # ✅ FIXED: Added await (from v106)
                 await self.notify_reply(rec.id, event_line('⛔', rec.asset, rec.side,
                'أُبطلت قبل التفعيل · لا دخول ولا نتيجة'), db_session=s)
                 
                 if self.alert_service: 
                     await self.alert_service.remove_single_trigger("recommendation", rec.id)
                 
                 await self._commit_and_dispatch(s, rec, rebuild_alerts=False)

    # --- UserTrade Lifecycle ---
    
    @staticmethod
    def _personal_marker_blocks(trade: UserTrade, at: datetime, source: str, now: Optional[datetime] = None) -> bool:
        """M3 retro: the replay boundary for a personal row, the same rule the WATCH writers apply. With a marker set, a REPLAY event
        is allowed only strictly BEFORE it and a LIVE one only AT or AFTER it. No marker: nothing is blocked (live callers unchanged)."""
        marker = trade.replay_marker_at
        if marker is None:
            return False
        marker = marker if marker.tzinfo else marker.replace(tzinfo=timezone.utc)
        if source == "REPLAY":
            return at >= marker
        return (now or datetime.now(timezone.utc)) < marker

    async def process_user_trade_activation_event(self, item_id: int, event_time: Optional[datetime] = None, source: str = "LIVE",
                                                  price: Optional[Decimal] = None):
        if source not in ("LIVE", "REPLAY"):
            raise ValueError("Unknown personal event source.")
        if source == "REPLAY" and event_time is None:
            raise ValueError("A replayed personal event needs its own event time.")
        with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(
                UserTrade.id == item_id
            ).with_for_update().first()

            # Smart Forwarding M1b: a WATCH item is tracked outside the portfolio and is never activated by a price
            # touch. Only a personal trade (tracking_kind NULL or PERSONAL) may auto-activate.
            if trade is not None and not trade.is_personal:
                return

            if trade and source == "REPLAY":
                # M3 retro: the entry the fresh simulation found, written at its own candle time under a unique key, silently.
                at = event_time if event_time.tzinfo else event_time.replace(tzinfo=timezone.utc)
                if trade.status != UserTradeStatusEnum.PENDING_ACTIVATION or self._personal_marker_blocks(trade, at, "REPLAY"):
                    return False
                if any(e.event_type == "ACTIVATED" for e in (trade.events or [])):
                    return False
                if not self._write_replay_activation(s, trade, at, price):
                    return False
                trade.status = UserTradeStatusEnum.ACTIVATED
                trade.activated_at = at
                await self._commit_and_dispatch(s, trade, rebuild_alerts=True)
                return True

            if trade and trade.status in (
                UserTradeStatusEnum.PENDING_ACTIVATION,
                UserTradeStatusEnum.WATCHLIST,
            ):
                if self._personal_marker_blocks(trade, datetime.now(timezone.utc), "LIVE"):
                    return
                trade.status = UserTradeStatusEnum.ACTIVATED
                trade.activated_at = datetime.now(timezone.utc)
                s.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type="ACTIVATED",
                    event_data={"mode": "AUTO"},
                ))
                self._stage_trade_notice(s, trade, "▶️ تفعّلت الصفقة",
                                         f"الأصل: <b>#{trade.asset}</b>", mode="AUTO")
                await self._commit_and_dispatch(s, trade, rebuild_alerts=True)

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
        self._stage_trade_notice(
            db_session, trade, "▶️ تفعّلت الصفقة",
            f"الأصل: <b>#{trade.asset}</b> · الدخول: <code>{_format_price(activation_price)}</code>",
            mode="EXPLICIT_CONTINUUM")
        await self._commit_and_dispatch(db_session, trade, rebuild_alerts=True)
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
        if getattr(trade, 'entry_plan_terms', None) is not None:
            raise ValueError('A linked plan monitor cannot become a scalar position.')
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
                
                self._stage_trade_notice(s, trade, "❌ أُبطلت الصفقة",
                                         f"السعر: <code>{_format_price(price)}</code>", mode="AUTO")
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)

    # M3: a WATCH item has one terminal state, CANCELLED (no market exit, no PnL), reached by a stop touch, the first
    # target touch, or age. Written here only (the single state writer); the alert engine just reports which happened.
    # CANCELLED: the row owner's own answer to the weekly tracked-items awareness notice (owner 86489571;
    # Waffar's applied interpretation declared in the policy PR). Never produced automatically by anything.
    WATCH_TERMINAL_EVENTS = {"STOP_TOUCHED": "WATCH_STOP_TOUCHED", "TARGET_REACHED": "WATCH_TARGET_REACHED", "EXPIRED": "WATCH_EXPIRED", "CANCELLED": "WATCH_CANCELLED"}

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

    def _write_replay_activation(self, s: Session, trade: UserTrade, at: datetime, price, settled: bool = False) -> bool:
        """The ONE shape of a replayed personal entry (reviewer demand): the writer's REPLAY branch and the settlement share it, so
        the event shape exists once. `settled` marks an entry the settlement itself wrote (the interrupted sequence never did)."""
        return self.add_keyed_event(s, trade, "ACTIVATED", at, {"mode": "REPLAY", "at": at.isoformat(),
                                                                "price": str(price) if price is not None else None,
                                                                **({"settled": True} if settled else {})})

    def _write_replay_tp(self, s: Session, trade: UserTrade, idx: int, price, at: datetime, close_percent,
                         settled: bool = False) -> bool:
        """The ONE shape of a replayed personal target touch (reviewer demand): the writer's REPLAY branch and the settlement share
        it, so the event shape exists once. `settled` marks a target the settlement itself wrote (the interrupted sequence never did)."""
        return self.add_keyed_event(s, trade, f"TP{idx}_HIT", at,
                                    {"price": str(price), "amount": float(close_percent), "mode": "REPLAY", "at": at.isoformat(),
                                     **({"settled": True} if settled else {})})

    async def process_watch_target_event(self, item_id: int, index: int, price: Decimal,
                                         event_time: Optional[datetime] = None, source: str = "LIVE") -> bool:
        """P3 (the switch is removed; this is the one behaviour): a NON-terminal WATCH target touch (every target before the last).
        Appends WATCH_TP{index}_HIT once per item (checked under the row lock, so a repeat or a race writes nothing twice). Never
        changes the status and never closes the item; the same row guards and the same replay boundary as the terminal writer
        (LIVE owns the marker and after, REPLAY strictly before it). With event_time (a replayed touch, e.g. the Follow gap fill)
        the event is written under its unique key at its OWN time, so a retry is a no-op."""
        if source not in ("LIVE", "REPLAY"):
            raise ValueError("Unknown WATCH event source.")
        if source == "REPLAY" and event_time is None:
            raise ValueError("A replayed WATCH event needs its own event time.")
        event_type = f"WATCH_TP{int(index)}_HIT"
        with session_scope() as s:
            trade = s.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
            if (trade is None or trade.is_personal or trade.status != UserTradeStatusEnum.WATCHLIST
                    or getattr(trade, 'entry_plan_terms', None) is not None):
                return False
            now = datetime.now(timezone.utc)
            at = event_time or now
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            marker = trade.replay_marker_at
            if marker is not None:
                marker = marker if marker.tzinfo else marker.replace(tzinfo=timezone.utc)
                if (source == "REPLAY" and at >= marker) or (source == "LIVE" and now < marker):
                    return False
            if any(e.event_type == event_type for e in trade.events):
                return False
            if event_time is not None:
                return self.add_keyed_event(s, trade, event_type, at,
                                            {"index": int(index), "price": str(price), "at": at.isoformat(), "tracking": "FULL"})
            s.add(UserTradeEvent(user_trade_id=trade.id, event_type=event_type,
                                 event_data={"index": int(index), "price": str(price), "at": now.isoformat(), "tracking": "FULL"}))
            self._stage_trade_notice(
                s, trade, f"👁️ بلغت المراقبة الهدف {int(index)}",
                f"الأصل: <b>#{trade.asset}</b> · السعر: <code>{_format_price(price)}</code> · "
                f"الدخول: <code>{_format_price(trade.entry)}</code> · لم تُفتح صفقة ولم تُسجّل نتيجة. "
                f"الخطوة: تابع المراقبة أو حوّلها إلى صفقة شخصية.",
                mode="AUTO", event_key=f"watch-tp:{trade.id}:{int(index)}")
            self._stage_durable_notices(s)
            self._stage_tick_result_rows(s, trade)
            s.commit()
            await self._flush_follower_notices(s)
        return True

    async def process_watch_terminal_event(self, item_id: int, reason: str, price: Optional[Decimal] = None,
                                           event_time: Optional[datetime] = None, source: str = "LIVE",
                                           detail: Optional[Dict[str, Any]] = None):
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
            if (trade is None or trade.is_personal or trade.status != UserTradeStatusEnum.WATCHLIST
                    or getattr(trade, 'entry_plan_terms', None) is not None):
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
            if detail:
                data.update({k: v for k, v in detail.items() if k not in data})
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
            if source == "LIVE":
                reason_ar = {
                    "STOP_TOUCHED": "بلغ السعر وقف الخسارة",
                    "TARGET_REACHED": "بلغ السعر الهدف الأخير",
                    "EXPIRED": "انتهت مدة المراقبة",
                    "CANCELLED": "أنهيتَ المراقبة",
                }.get(reason, "انتهت المراقبة")
                self._stage_trade_notice(
                    s, trade, "👁️ انتهت المراقبة",
                    f"الأصل: <b>#{trade.asset}</b> · السبب: {reason_ar}"
                    + (f" عند <code>{_format_price(price)}</code>" if price is not None else "")
                    + f" · الدخول: <code>{_format_price(trade.entry)}</code> · "
                      f"الوقف: <code>{_format_price(trade.stop_loss)}</code> · "
                      f"لم تُفتح صفقة ولم تُسجّل نتيجة. "
                      f"الخطوة: يمكنك تحويلها إلى صفقة شخصية أو تجاهلها.",
                    mode="AUTO", event_key=f"watch-end:{trade.id}:{reason}")
            await self._commit_and_dispatch(s, trade, rebuild_alerts=False)

    @classmethod
    def write_follow_gap_partial(cls, session, item_id: int, covered_until: datetime, why: str) -> bool:
        """The gap between a card's run and the Follow press could not be fully checked: one deterministic WATCH_REPLAY_PARTIAL event
        (keyed at the post time, so a repeat writes nothing twice), no marker, no number. Live tracking carries on from now."""
        t = session.get(UserTrade, item_id)
        if t is None or t.is_personal or t.original_published_at is None:
            return False
        return cls.add_keyed_event(session, t, "WATCH_REPLAY_PARTIAL", t.original_published_at,
                                   {"reason": why, "covered_until": covered_until.isoformat()})

    @staticmethod
    def evaluate_follow_gap(session, signal_id: int, candles, now: datetime, from_publish: bool = False, run_id: Optional[int] = None,
                           personal: bool = False) -> Dict[str, Any]:
        """PR3 gap fill: continue the historical run of `signal_id` over `candles` (the minutes between its coverage end and now) with the
        ONE evaluator, replay_candles, resuming from the state the stored events give (the engine's own `initial_state` mechanism).
        It runs inside a SAVEPOINT that is rolled back, so no historical event is written; only the verdict is read.
        Returns {"status": "OPEN", "tp_events"} or {"status": "ENDED", "reason": STOP_TOUCHED|TARGET_REACHED, "price", "at", "tp_events"}.
        A stop wins over a target (replay_candles, called without a run id as here, records a stop+target candle as SL, the conservative
        reading; it never emits AMBIGUOUS in this call). P3: only the LAST target ends it; every earlier target touch is returned in
        tp_events ({"index", "price", "at"}) so the caller records each as its own WATCH_TP{index}_HIT event after the commit."""
        from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
        from capitalguard.application.services.adaptive_historical_replay import LifecycleState
        from capitalguard.infrastructure.db.models import HistoricalSignalEvent
        candles = list(candles)
        R = HistoricalMarketReplayService()
        signal, _entry, stop, levels = R._signal_levels(session, signal_id)
        if from_publish:   # item 1c: a full run from the publish time on the candles the caller fetched for the CONFIRMED series with the INITIAL state (the same one the
            # adaptive G6 run starts from); the events stored for the card (another series) are never read.
            state = LifecycleState(
                activated=False, hit_target_indices=frozenset(), remaining_target_indices=frozenset(range(1, len(levels) + 1)),
                current_stop=stop, lifecycle_state="PENDING_ORDER", last_processed_timestamp=None)
        else:
            _q = session.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id == signal_id)
            if run_id is not None:   # M3 retro: the adopted run's own events, so a reprocessed signal's other runs never mix in
                _q = _q.filter(HistoricalSignalEvent.replay_run_id == int(run_id))
            stored = _q.order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id).all()
            hit = {int(e.event_type[2:]) for e in stored if e.event_type.startswith("TP") and e.event_type[2:].isascii() and e.event_type[2:].isdigit()}
            activated = bool(hit) or any(e.event_type == "ACTIVATED" for e in stored)
            state = LifecycleState(
                activated=activated, hit_target_indices=frozenset(hit),
                remaining_target_indices=frozenset(set(range(1, len(levels) + 1)) - hit), current_stop=stop,
                lifecycle_state="ACTIVE_POSITION" if activated else "PENDING_ORDER",
                last_processed_timestamp=max((e.event_timestamp for e in stored), default=None))
        sp = session.begin_nested()
        try:
            events = R.replay_candles(session, signal_id=signal_id, candles=list(candles), replay_end=now, interval="1m",
                                      fetched_at=now, initial_state=state)
            seen = [(e.event_type, e.event_timestamp, e.price) for e in events]
        finally:
            sp.rollback()
        verdict = LifecycleService._follow_verdict(seen, levels, stop)
        # M3 retro: a stop touched while the entry was still unfilled. The live engine invalidates such a pending order; the replay walk
        # only ignores it, so this is read here from the same candles (the only extra read) and the personal path rejects on it.
        if personal and not from_publish and not state.activated and not any(k == "ACTIVATED" for k, _a, _p in seen) and stop is not None:
            side = str(signal.side or "").upper()
            if any(R._candle_stop_hit(side, c, stop) for c in candles):
                verdict["stop_before_entry"] = True
        return verdict

    @staticmethod
    def _follow_verdict(seen, levels, stop) -> Dict[str, Any]:
        tp_events = []
        activated = next(({"at": at, "price": Decimal(str(price)) if price is not None else None} for kind, at, price in seen if kind == "ACTIVATED"), None)
        for kind, at, price in seen:
            if kind == "SL":
                return {"status": "ENDED", "reason": "STOP_TOUCHED", "price": Decimal(str(price)) if price is not None else stop, "at": at,
                        "tp_events": tp_events, **({"activated": activated} if activated else {})}
            if kind.startswith("TP"):
                idx = int(kind[2:]) if kind[2:].isascii() and kind[2:].isdigit() else len(tp_events) + 1
                tp_events.append({"index": idx, "price": Decimal(str(price)) if price is not None else None, "at": at})
                if idx >= len(levels):
                    return {"status": "ENDED", "reason": "TARGET_REACHED", "price": Decimal(str(price)) if price is not None else None,
                            "at": at, "tp_events": tp_events, **({"activated": activated} if activated else {})}
        return {"status": "OPEN", "tp_events": tp_events, **({"activated": activated} if activated else {})}

    @staticmethod
    def personal_retro_plan(session, signal_id: int, run_id: int, coverage_end: datetime, verdict: Optional[Dict[str, Any]],
                            close_percents: List[Decimal]) -> Dict[str, Any]:
        """M3 retro, the ONE place the state of a personal card is assembled: the adopted run's stored events strictly before its coverage end
        (entry and targets, with their own times) plus the gap verdict of the same evaluator. Pure: nothing is written.
        Returns {"reject": code|None, "entry": {at, price}|None, "tps": [{index, price, at}]}. A card is REJECTED when the walk ended it (stop,
        last target, stop and target in one candle), when a stop was touched before the entry, when the replayed targets would close the
        trade (last target with no declared remainder, or dust under 0.1 where none was declared), or when there is no verdict. The ENDED and WOULD_CLOSE rejects still carry the
        assembled entry and targets: the retry settlement writes what the interrupted sequence missed before it settles (85437728)."""
        from capitalguard.infrastructure.db.models import HistoricalSignalEvent
        if verdict is None:
            return {"reject": "NO_VERDICT", "entry": None, "tps": []}
        if verdict.get("stop_before_entry"):
            return {"reject": "STOP_BEFORE_ENTRY", "entry": None, "tps": []}
        end = coverage_end if coverage_end.tzinfo else coverage_end.replace(tzinfo=timezone.utc)
        stored = session.query(HistoricalSignalEvent).filter(
            HistoricalSignalEvent.signal_id == signal_id, HistoricalSignalEvent.replay_run_id == int(run_id)).order_by(
            HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id).all()
        entry = None
        tps: Dict[int, Dict[str, Any]] = {}
        for e in stored:
            at = e.event_timestamp if e.event_timestamp.tzinfo else e.event_timestamp.replace(tzinfo=timezone.utc)
            if at >= end:
                continue
            if e.event_type == "ACTIVATED" and entry is None:
                entry = {"at": at, "price": Decimal(str(e.price)) if e.price is not None else None}
            elif e.event_type.startswith("TP") and e.event_type[2:].isascii() and e.event_type[2:].isdigit():
                tps.setdefault(int(e.event_type[2:]), {"index": int(e.event_type[2:]), "price": Decimal(str(e.price)) if e.price is not None else None, "at": at})
            elif e.event_type in ("SL", "AMBIGUOUS", "EXPIRED"):
                return {"reject": "ENDED", "entry": None, "tps": []}
        if entry is None and verdict.get("activated"):
            entry = verdict["activated"]
        for tp in verdict.get("tp_events") or []:
            tps.setdefault(int(tp["index"]), {"index": int(tp["index"]), "price": tp.get("price"), "at": tp["at"]})
        if tps and entry is None:
            entry = {"at": min(t["at"] for t in tps.values()), "price": None}
        tps_list = [tps[i] for i in sorted(tps, key=lambda i: (tps[i]["at"], i))]
        # A declared positive remainder (written shares below 100, however
        # small) stays open after the final target: reaching it is not an
        # end, and its dust is never a would-close. An unstated/total-100
        # split keeps the old final/dust closing rules.
        _targets = [{"close_percent": cp} for cp in (close_percents or [])]
        _remainder = declared_remainder_percent(_targets)
        _declared_open = _remainder is not None and _remainder > 0
        if verdict.get("status") == "ENDED" and not (
                _declared_open and verdict.get("reason") == "TARGET_REACHED"):
            # the entry and the targets are carried too: the retry settlement needs them (85437728)
            return {"reject": "ENDED", "entry": entry, "tps": tps_list}
        open_size = Decimal("100")
        for idx in sorted(tps):
            cp = close_percents[idx - 1] if 0 < idx <= len(close_percents) else Decimal("0")
            # Legacy policy: classify by the stored open result of each
            # share, as the live writer stores it — a raw 0.001%
            # remainder (99.999%) stores 0.00 and would close, while
            # 33.333% x3 stores 0.01 and stays declared-open.
            _stored = stored_open_after_shares(open_size, [_to_decimal(cp)])
            open_size = _stored if _stored is not None else open_size - _to_decimal(cp)
            if (idx >= len(close_percents) and not _declared_open) or dust_close_applies(
                    open_size, _targets):
                return {"reject": "WOULD_CLOSE", "entry": entry, "tps": tps_list}
        return {"reject": None, "entry": entry, "tps": tps_list}

    @staticmethod
    def adopt_historical_run_boundary(session, item_id: int, covered_until: datetime, allow_personal: bool = False) -> bool:
        """PR3+M4 (single source = the historical run). The historical simulation that produced the card already walked the candles
        from the ORIGINAL publish time with replay_candles (the one evaluator). Following an OPEN result adopts that run's
        coverage end as the replay marker: the run owns everything strictly before it, live tracking owns the marker and after.
        Nothing is re-walked here and no second evaluator exists. Returns False (writes nothing) for a row that is not a WATCH item
        in WATCHLIST, or one that already has a marker."""
        if covered_until is None:
            return False
        if covered_until.tzinfo is None:
            covered_until = covered_until.replace(tzinfo=timezone.utc)
        t = session.query(UserTrade).filter(UserTrade.id == item_id).with_for_update().first()
        _ok_row = t is not None and (
            (t.is_personal and allow_personal and t.status in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.ACTIVATED))
            or (not t.is_personal and t.status in (UserTradeStatusEnum.WATCHLIST,)))   # M3 retro: a personal row only when the caller says so
        if not _ok_row or t.replay_marker_at is not None:
            logger.info("Follow adopt refused: item=%s found=%s personal=%s status=%s marker_set=%s", item_id, t is not None,
                        None if t is None else bool(t.is_personal), None if t is None else str(t.status),
                        None if t is None else t.replay_marker_at is not None)
            return False
        t.replay_marker_at = covered_until
        return True

    async def process_user_trade_sl_hit_event(self, item_id: int, price: Decimal):
         with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(UserTrade.id == item_id).with_for_update().first()
            if trade and trade.status == UserTradeStatusEnum.ACTIVATED and trade.is_personal:
                stuck = self._stuck_final_evidence(
                    trade.targets, trade.events, trade.open_size_percent)
                if stuck is not None:
                    await self.process_user_trade_tp_hit_event(
                        item_id, stuck[0], stuck[1] or Decimal(0),
                        _stuck_recovery=True)
                    return  # M2: a WATCH item's stop touch is never a closed trade
                pnl = float(price_return_pct(trade.entry, price, trade.side))
                trade.status = UserTradeStatusEnum.CLOSED
                trade.close_price = price
                trade.pnl_percentage = Decimal(str(pnl))
                for _k, _v in _close_fields(trade.entry, trade.side, trade.events, price, trade.open_size_percent, Decimal(str(pnl))).items():
                    setattr(trade, _k, _v)
                pnl = float(trade.pnl_percentage) if trade.pnl_percentage is not None else pnl
                _result = (f"النتيجة: <b>{float(trade.pnl_percentage):.2f}%</b>"
                           if trade.pnl_percentage is not None
                           else "النتيجة غير متاحة؛ حصة الخروج غير مثبتة")
                trade.open_size_percent = Decimal("0")
                trade.closed_at = datetime.now(timezone.utc)
                s.add(UserTradeEvent(
                    user_trade_id=trade.id,
                    event_type="SL_HIT",
                    event_data={"price": str(price), "pnl": pnl, "mode": "AUTO"}
                ))
                self._stage_trade_notice(
                    s, trade, "🛑 تحقق وقف الخسارة Stop Loss",
                    f"الأصل: <b>#{trade.asset}</b> · السعر: <code>{_format_price(price)}</code> · {_result}",
                    mode="AUTO")
                # State, SL_HIT event and the matching notice save
                # first, in one commit; the trigger is dropped only
                # after that save succeeds, so a failed save never
                # leaves an ACTIVATED row with no trigger watching it.
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                if self.alert_service:
                    await self.alert_service.remove_single_trigger("user_trade", item_id)

    async def process_user_trade_tp_hit_event(self, item_id: int, target_index: int, price: Decimal,
                                              event_time: Optional[datetime] = None, source: str = "LIVE",
                                              _stuck_recovery: bool = False):
        # Same contract as process_tp_hit_event: an ordinary event
        # with a missing, non-finite or non-positive price is
        # refused before any session is opened, so no event, close,
        # PnL or notice is written for a bad stored target. Proven
        # stuck recovery (the personal stop writer, which already
        # read the stored evidence under lock) is the separate
        # internal path and settles at the recorded/written price.
        if not _stuck_recovery and (
                not isinstance(price, Decimal) or not price.is_finite()
                or price <= 0):
            raise ValueError("Exit price invalid.")
        with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(
                UserTrade.id == item_id
            ).with_for_update().first()
            
            if not trade or trade.status != UserTradeStatusEnum.ACTIVATED or not trade.is_personal:  # M2: a target touch on a WATCH item is never recorded as an execution
                return
            
            event_type = f"TP{target_index}_HIT"
            recorded = next((e for e in (trade.events or []) if e.event_type == event_type), None)
            if recorded is not None:
                # Legacy settlement, mirroring the recommendation writer:
                # final target recorded, stored open 0.00, row still
                # ACTIVATED. A repeat live callback settles the stored
                # result at the recorded price — no duplicate target
                # event, and a stored remainder still open (0.05%) is
                # never settled away. Replay keeps its silent contract.
                targets = trade.targets or []
                if (source == "LIVE" and targets and target_index == len(targets)
                        and _to_decimal(trade.open_size_percent) == 0):
                    recorded_data = recorded.event_data if isinstance(recorded.event_data, dict) else {}
                    recorded_price = _to_decimal(recorded_data.get("price"))
                    try:
                        target_info = targets[target_index - 1]
                    except (IndexError, TypeError):
                        target_info = {}
                    # No invented exit price: recorded hit price, or the
                    # written final-target level — never the callback's.
                    written_price = _to_decimal(
                        target_info.get("price") if isinstance(target_info, dict) else None)
                    settle_price = recorded_price if recorded_price > 0 else written_price
                    if settle_price <= 0:
                        # Explicit unproven state, no guessed result.
                        if self._record_settlement_unproven(
                                s, trade=trade, index=target_index):
                            await self._commit_and_dispatch(
                                s, trade, rebuild_alerts=False)
                        return
                    pnl = float(price_return_pct(trade.entry, settle_price, trade.side))
                    trade.status = UserTradeStatusEnum.CLOSED
                    trade.close_price = settle_price
                    trade.pnl_percentage = Decimal(str(pnl))
                    # Shared settlement ledger: the recorded final
                    # exit counted once, exactly as the other stuck
                    # writers count it.
                    ledger = self._stuck_settlement_ledger(
                        targets, trade.events, target_index, settle_price,
                        partial_event_types=('MANUAL_PARTIAL_CLOSE',),
                        prior_target_hits=True,
                        recorded_amount_first=True)
                    for _k, _v in _close_fields_from_exits(
                            trade.entry, trade.side, ledger['exits']).items():
                        setattr(trade, _k, _v)
                    _result = (f"النتيجة: <b>{float(trade.pnl_percentage):.2f}%</b>"
                               if trade.pnl_percentage is not None
                               else "النتيجة غير متاحة؛ حصة الخروج غير مثبتة")
                    trade.open_size_percent = Decimal("0")
                    trade.closed_at = datetime.now(timezone.utc)
                    if self.alert_service:
                        await self.alert_service.remove_single_trigger("user_trade", item_id)
                    self._stage_trade_notice(
                        s, trade, "🏆 تحقق الهدف الأخير",
                        f"الأصل: <b>#{trade.asset}</b> · السعر: <code>{_format_price(settle_price)}</code> · {_result}",
                        mode="AUTO")
                    await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                return
            if not isinstance(price, Decimal) or not price.is_finite() \
                    or price <= 0:
                raise ValueError("Exit price invalid.")
            if source not in ("LIVE", "REPLAY"):
                raise ValueError("Unknown personal event source.")
            if source == "REPLAY" and event_time is None:
                raise ValueError("A replayed personal event needs its own event time.")
            replay = source == "REPLAY"      # a replayed event returns before any notice below: it is written silently
            at = None
            if replay:
                at = event_time if event_time.tzinfo else event_time.replace(tzinfo=timezone.utc)
            if self._personal_marker_blocks(trade, at or datetime.now(timezone.utc), source):
                return False if replay else None
            
            try:
                target_info = trade.targets[target_index - 1]
            except (IndexError, TypeError):
                target_info = {}
            close_percent = _to_decimal(target_info.get("close_percent", 0))
            # Declared remainder (written shares below 100, however small)
            # stays open after the final target here too; an unstated share
            # keeps the D close-at-final rule, and dust closes only where
            # no declared remainder exists.
            _remainder = declared_remainder_percent(trade.targets)
            _declared_open = _remainder is not None and _remainder > 0
            if replay:
                # A replayed target never closes the trade: the card was refused before creation if it would. Defensive refusal here.
                if (target_index == len(trade.targets or []) and not _declared_open) or dust_close_applies(
                        _stored_open_size(_to_decimal(trade.open_size_percent) - close_percent), trade.targets):
                    return False
                if not self._write_replay_tp(s, trade, target_index, price, at, close_percent):
                    return False
                trade.open_size_percent = _stored_open_size(max(Decimal("0"), _to_decimal(trade.open_size_percent) - close_percent))
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
                return True
            trade.open_size_percent = _stored_open_size(max(
                Decimal("0"),
                _to_decimal(trade.open_size_percent) - close_percent,
            ))
            s.add(UserTradeEvent(
                user_trade_id=trade.id,
                event_type=event_type,
                event_data={
                    "price": str(price),
                    "amount": float(close_percent),
                    "mode": "AUTO",
                },
            ))
            
            if (target_index == len(trade.targets or []) and not _declared_open) or dust_close_applies(
                    trade.open_size_percent, trade.targets):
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
                
                # One event, one private notice: the final target is the
                # close, not a target notice plus a close notice. Staged
                # into the event transaction, committed with it.
                self._stage_trade_notice(
                    s, trade, "🏆 تحقق الهدف الأخير",
                    f"الأصل: <b>#{trade.asset}</b> · السعر: <code>{_format_price(price)}</code> · النتيجة: <b>{pnl:.2f}%</b>",
                    mode="AUTO")
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)
            else:
                self._stage_trade_notice(
                    s, trade, f"🎯 تحقق الهدف {target_index} TP{target_index}",
                    f"الأصل: <b>#{trade.asset}</b> · السعر: <code>{_format_price(price)}</code> · إغلاق محاكاة (لمس السعر، ليس أمر منصة): <b>{close_percent:g}%</b>"
                    # The promised remainder is the stored open size this
                    # transaction just wrote, not the written remainder:
                    # a legacy finer share may store a different remainder
                    # (0.01% where 0.001% was written), and a stored 0.00
                    # took the close branch above, never this promise.
                    + (f" · البقية المحفوظة <b>{face_share(trade.open_size_percent)}</b> تبقى مفتوحة بعد الأهداف"
                       if _declared_open and target_index == len(trade.targets or []) else ""),
                    mode="AUTO")
                await self._commit_and_dispatch(s, trade, rebuild_alerts=False)

    async def settle_retro_user_trade(self, item_id: int, settle_price, settle_at, reason: str, tps=None, entry=None):
        """M3 retro (owner ruling 85437728, reviewer demands on 1cdb20f9): a personal row created by a first press whose RETRY press
        reaches a FINAL verdict is SETTLED by the ONE writer, never orphaned without a marker: an entry the simulation found but the
        interrupted sequence never wrote is written first (keyed, at its own time — a row the simulation entered is never cancelled),
        the targets the simulation found (the stored run's and the gap's) are written before the close, every written target COUNTs as
        realized PnL, and the remaining size closes at the price the walk ended at (the stop, or the last target), under an explicit
        keyed RETRO_SETTLED event. The realized-PnL fields come from the ONE owner, position_returns.close_fields (pnl_percentage,
        last_exit_pnl_percentage, pnl_basis) — the same fields every close path writes; a trade the targets closed in full passes the
        LAST target as the final exit, because close_fields never takes a zero final share (same math). A row the simulation NEVER
        entered and nothing was written to is cancelled outright instead (RETRO_CANCELLED, no exit price, no PnL, the E-M2 rule).
        Idempotent under the row lock and the unique keys; silent, the press itself answers the user. Returns "CLOSED", "CANCELLED"
        or None (row missing, not personal, or in a state this writer never touches)."""
        from capitalguard.domain.financial_metrics import price_return_pct
        with session_scope() as s:
            trade = s.query(UserTrade).options(selectinload(UserTrade.events)).filter(
                UserTrade.id == item_id
            ).with_for_update().first()
            if trade is None or not trade.is_personal:
                return None
            if trade.status == UserTradeStatusEnum.CANCELLED:
                return "CANCELLED"
            if trade.status == UserTradeStatusEnum.CLOSED:
                return "CLOSED"
            if trade.status not in (UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.ACTIVATED):
                return None
            events = trade.events or []
            now = datetime.now(timezone.utc)
            at = settle_at if settle_at is not None else now
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
            if not any(e.event_type == "ACTIVATED" for e in events):
                if entry is None or entry.get("at") is None:
                    # pure cancel: the simulation never entered and nothing was written (no exit price, no PnL, the E-M2 rule)
                    if not self.add_keyed_event(s, trade, "RETRO_CANCELLED", at, {"mode": "REPLAY", "reason": reason, "at": at.isoformat()}):
                        return None
                    trade.status = UserTradeStatusEnum.CANCELLED
                    trade.close_price = None
                    trade.pnl_percentage = None
                    trade.open_size_percent = Decimal("0")
                    trade.closed_at = at
                    await self._commit_and_dispatch(s, trade, rebuild_alerts=True)
                    return "CANCELLED"
                # the interrupted sequence never wrote the entry the simulation found: it is written first, at its own time (keyed,
                # the simulated fill price lives in the EVENT only — UserTrade.entry stays the signal's written price, the PnL basis
                # (owner decision أ) — a row the simulation entered is settled, never cancelled
                entry_at = entry["at"]
                if entry_at.tzinfo is None:
                    entry_at = entry_at.replace(tzinfo=timezone.utc)
                if not self._write_replay_activation(s, trade, entry_at, entry.get("price"), settled=True):
                    return None
                trade.activated_at = entry_at
            price = _to_decimal(settle_price) if settle_price is not None else _to_decimal(trade.stop_loss)
            if price <= 0:
                return None
            # the targets the simulation found but the failed sequence never wrote are written first (keyed, at their own times):
            # a proven target is never ignored by the settlement (ruling 85437728: recommendation math is never violated)
            written = {e.event_type for e in events}
            added_size = Decimal("0")
            added_realized = Decimal("0")
            added_views = []
            for tp in tps or []:
                idx = int(tp.get("index") or 0)
                et = f"TP{idx}_HIT"
                if idx < 1 or et in written:
                    continue
                targets = trade.targets or []
                if idx > len(targets) or not isinstance(targets[idx - 1], dict):
                    continue
                cp = _to_decimal(targets[idx - 1].get("close_percent", 0))
                tp_at = tp.get("at")
                if tp_at is None or cp <= 0:
                    continue
                if tp_at.tzinfo is None:
                    tp_at = tp_at.replace(tzinfo=timezone.utc)
                tp_data = {"price": str(tp.get("price")), "amount": float(cp), "mode": "REPLAY",
                           "at": tp_at.isoformat(), "settled": True}      # the exits-record view of the write below (same shape)
                if self._write_replay_tp(s, trade, idx, tp.get("price"), tp_at, cp, settled=True):
                    written.add(et)
                    added_size += cp
                    added_views.append(_SettleEventView(et, tp_at, tp_data))
                    ret = price_return_pct(trade.entry, _to_decimal(tp.get("price")), trade.side) or Decimal("0")
                    added_realized += cp * ret / Decimal("100")
            # the balancing operation (عملية التوازن): every written target realizes its own share at its own price; the rest closes at the end price
            realized = added_realized
            for e in events:        # the row's own TP events: open_size_percent already excludes their shares
                if e.event_type.startswith("TP") and e.event_type.endswith("_HIT") and e.event_type[2:-4].isascii() and e.event_type[2:-4].isdigit():
                    data = e.event_data or {}
                    ret = price_return_pct(trade.entry, _to_decimal(data.get("price")), trade.side) or Decimal("0")
                    realized += _to_decimal(data.get("amount")) * ret / Decimal("100")
            remaining = max(Decimal("0"), _to_decimal(trade.open_size_percent) - added_size)
            end_ret = price_return_pct(trade.entry, price, trade.side) or Decimal("0")
            pnl = realized + remaining * end_ret / Decimal("100")
            # the ONE owner of the realized-PnL fields: the exits record is the written targets plus the final exit. A trade the
            # targets closed in full passes the LAST target as the final exit (close_fields never takes a zero share; same math).
            calc_events = list(events) + added_views
            final_price, final_pct = price, remaining
            if remaining <= 0:
                tp_views = [e for e in calc_events if str(e.event_type).startswith("TP") and str(e.event_type).endswith("_HIT")
                            and str(e.event_type)[2:-4].isascii() and str(e.event_type)[2:-4].isdigit()]
                if tp_views:
                    last_tp = sorted(tp_views, key=lambda e: (str(e.event_timestamp), getattr(e, "id", 0) or 0))[-1]
                    calc_events = [e for e in calc_events if e is not last_tp]
                    last_data = last_tp.event_data or {}
                    final_price = _to_decimal(last_data.get("price"))
                    final_pct = _to_decimal(last_data.get("lifecycle_close_percent", last_data.get("amount")))
            fields = _close_fields(trade.entry, trade.side, calc_events, final_price, final_pct, pnl)
            if not self.add_keyed_event(s, trade, "RETRO_SETTLED", at, {"mode": "REPLAY", "reason": reason, "price": str(final_price),
                                                                        "realized": str(fields.get("pnl_percentage")), "at": at.isoformat()}):
                return None
            trade.status = UserTradeStatusEnum.CLOSED
            trade.close_price = final_price
            for _k, _v in fields.items():
                setattr(trade, _k, _v)
            trade.open_size_percent = Decimal("0")
            trade.closed_at = at
            await self._commit_and_dispatch(s, trade, rebuild_alerts=True)
            return "CLOSED"

    async def _finish_user_trade_management(self, session, trade, title, detail, *, after_commit, rebuild, remove_trigger):
        if after_commit is None:
            # Non-Web callers still own their original lifecycle contract.
            if remove_trigger and self.alert_service:
                await self.alert_service.remove_single_trigger("user_trade", trade.id)
            self._stage_trade_notice(session, trade, title, detail, mode="MANUAL")
            await self._commit_and_dispatch(session, trade, rebuild_alerts=rebuild)
            return

        # Web owns the commit: the durable notice row is inserted into the
        # web transaction now (commits/rolls back with the event); only
        # alert work and any direct-send fallback run after the commit.
        self._stage_trade_notice(session, trade, title, detail, mode="MANUAL")
        self._stage_durable_notices(session)
        snapshot = self._stop_snapshot(session, trade) if rebuild and self.alert_service else None
        identity = (trade.id, trade.asset, user_trade_market(trade))

        async def dispatch():
            if self.alert_service:
                try:
                    self.alert_service.note_committed_mutation(identity[1], identity[2])
                    if remove_trigger:
                        await self.alert_service.remove_single_trigger("user_trade", identity[0])
                    if rebuild:
                        await self._refresh_alert_index_after_commit(snapshot)
                except Exception as exc:
                    logger.warning("UserTrade post-commit alert update failed (%s)", type(exc).__name__)
            await self._flush_follower_notices(session)

        after_commit.append(dispatch)

    async def close_user_trade_async(self, user_id: str, trade_id: int, exit_price: Decimal, 
                                     db_session: Session, *, after_commit=None) -> Optional[UserTrade]:
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user: 
            raise UserTradeManagementRejected("User not found.")
        
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id, 
            UserTrade.user_id == user.id
        ).with_for_update().first()
        
        if not trade: 
            raise UserTradeManagementRejected(f"Trade #{trade_id} not found")
        
        if trade.status == UserTradeStatusEnum.CLOSED: 
            return trade
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise UserTradeManagementRejected("Only an activated UserTrade can be closed at a market price")
        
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
        
        await self._finish_user_trade_management(
            db_session,
            trade,
            "✋ أُغلقت الصفقة يدوياً",
            f"الأصل: <b>#{trade.asset}</b> · الخروج: <code>{_format_price(exit_price)}</code> · النتيجة: <b>{pnl:.2f}%</b>",
            after_commit=after_commit, rebuild=False, remove_trigger=True,
        )
        return trade

    async def partial_close_user_trade_async(
        self,
        user_id: str,
        trade_id: int,
        close_percent: Decimal,
        exit_price: Decimal,
        db_session: Session,
        *, after_commit=None,
    ) -> Optional[UserTrade]:
        """Close a strict portion of an activated, caller-owned UserTrade.

        ``close_percent`` is expressed in percentage points of the original
        position. It must be strictly smaller than the currently open portion;
        a full close continues through the explicit full-close contract.
        """
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise UserTradeManagementRejected("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise UserTradeManagementRejected(f"Trade #{trade_id} not found")
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise UserTradeManagementRejected("Only an activated UserTrade can be partially closed at a market price")

        requested_percent = _to_decimal(close_percent)
        remaining_percent = _to_decimal(trade.open_size_percent)
        if requested_percent <= Decimal("0"):
            raise UserTradeManagementRejected("Partial close percentage must be positive")
        if not share_precision_is_storable(requested_percent):
            raise UserTradeManagementRejected(SHARE_PRECISION_REFUSAL_AR)
        if remaining_percent <= Decimal("0"):
            raise UserTradeManagementRejected("UserTrade has no remaining open size")
        if requested_percent >= remaining_percent:
            raise UserTradeManagementRejected("Partial close percentage must be less than the remaining open size; use full close")
        if not exit_price.is_finite() or exit_price <= Decimal("0"):
            raise UserTradeManagementRejected("Trusted market price is unavailable")

        pnl = float(price_return_pct(trade.entry, exit_price, trade.side))
        trade.open_size_percent = _stored_open_size(remaining_percent - requested_percent)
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
        await self._finish_user_trade_management(
            db_session,
            trade,
            "💰 أُغلق جزء من الصفقة يدوياً",
            (
                f"الأصل: <b>#{trade.asset}</b> · الخروج: <code>{_format_price(exit_price)}</code> "
                f"· أُغلق: <b>{requested_percent:g}%</b> · المتبقي: <b>{trade.open_size_percent:g}%</b> "
                f"· النتيجة: <b>{pnl:.2f}%</b>"
            ),
            after_commit=after_commit, rebuild=False, remove_trigger=False,
        )
        return trade

    async def move_user_trade_stop_to_breakeven_async(
        self,
        user_id: str,
        trade_id: int,
        db_session: Session,
        be_price_snapshot: Optional[tuple] = None,
        *, after_commit=None,
    ) -> Optional[UserTrade]:
        """Move an owned activated UserTrade stop exactly to its stored entry.

        This is deliberately not a generic stop-edit command. It never accepts a
        browser-supplied price, and it refuses a move that would worsen an
        already-protected stop.
        """
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise UserTradeManagementRejected("User not found.")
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
            raise UserTradeManagementRejected(f"Trade #{trade_id} not found")
        if trade.status != UserTradeStatusEnum.ACTIVATED:
            raise UserTradeManagementRejected("Only an activated UserTrade can move its stop to breakeven")

        entry = _to_decimal(trade.entry)
        current_stop = _to_decimal(trade.stop_loss)
        side = str(trade.side).upper()
        if entry <= Decimal("0") or current_stop <= Decimal("0"):
            raise UserTradeManagementRejected("UserTrade entry and stop loss must be positive")
        if side == "LONG":
            if current_stop >= entry:
                raise UserTradeManagementRejected("UserTrade stop loss is already at or beyond breakeven")
        elif side == "SHORT":
            if current_stop <= entry:
                raise UserTradeManagementRejected("UserTrade stop loss is already at or beyond breakeven")
        else:
            raise UserTradeManagementRejected("UserTrade side is invalid")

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
        await self._finish_user_trade_management(
            db_session,
            trade,
            "🛡️ نُقل وقف الخسارة Stop Loss إلى التعادل",
            f"الأصل: <b>#{trade.asset}</b> · الوقف: <code>{_format_price(entry)}</code> · الدخول محمي.",
            after_commit=after_commit, rebuild=True, remove_trigger=False,
        )
        return trade

    async def update_pending_user_trade_entry_async(
        self,
        user_id: str,
        trade_id: int,
        new_entry: Decimal,
        db_session: Session,
        *, after_commit=None,
    ) -> Optional[UserTrade]:
        """Amend entry before activation only; active and terminal history is immutable."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise UserTradeManagementRejected("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise UserTradeManagementRejected(f"Trade #{trade_id} not found")
        if not trade.is_personal:
            # A tracked (WATCH) item keeps the original signal's entry: the measured result is of what the publisher said.
            raise UserTradeManagementRejected("A tracked (WATCH) item's entry cannot be amended")
        if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            raise UserTradeManagementRejected("Only a non-activated UserTrade entry can be amended")

        entry = _to_decimal(new_entry)
        stop_loss = _to_decimal(trade.stop_loss)
        side = str(trade.side).upper()
        if entry <= Decimal("0") or stop_loss <= Decimal("0"):
            raise UserTradeManagementRejected("UserTrade entry and stop loss must be positive")
        target_prices = [_to_decimal(target.get("price")) for target in (trade.targets or []) if isinstance(target, dict)]
        if any(price <= Decimal("0") for price in target_prices):
            raise UserTradeManagementRejected("UserTrade targets must be positive")
        if side == "LONG":
            if stop_loss >= entry or any(price <= entry for price in target_prices):
                raise UserTradeManagementRejected("LONG entry must remain above stop loss and below all targets")
        elif side == "SHORT":
            if stop_loss <= entry or any(price >= entry for price in target_prices):
                raise UserTradeManagementRejected("SHORT entry must remain below stop loss and above all targets")
        else:
            raise UserTradeManagementRejected("UserTrade side is invalid")

        previous_entry = _to_decimal(trade.entry)
        if entry == previous_entry:
            raise UserTradeManagementRejected("UserTrade entry is already set to this value")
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
        await self._finish_user_trade_management(
            db_session,
            trade,
            "✏️ حُدّث دخول الصفقة المنتظرة",
            f"الأصل: <b>#{trade.asset}</b> · الدخول: <code>{_format_price(entry)}</code> · بانتظار التفعيل.",
            after_commit=after_commit, rebuild=True, remove_trigger=False,
        )
        return trade

    async def cancel_pending_user_trade_async(self, user_id: str, trade_id: int, db_session: Session, *, after_commit=None) -> Optional[UserTrade]:
        """Cancel a watchlist or pending-activation record without a market exit or PnL."""
        user = UserRepository(db_session).find_by_telegram_id(_parse_int_user_id(user_id))
        if not user:
            raise UserTradeManagementRejected("User not found.")
        trade = db_session.query(UserTrade).filter(
            UserTrade.id == trade_id,
            UserTrade.user_id == user.id,
        ).with_for_update().first()
        if not trade:
            raise UserTradeManagementRejected(f"Trade #{trade_id} not found")
        if not trade.is_personal:
            # A tracked (WATCH) item ends only through its named WATCH_* terminal events, never by a manual cancel.
            raise UserTradeManagementRejected("A tracked (WATCH) item cannot be cancelled manually")
        if trade.status == UserTradeStatusEnum.CANCELLED:
            return trade
        if trade.status not in (UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION):
            raise UserTradeManagementRejected("Only a pending UserTrade can be cancelled")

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
        await self._finish_user_trade_management(
            db_session,
            trade,
            "🚫 أُلغيت الصفقة المنتظرة",
            f"الأصل: <b>#{trade.asset}</b> · لم يُسجّل دخول سوق أو نتيجة.",
            after_commit=after_commit, rebuild=False, remove_trigger=True,
        )
        return trade

# --- END OF PRODUCTION READY FILE ---
