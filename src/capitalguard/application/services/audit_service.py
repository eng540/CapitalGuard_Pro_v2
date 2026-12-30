# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/application/services/audit_service.py ---
# src/capitalguard/application/services/audit_service.py (v2.3 - Final Syntax Fix)
"""
AuditService - A dedicated service for retrieving and formatting historical data
for auditing and review purposes.
It provides read-only access to system events.
✅ FIX: Corrected DI signature to match usage in boot.py and to reflect architectural intent:
       Accepts a concrete instance of RecommendationRepository (rec_repo).
       Accepts the Class type for UserRepository (user_repo_class) for runtime instantiation.
✅ FIX: Closed unterminated f-string literal on line 40 which caused module import failure (SyntaxError).
✅ READY FOR PRODUCTION.
"""

from contextlib import contextmanager
from datetime import timezone
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import List, Dict, Any
from capitalguard.application.display_presentation import (
    OWNER_ONLY_EVENT_TYPES, is_owner_only_event, is_plan_event, plan_event_clock,
)
from capitalguard.domain.scalar_crossing import scalar_event_clock
from capitalguard.infrastructure.db.uow import session_scope
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent
from capitalguard.domain.ports import RecommendationRepoPort

@contextmanager
def _use_session(session=None):
    """Use the caller's open session as is (no commit, no close), or open session_scope() when none is given."""
    if session is not None:
        yield session
    else:
        with session_scope() as own:
            yield own


def _add_event_clocks(item, event):
    """Separate event time from persistence time (item 18).

    ``event_timestamp`` is when the row was saved (server default); for
    ordered-plan events the proven venue instant lives in the stored
    ``plan_venue_clock``.  Both are exposed, named; a plan event without
    a proven clock declares ``event_at_utc=None`` instead of letting the
    save time pose as the event time.  Several events staged in one
    transaction share one save time — that is now labelled as such.
    """
    recorded = getattr(event, "event_timestamp", None)
    item["recorded_at_utc"] = (
        recorded.astimezone(timezone.utc).isoformat()
        if recorded is not None and recorded.utcoffset() is not None else None)
    data = event.event_data if isinstance(event.event_data, dict) else {}
    clock = plan_event_clock(data)
    if clock is not None:
        item.update({"event_at_utc": clock["utc"],
                     "event_time_basis": clock["basis"],
                     "event_time_basis_ar": clock["basis_ar"]})
    elif is_plan_event(data):
        item.update({"event_at_utc": None, "event_time_basis": "UNPROVEN",
                     "event_time_basis_ar": "وقت الحدث غير مثبت"})


class AuditService:
    # ✅ FIX: Use precise type hints that reflect the architectural intent in boot.py
    def __init__(self, rec_repo: RecommendationRepoPort, user_repo_class: type[UserRepository]):
        self.rec_repo = rec_repo
        self.user_repo_class = user_repo_class

    def get_recommendation_events_for_user(self, rec_id: int, user_telegram_id: str, session=None, *, is_admin=False) -> List[Dict[str, Any]]:
        """Retrieve the owning analyst's event log."""
        return self._read_recommendation_events(rec_id, user_telegram_id, session, is_admin=is_admin)[0]

    def get_recommendation_events_with_basis_for_user(self, rec_id: int, user_telegram_id: str, session=None, *, paper_proof=False, is_admin=False):
        """Read events and diagnostic flags from the same owner-scoped snapshot."""
        return self._read_recommendation_events(rec_id, user_telegram_id, session, include_basis=True, paper_proof=paper_proof, is_admin=is_admin)

    def _read_recommendation_events(self, rec_id, user_telegram_id, session, *, include_basis=False, paper_proof=False, is_admin=False):
        with _use_session(session) as session:
            # Instantiate the UserRepository using the class reference
            user_repo = self.user_repo_class(session)
            user = user_repo.find_by_telegram_id(int(user_telegram_id))
            if not user:
                raise ValueError("User not found.")

            # Use the injected repository instance (which doesn't hold a session)
            # but pass the current session to the method call.
            rec = self.rec_repo.get(session, rec_id)
            if not rec:
                # ✅ SYNTAX FIX: Completed the f-string literal.
                raise ValueError(f"Recommendation #{rec_id} not found.")

            # ✅ FIX: Compare analyst_id (not user_id)
            if rec.analyst_id != user.id:
                raise ValueError("Access denied. You do not own this recommendation.")

            events_orm = self.rec_repo.get_events_for_recommendation(session, rec_id)
            formatted_events = []
            for event in events_orm:
                # Owner-only system events (2026-12-30 08:04) never reach
                # the analyst — /events and its proof mode included. The
                # row is dropped before serialization (no type, data or
                # time leaves), so it cannot consume a display slot; the
                # durable row stays and basis/paper derivations below
                # still read the full list. Only the owner (admin) sees it.
                if not is_admin and is_owner_only_event(event.event_type):
                    continue
                item = {
                    "timestamp": event.event_timestamp.strftime("%Y-%m-%d %H:%M:%S") if event.event_timestamp else "N/A",
                    "type": event.event_type,
                    "data": event.event_data or {}
                }
                _add_event_clocks(item, event)
                crossing = scalar_event_clock(event.event_type, event.event_data or {})
                if crossing is not None:
                    recorded = event.event_timestamp
                    item.update({"timestamp_basis": "PERSISTENCE", "venue_crossing": crossing,
                                 "recorded_at_utc": recorded.astimezone(timezone.utc).isoformat() if recorded and recorded.utcoffset() is not None else None})
                if paper_proof:
                    timestamp = event.event_timestamp
                    if timestamp is not None:
                        timestamp = timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc)
                    item['timestamp_utc'] = timestamp.isoformat() if timestamp is not None else None
                formatted_events.append(item)
            flags = self._basis_flags(rec, events_orm) if include_basis else None
            if paper_proof and flags and 'paper_horizon' in flags:
                from capitalguard.application.services.native_spot_horizon_audit import (
                    has_recorded_paper_activation_price, paper_acceptance_details,
                )

                # WRITTEN_ENTRY (item 16) is the generic LIMIT/MARKET basis;
                # a recorded paper activation price is the more specific
                # truth and must still win over it, as it won over NONE.
                if flags['activation_price_flag'] in ('NONE', 'WRITTEN_ENTRY') and has_recorded_paper_activation_price(rec, events_orm):
                    flags['activation_price_flag'] = 'STORED_EVENT'
                flags['paper_proof'] = paper_acceptance_details(rec, events_orm, flags['paper_horizon'])
            return formatted_events, flags

    def get_user_trade_events_for_user(self, trade_id: int, user_telegram_id: str, session=None, *, is_admin=False) -> List[Dict[str, Any]]:
        """Retrieve a trader's own UserTrade event history for transparent tracking."""
        with _use_session(session) as session:
            user = self.user_repo_class(session).find_by_telegram_id(int(user_telegram_id))
            if not user:
                raise ValueError("User not found.")
            trade = session.query(UserTrade).filter(
                UserTrade.id == trade_id,
                UserTrade.user_id == user.id,
            ).first()
            if not trade:
                raise ValueError(f"UserTrade #{trade_id} not found.")
            query = session.query(UserTradeEvent).filter(
                UserTradeEvent.user_trade_id == trade.id,
            )
            if not is_admin:
                # Same owner-only rule as the recommendation log above,
                # excluded in the query before any serialization.
                query = query.filter(UserTradeEvent.event_type.notin_(
                    sorted(OWNER_ONLY_EVENT_TYPES)))
            events = query.order_by(
                UserTradeEvent.event_timestamp.asc(), UserTradeEvent.id.asc()).all()
            formatted = []
            for event in events:
                item = {
                    "timestamp": event.event_timestamp.strftime("%Y-%m-%d %H:%M:%S") if event.event_timestamp else "N/A",
                    "type": event.event_type,
                    "data": event.event_data or {},
                }
                _add_event_clocks(item, event)
                formatted.append(item)
            return formatted

    @staticmethod
    def _activation_price_flag(value) -> str:
        """Presence/validity flag only; the price itself is never returned."""
        if value is None:
            return "NONE"
        try:
            d = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return "ZERO_OR_INVALID"
        return "STORED" if d.is_finite() and d > 0 else "ZERO_OR_INVALID"

    @classmethod
    def _basis_flags(cls, rec, events) -> Dict[str, str]:
        """Prospective diagnosis only. Never return prices, returns, revisions or IDs."""
        from capitalguard.application.services.position_returns import recorded_recommendation_result
        native, weighted = recorded_recommendation_result(SimpleNamespace(
            native_order_kind=getattr(rec, "native_order_kind", None),
            native_acceptance_revision=getattr(rec, "native_acceptance_revision", None),
            events=events,
        ))
        flags = {
            "activation_price_flag": cls._activation_price_flag(getattr(rec, "entry_activation_price", None)),
            "result_path": "LEGACY" if not native else ("NATIVE_WEIGHTED" if weighted is not None else "NATIVE_INCOMPLETE_ACCOUNTING"),
        }
        if flags["activation_price_flag"] == "NONE":
            # Item 16: only STOP_MARKET stores a separate activation
            # price. For LIMIT/MARKET the written entry IS the
            # activation basis (the fill assumption results use), so
            # «غير مخزن» falsely reads as a lost value. Name the basis
            # honestly; a STOP_MARKET without its price stays NONE, and
            # a record never activated says so. No price is returned.
            types = {str(getattr(e, "event_type", "") or "") for e in (events or ())}
            order_type = str(getattr(getattr(rec, "order_type", None), "value",
                                     getattr(rec, "order_type", "") or "")).upper()
            if not (types & {"ACTIVATED", "CREATED_ACTIVE"}):
                flags["activation_price_flag"] = "NOT_ACTIVATED"
            elif order_type != "STOP_MARKET":
                flags["activation_price_flag"] = "WRITTEN_ENTRY"
        from capitalguard.application.services.native_spot_horizon_audit import paper_activation_horizon_verdict

        horizon = paper_activation_horizon_verdict(rec, events)
        if horizon is not None:
            flags['paper_horizon'] = horizon
        return flags
