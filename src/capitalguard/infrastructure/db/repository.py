#--- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/db/repository.py ---
# File: src/capitalguard/infrastructure/db/repository.py
# Version: v3.0.0-R3 (Status Normalization Layer)
# ✅ THE FIX: Added centralized 'normalize_status' methods.
#    - All DB reads now pass through normalization before becoming Entities.
#    - Prevents crashes even if DB contains legacy values like 'STOPPED'.
# 🎯 IMPACT: System resilience against Data Drift.

import logging
import re
from typing import List, Optional, Any, Dict
from decimal import Decimal

from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from sqlalchemy.orm import Session, joinedload, selectinload
import sqlalchemy as sa
from sqlalchemy import func, select

# Import domain entities and value objects
from capitalguard.domain.entities import (
    Recommendation as RecommendationEntity,
    RecommendationStatus as RecommendationStatusEntity,
    OrderType as OrderTypeEntity,
    ExitStrategy as ExitStrategyEntity,
    UserType as UserTypeEntity
)
from capitalguard.domain.value_objects import Symbol, Price, Targets, Side
from capitalguard.domain.unconfirmed_watch import is_unconfirmed_watch
from capitalguard.application.display_presentation import qualified_display_ref, scoped_display_ref
from capitalguard.application.services.identity_service import IdentityService

# Import ORM models
from .models import (
    User, Channel, Recommendation, RecommendationEvent,
    PublishedMessage, UserTrade, 
    RecommendationStatusEnum,
    UserTradeStatusEnum,
    OrderTypeEnum,
    WatchedChannel,
    ParsingTemplate, ParsingAttempt
)

logger = logging.getLogger(__name__)

# ==========================================================
# USER REPOSITORY
# ==========================================================

from capitalguard.infrastructure.market.market_venue import index_market as _index_market  # noqa: E402


def user_trade_market(trade) -> str:
    """The venue key market of a user trade. A tracked trade reads its SOURCE recommendation's market (owner
    decision: the source holds the truth, so old rows keyed Futures with a Spot source are read as Spot with no row
    edits). Untracked rows, a missing source row, or a source with a NULL/empty market fall back to the stored
    market, and a legacy NULL/empty stored market means Futures (the behaviour before the column existed)."""
    from capitalguard.infrastructure.market.market_venue import canonical_market
    src = getattr(trade, "source_recommendation", None)
    if src is not None:
        raw = getattr(src, "market", None)
        if raw is not None and str(getattr(raw, "value", raw)).strip() != "":
            return canonical_market(raw)
    stored = getattr(trade, "market", None)
    if stored is None or str(stored).strip() == "":
        return "Futures"
    return canonical_market(stored)


def user_trade_close_fill_ok(trade) -> bool:
    """True only when a user trade resolves to the Futures venue, the only venue the tick stream carries.
    Source recommendation market Futures, or an untracked manual/forward trade (legacy Futures assumption,
    unverified). Spot, NULL/unknown market, or a tracked trade whose source is gone: False (stop fill is kept)."""
    if user_trade_market(trade) != "Futures":
        return False
    src = getattr(trade, "source_recommendation", None)
    if src is not None:
        raw = getattr(src, "market", None)
        return str(getattr(raw, "value", raw) or "").strip().lower() == "futures"
    if getattr(trade, "source_recommendation_id", None) is not None:
        return False
    return str(getattr(trade, "source_type", "") or "").upper() != "TRACKED_RECOMMENDATION"

class UserRepository:
    """Repository for User entities."""
    def __init__(self, session: Session):
        self.session = session

    def find_by_telegram_id(self, telegram_id: int) -> Optional[User]:
        """Finds a user by their Telegram ID."""
        return self.session.query(User).filter(User.telegram_user_id == telegram_id).first()

    def find_by_id(self, user_id: int) -> Optional[User]:
        """Finds a user by their internal database ID."""
        return self.session.query(User).filter(User.id == user_id).first()

    def find_analyst_by_identity(self, identity: str) -> Optional[User]:
        """Find an analyst by scoped code or opaque public reference."""
        value = str(identity or "").strip()
        if not value:
            return None
        return self.session.query(User).filter(
            User.user_type == UserTypeEntity.ANALYST,
            sa.or_(User.analyst_code == value.upper(), User.public_ref == value.upper()),
        ).first()

    def find_or_create(self, telegram_id: int, **kwargs) -> User:
        """Finds a user by Telegram ID or creates a new one if not found."""
        user = self.find_by_telegram_id(telegram_id)
        if user:
            # Backfill identity lazily for legacy rows while preserving old IDs.
            updated = False
            if not user.public_ref:
                user.public_ref = IdentityService.public_ref('USR')
                updated = True
            if not user.user_code:
                user.user_code = f"USR-{IdentityService._next_value(self.session, 'USER_CODE'):06d}"
                updated = True
            requested_type = kwargs.get('user_type')
            effective_type = requested_type or user.user_type
            if effective_type == UserTypeEntity.ANALYST and not user.analyst_code:
                user.analyst_code = IdentityService.analyst_identity(self.session)[1]
                updated = True
            if kwargs.get("first_name") and user.first_name != kwargs["first_name"]:
                 user.first_name = kwargs["first_name"]
                 updated = True
            if kwargs.get("username") and user.username != kwargs["username"]:
                user.username = kwargs["username"]
                updated = True
            if 'user_type' in kwargs and user.user_type != kwargs['user_type']:
                user.user_type = kwargs['user_type']
                if kwargs['user_type'] == UserTypeEntity.ANALYST and not user.analyst_code:
                    user.analyst_code = IdentityService.analyst_identity(self.session)[1]
                updated = True
            if 'is_active' in kwargs and user.is_active != kwargs['is_active']:
                user.is_active = kwargs['is_active']
                updated = True
            
            if updated:
                 self.session.flush() # Persist updates if any
            return user

        logger.info("Creating new user for telegram_id=%s", telegram_id)
        public_ref, user_code = IdentityService.user_identity(self.session)
        analyst_code = None
        requested_type = kwargs.get("user_type", UserTypeEntity.TRADER)
        if requested_type == UserTypeEntity.ANALYST:
            analyst_code = IdentityService.analyst_identity(self.session)[1]
        new_user = User(
            telegram_user_id=telegram_id,
            public_ref=public_ref,
            user_code=user_code,
            analyst_code=analyst_code,
            first_name=kwargs.get("first_name"),
            username=kwargs.get("username"),
            is_active=kwargs.get("is_active", False), # Default to inactive
            user_type=kwargs.get("user_type", UserTypeEntity.TRADER), # Use domain enum
        )
        self.session.add(new_user)
        self.session.flush() # Flush to get new_user.id if needed
        return new_user

# ==========================================================
# (ChannelRepository & ParsingRepository remain unchanged)
# ==========================================================
class ChannelRepository:
    """Repository for Channel entities."""
    def __init__(self, session: Session):
         self.session = session

    def find_by_telegram_id_and_analyst(self, channel_id: int, analyst_id: int) -> Optional[Channel]:
        """Finds a channel by its Telegram ID and owner analyst's ID."""
        return self.session.query(Channel).filter(
            Channel.telegram_channel_id == channel_id,
            Channel.analyst_id == analyst_id
        ).one_or_none()

    def list_by_analyst(self, analyst_id: int, only_active: bool = True) -> List[Channel]:
        """Lists channels linked to a specific analyst."""
        query = self.session.query(Channel).filter(Channel.analyst_id == analyst_id)
        if only_active:
            query = query.filter(Channel.is_active == True)
        return query.order_by(Channel.created_at.desc()).all()

    def add(self, analyst_id: int, telegram_channel_id: int, username: Optional[str], title: Optional[str]) -> Channel:
        """Adds a new channel linked to an analyst."""
        catalog = IdentityService.ensure_channel_catalog(
            self.session, telegram_channel_id, title=title
        )
        new_channel = Channel(
            analyst_id=analyst_id,
            channel_catalog_id=catalog.id,
            telegram_channel_id=telegram_channel_id,
            username=username,
            title=title,
            is_active=True, # Default to active when added
        )
        self.session.add(new_channel)
        self.session.flush()
        return new_channel

    def delete(self, channel: Channel):
        """Deletes a channel record."""
        self.session.delete(channel)
        self.session.flush()

class ParsingRepository:
    """Repository for ParsingTemplate and ParsingAttempt entities."""
    def __init__(self, session: Session):
        self.session = session

    def add_attempt(self, **kwargs) -> ParsingAttempt:
        attempt = ParsingAttempt(**kwargs)
        self.session.add(attempt)
        self.session.flush()
        logger.debug(f"ParsingAttempt record created with ID: {attempt.id}")
        return attempt

    def update_attempt(self, attempt_id: int, **kwargs):
        logger.debug(f"Updating ParsingAttempt ID: {attempt_id} with data: {kwargs}")
        attempt = self.session.query(ParsingAttempt).filter(ParsingAttempt.id == attempt_id).first()
        if attempt:
            for key, value in kwargs.items():
                setattr(attempt, key, value)
            self.session.flush()
            logger.debug(f"ParsingAttempt ID: {attempt_id} updated successfully.")
        else:
            logger.warning(f"Attempted to update non-existent ParsingAttempt ID: {attempt_id}")

    def get_active_templates(self, user_id: Optional[int] = None) -> List[ParsingTemplate]:
        query = self.session.query(ParsingTemplate).filter(
            sa.or_(
                ParsingTemplate.is_public == True,
                ParsingTemplate.analyst_id == user_id
            )
        ).order_by(
            ParsingTemplate.confidence_score.desc().nullslast(),
            ParsingTemplate.id
        )
        templates = query.all()
        logger.debug(f"Fetched {len(templates)} active parsing templates for user_id={user_id}.")
        return templates

    def add_template(self, **kwargs) -> ParsingTemplate:
        kwargs.setdefault('is_public', False)
        template = ParsingTemplate(**kwargs)
        self.session.add(template)
        self.session.flush()
        logger.info(f"ParsingTemplate created with ID: {template.id} for analyst_id={template.analyst_id}")
        return template

    def find_template_by_id(self, template_id: int) -> Optional[ParsingTemplate]:
        return self.session.query(ParsingTemplate).filter(ParsingTemplate.id == template_id).first()

# ==========================================================
# RECOMMENDATION REPOSITORY (NORMALIZATION ENFORCED)
# ==========================================================

def _recorded_target_prices(events):
    """Recorded TP hit prices by index, for stuck-row settlement routing."""
    return {
        int(e.event_type[2:-4]): _decimal_or_zero((e.event_data or {}).get("price"))
        for e in (events or [])
        if e.event_type.startswith("TP") and e.event_type.endswith("_HIT")
        and e.event_type[2:-4].isascii() and e.event_type[2:-4].isdigit() and isinstance(e.event_data, dict)
    }


def _decimal_or_zero(value):
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(0)

class RecommendationRepository:
    """Repository for Recommendation and UserTrade ORM models with Status Normalization."""

    def get_watched_channel_model(self) -> type[WatchedChannel]:
        return WatchedChannel

    # --- ✅ NORMALIZATION LAYER (The Core Fix) ---
    @staticmethod
    def normalize_recommendation_status(status_raw: Any) -> RecommendationStatusEntity:
        """
        Centralized logic to map ANY database value to a valid Domain Enum.
        Handles strings, Enums, and legacy values safely.
        """
        if isinstance(status_raw, RecommendationStatusEntity):
            return status_raw
        
        # Convert to string and normalize
        s = str(status_raw.value if hasattr(status_raw, 'value') else status_raw).upper().strip()
        
        # Explicit Mapping
        if s == "PENDING": return RecommendationStatusEntity.PENDING
        if s == "ACTIVE": return RecommendationStatusEntity.ACTIVE
        if s == "CLOSED": return RecommendationStatusEntity.CLOSED
        
        # Legacy/Garbage Handling -> Default to CLOSED
        logger.warning(f"⚠️ Normalizing unknown Recommendation status '{s}' to CLOSED.")
        return RecommendationStatusEntity.CLOSED

    @staticmethod
    def normalize_user_trade_status(status_raw: Any) -> UserTradeStatusEnum:
        """
        Centralized logic to map ANY database value to a valid UserTrade Enum.
        """
        if isinstance(status_raw, UserTradeStatusEnum):
            return status_raw
            
        s = str(status_raw.value if hasattr(status_raw, 'value') else status_raw).upper().strip()
        
        if s == "WATCHLIST": return UserTradeStatusEnum.WATCHLIST
        if s == "PENDING_ACTIVATION": return UserTradeStatusEnum.PENDING_ACTIVATION
        if s == "ACTIVATED": return UserTradeStatusEnum.ACTIVATED
        if s == "CLOSED": return UserTradeStatusEnum.CLOSED
        if s == "CANCELLED": return UserTradeStatusEnum.CANCELLED
        
        # Legacy/Garbage Handling -> Default to CLOSED
        logger.warning(f"⚠️ Normalizing unknown UserTrade status '{s}' to CLOSED.")
        return UserTradeStatusEnum.CLOSED
    # ---------------------------------------------

    @staticmethod
    def _opt_decimal(value: Any) -> Optional[Decimal]:
        return None if value is None else RecommendationRepository._to_decimal(value)

    @staticmethod
    def _to_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
        if isinstance(value, Decimal): return value if value.is_finite() else default
        if value is None: return default
        try: return Decimal(str(value)) if Decimal(str(value)).is_finite() else default
        except: return default

    @staticmethod
    def _first_title(candidates: Any, trusted_ids: Any = ()) -> Optional[str]:
        # A stored title equal to the trusted Telegram id of the
        # identity concerned is an identifier, never a name; a
        # merely id-shaped but different title is legitimate and
        # preserved.  Skipping the exact id lets a legitimate
        # same-identity title behind it win.
        _ids = {str(v).strip() for v in trusted_ids
                if v is not None and str(v).strip()}
        return next((str(t).strip() for t in candidates
                     if t is not None and str(t).strip()
                     and str(t).strip() not in _ids), None)

    @staticmethod
    def _identity_matches(a_tg: Any, a_catalog: Any,
                          b_tg: Any, b_catalog: Any) -> bool:
        """Same channel identity, agreeing on every known identifier.

        The candidate must match the Telegram id when one is known
        and the catalog link when one is known: a Telegram-only
        match is accepted only with no catalog link, and a
        catalog-only match only with no Telegram id.  Legacy rows
        may link either identifier to a different channel, and
        such a row must lend no title or code.
        """
        if a_tg is None and a_catalog is None:
            return False
        if a_tg is not None and b_tg != a_tg:
            return False
        if a_catalog is not None and b_catalog != a_catalog:
            return False
        return True

    @staticmethod
    def _matching_ref_catalog(telegram_channel_id: Any,
                              catalog_id: Any, refs: Any) -> Any:
        """Publication catalog of the SAME channel identity, or None."""
        for ref in refs or []:
            catalog = getattr(ref, 'channel_catalog', None)
            if catalog is None:
                continue
            if RecommendationRepository._identity_matches(
                    telegram_channel_id, catalog_id,
                    getattr(catalog, 'telegram_channel_id', None),
                    getattr(catalog, 'id', None)):
                return catalog
        return None

    @staticmethod
    def _authorized_channel_title(primary_channel: Any, refs: Any) -> Optional[str]:
        """Title of the one authorized publication identity, or None.

        The primary channel is that identity; its catalog and a
        publication ref lend a title only when neither identifier
        conflicts with the primary.  With no primary, a single
        publication ref is unambiguous; several refs are not.
        """
        catalog = getattr(primary_channel, 'catalog', None)
        candidates = [getattr(primary_channel, 'title', None)]
        refs = list(refs or [])
        # Only the concerned identity's own Telegram id(s): a
        # conflicting catalog or another publication ref must not
        # suppress a title that merely equals ITS id.
        _trusted = [getattr(primary_channel, 'telegram_channel_id', None)]
        if primary_channel is not None:
            primary_tg = getattr(primary_channel, 'telegram_channel_id', None)
            primary_cat = (getattr(primary_channel, 'channel_catalog_id', None)
                           or getattr(catalog, 'id', None))
            if catalog is not None and RecommendationRepository._identity_matches(
                    primary_tg, primary_cat,
                    getattr(catalog, 'telegram_channel_id', None),
                    getattr(catalog, 'id', None)):
                candidates.append(getattr(catalog, 'title', None))
                _trusted.append(getattr(catalog, 'telegram_channel_id', None))
            same = RecommendationRepository._matching_ref_catalog(
                primary_tg, primary_cat, refs)
            candidates.append(getattr(same, 'title', None))
            _trusted.append(getattr(same, 'telegram_channel_id', None))
        elif len(refs) == 1:
            _only = getattr(refs[0], 'channel_catalog', None)
            candidates.append(getattr(_only, 'title', None))
            _trusted.append(getattr(_only, 'telegram_channel_id', None))
        return RecommendationRepository._first_title(candidates, _trusted)

    @staticmethod
    def _to_entity(row: Recommendation) -> Optional[RecommendationEntity]:
        if not row: return None
        try:
            targets_data = row.targets or []
            formatted_targets = [
                {"price": RecommendationRepository._to_decimal(t.get("price")),
                 "close_percent": t.get("close_percent", 0.0)} 
                 for t in targets_data if t.get("price") is not None
            ]
            
            if not formatted_targets:
                 logger.warning(f"Recommendation {row.id} has no valid targets. Skipping.")
                 return None

            # ✅ USE NORMALIZATION
            safe_status = RecommendationRepository.normalize_recommendation_status(row.status)

            entity = RecommendationEntity(
                id=row.id,
                analyst_id=row.analyst_id,
                asset=Symbol(row.asset),
                side=Side(row.side),
                entry=Price(RecommendationRepository._to_decimal(row.entry)),
                stop_loss=Price(RecommendationRepository._to_decimal(row.stop_loss)),
                targets=Targets(formatted_targets),
                order_type=OrderTypeEntity(row.order_type.value),
                status=safe_status, # Injected safe status
                market=row.market,
                notes=row.notes,
                leverage_x=getattr(row, "leverage_x", None),
                created_at=row.created_at,
                updated_at=row.updated_at,
                exit_price=RecommendationRepository._to_decimal(row.exit_price) if row.exit_price is not None else None,
                activated_at=row.activated_at,
                closed_at=row.closed_at,
                open_size_percent=float(row.open_size_percent),
                is_shadow=row.is_shadow,
                entry_activation_price=getattr(row, "entry_activation_price", None),
                entry_activation_late=getattr(row, "entry_activation_late", None),
                native_order_kind=getattr(row, "native_order_kind", None),
                native_acceptance_revision=getattr(row, "native_acceptance_revision", None),
                entry_plan_terms=getattr(row, "entry_plan_terms", None) if getattr(row, "native_order_kind", None) == "PLAN" else None,
                events=list(row.events or []),
                exit_strategy=ExitStrategyEntity(row.exit_strategy.value),
            )
            # Presentation/audit metadata used by Telegram UX and exports.
            analyst = getattr(row, 'analyst', None)
            # Display identity is allocated or absent: never manufacture
            # AN-<analyst_id> / REC-<row.id> from internal ids.  A missing
            # qualified reference stays None and the presenter shows
            # «المرجع غير متاح»; transport keys are unaffected.
            analyst_code = getattr(analyst, 'analyst_code', None)
            setattr(entity, 'record_id', row.id)
            setattr(entity, 'public_ref', getattr(row, 'public_ref', None))
            setattr(entity, 'scope_code', analyst_code)
            setattr(entity, 'scoped_sequence', getattr(row, 'analyst_sequence', None))
            setattr(entity, 'display_ref', (
                scoped_display_ref(analyst_code, 'R', getattr(row, 'analyst_sequence', None))
                or qualified_display_ref(getattr(row, 'public_ref', None))
            ))
            setattr(entity, 'channel_codes', [
                ref.channel_catalog.channel_code
                for ref in (getattr(row, 'channel_refs', None) or [])
                if getattr(ref, 'channel_catalog', None) and ref.channel_catalog.channel_code
            ])
            _channel = getattr(row, 'channel', None)
            _catalog = getattr(_channel, 'catalog', None)
            setattr(entity, 'channel_title',
                    RecommendationRepository._authorized_channel_title(
                        _channel, getattr(row, 'channel_refs', None)))
            # Concerned identity's Telegram id for the presenter's
            # exact title comparison (never printed itself).
            setattr(entity, 'channel_telegram_id',
                    getattr(_channel, 'telegram_channel_id', None))
            setattr(entity, 'channel_code',
                    getattr(_catalog, 'channel_code', None)
                    if _catalog is not None
                    and RecommendationRepository._identity_matches(
                        getattr(_channel, 'telegram_channel_id', None),
                        getattr(_channel, 'channel_catalog_id', None)
                        or getattr(_catalog, 'id', None),
                        getattr(_catalog, 'telegram_channel_id', None),
                        getattr(_catalog, 'id', None)) else None)
            setattr(entity, 'valid_until', getattr(row, 'valid_until', None))
            setattr(entity, 'source_type', 'ANALYST_RECOMMENDATION')
            setattr(entity, 'is_user_trade', False)
            setattr(entity, 'source_recommendation_id', row.id)

            # Attach extra fields for logic
            if hasattr(row, 'profit_stop_active'):
                 setattr(entity, 'profit_stop_active', row.profit_stop_active)
                 setattr(entity, 'profit_stop_mode', row.profit_stop_mode)
                 setattr(entity, 'profit_stop_price', RecommendationRepository._to_decimal(row.profit_stop_price) if row.profit_stop_price is not None else None)
                 setattr(entity, 'profit_stop_trailing_value', RecommendationRepository._to_decimal(row.profit_stop_trailing_value) if row.profit_stop_trailing_value is not None else None)
            return entity
        except Exception as e:
            logger.error("Error translating ORM Recommendation ID %s: error_type=%s", getattr(row, 'id', 'N/A'), type(e).__name__)
            return None

    @staticmethod
    def _to_entity_from_user_trade(trade: UserTrade) -> Optional[RecommendationEntity]:
        if not trade: return None
        try:
            # ✅ USE NORMALIZATION
            safe_trade_status = RecommendationRepository.normalize_user_trade_status(trade.status)

            # Map UserTradeStatus to RecommendationStatus for display
            if safe_trade_status == UserTradeStatusEnum.CLOSED:
                domain_status = RecommendationStatusEntity.CLOSED
            elif safe_trade_status == UserTradeStatusEnum.ACTIVATED:
                domain_status = RecommendationStatusEntity.ACTIVE
            elif safe_trade_status == UserTradeStatusEnum.CANCELLED:
                domain_status = RecommendationStatusEntity.CANCELLED
            else: 
                domain_status = RecommendationStatusEntity.PENDING

            targets_data = trade.targets or []
            formatted_targets = [
                {"price": RecommendationRepository._to_decimal(t.get("price")),
                 "close_percent": t.get("close_percent", 0.0)} 
                 for t in targets_data if t.get("price") is not None
            ]

            if not formatted_targets:
                logger.warning(f"UserTrade {trade.id} has no valid targets. Skipping.")
                return None

            trade_entity = RecommendationEntity(
                id=trade.id,
                asset=Symbol(trade.asset),
                side=Side(trade.side),
                entry=Price(RecommendationRepository._to_decimal(trade.entry)),
                stop_loss=Price(RecommendationRepository._to_decimal(trade.stop_loss)),
                targets=Targets(formatted_targets),
                status=domain_status,
                order_type=OrderTypeEntity.MARKET,
                created_at=trade.created_at,
                closed_at=trade.closed_at,
                exit_price=RecommendationRepository._to_decimal(trade.close_price) if trade.close_price is not None else None,
                exit_strategy=ExitStrategyEntity.MANUAL_CLOSE_ONLY,
                analyst_id=trade.user_id,
                leverage_x=getattr(trade, "leverage_x", None),
            )
            
            trader = getattr(trade, 'user', None)
            # Same rule as recommendations: no USR-<user_id> / TRD-<trade.id>
            # manufactured from internal ids; absent stays absent.
            trader_code = getattr(trader, 'user_code', None)
            setattr(trade_entity, 'is_user_trade', True)
            setattr(trade_entity, 'record_id', trade.id)
            setattr(trade_entity, 'public_ref', getattr(trade, 'public_ref', None))
            setattr(trade_entity, 'scope_code', trader_code)
            setattr(trade_entity, 'scoped_sequence', getattr(trade, 'trader_sequence', None))
            setattr(trade_entity, 'display_ref', (
                scoped_display_ref(trader_code, 'T', getattr(trade, 'trader_sequence', None))
                or qualified_display_ref(getattr(trade, 'public_ref', None))
            ))
            watched_channel = getattr(trade, 'watched_channel', None)
            watched_catalog = getattr(watched_channel, 'catalog', None)
            source_recommendation = getattr(trade, 'source_recommendation', None)
            if isinstance(getattr(trade, 'entry_plan_terms', None), dict):
                trade_entity.entry_plan_terms = trade.entry_plan_terms
                trade_entity.native_order_kind = 'PLAN'
                trade_entity.source_plan_monitor = True
                if (getattr(source_recommendation, 'native_order_kind', None) == 'PLAN'
                        and source_recommendation.entry_plan_terms == trade.entry_plan_terms):
                    plan_source = RecommendationRepository._to_entity(source_recommendation)
                    if plan_source is not None:
                        trade_entity.native_acceptance_revision = plan_source.native_acceptance_revision
                        trade_entity.source_plan_status = plan_source.status
                        trade_entity.source_plan_events = plan_source.events
            source_channel = getattr(source_recommendation, 'channel', None)
            source_catalog = getattr(source_channel, 'catalog', None)
            if watched_channel is not None:
                # Resolve only on the watched identity itself, with
                # no known identifier conflict anywhere it borrows.
                _watched_tg = getattr(watched_channel,
                                      'telegram_channel_id', None)
                _watched_cat = (getattr(watched_channel,
                                        'channel_catalog_id', None)
                                or getattr(watched_catalog, 'id', None))
                _catalog_ok = (
                    watched_catalog is not None
                    and RecommendationRepository._identity_matches(
                        _watched_tg, _watched_cat,
                        getattr(watched_catalog, 'telegram_channel_id', None),
                        getattr(watched_catalog, 'id', None)))
                _same_ref = RecommendationRepository._matching_ref_catalog(
                    _watched_tg, _watched_cat,
                    getattr(source_recommendation, 'channel_refs', None))
                _source_cat = (getattr(source_channel,
                                       'channel_catalog_id', None)
                               or getattr(source_catalog, 'id', None))
                _same_source = (
                    RecommendationRepository._identity_matches(
                        _watched_tg, _watched_cat,
                        getattr(source_channel, 'telegram_channel_id', None),
                        _source_cat)
                    # The source's own bound catalog must also belong
                    # to the source identity, not a third channel.
                    and (source_catalog is None
                         or RecommendationRepository._identity_matches(
                             getattr(source_channel,
                                     'telegram_channel_id', None),
                             _source_cat,
                             getattr(source_catalog,
                                     'telegram_channel_id', None),
                             getattr(source_catalog, 'id', None))))
                _source_catalog_ok = (
                    _same_source and source_catalog is not None
                    and RecommendationRepository._identity_matches(
                        _watched_tg, _watched_cat,
                        getattr(source_catalog, 'telegram_channel_id', None),
                        getattr(source_catalog, 'id', None)))
                _title = RecommendationRepository._first_title([
                    getattr(watched_channel, 'channel_title', None),
                    getattr(watched_catalog, 'title', None)
                    if _catalog_ok else None,
                    getattr(_same_ref, 'title', None),
                    getattr(source_channel, 'title', None)
                    if _same_source else None,
                    getattr(source_catalog, 'title', None)
                    if _source_catalog_ok else None,
                ], [_watched_tg,
                    # Concerned (watched) identity only: conflicting
                    # catalog/source rows and other refs lend no id.
                    getattr(watched_catalog, 'telegram_channel_id', None)
                    if _catalog_ok else None,
                    getattr(_same_ref, 'telegram_channel_id', None),
                    getattr(source_channel, 'telegram_channel_id', None)
                    if _same_source else None,
                    getattr(source_catalog, 'telegram_channel_id', None)
                    if _source_catalog_ok else None])
                _code = ((getattr(watched_catalog, 'channel_code', None)
                          if _catalog_ok else None)
                         or getattr(_same_ref, 'channel_code', None)
                         or (getattr(source_catalog, 'channel_code', None)
                             if _source_catalog_ok else None))
            else:
                _title = RecommendationRepository._authorized_channel_title(
                    source_channel,
                    getattr(source_recommendation, 'channel_refs', None))
                _code = (getattr(source_catalog, 'channel_code', None)
                         if source_catalog is not None
                         and RecommendationRepository._identity_matches(
                             getattr(source_channel, 'telegram_channel_id', None),
                             getattr(source_channel,
                                     'channel_catalog_id', None)
                             or getattr(source_catalog, 'id', None),
                             getattr(source_catalog, 'telegram_channel_id', None),
                             getattr(source_catalog, 'id', None))
                         else None)
            setattr(trade_entity, 'channel_code', _code)
            setattr(trade_entity, 'channel_title', _title)
            setattr(trade_entity, 'channel_telegram_id',
                    getattr(watched_channel, 'telegram_channel_id', None)
                    if watched_channel is not None else
                    getattr(source_channel, 'telegram_channel_id', None))
            setattr(trade_entity, 'source_public_ref', getattr(source_recommendation, 'public_ref', None))
            setattr(trade_entity, 'source_analyst_code', getattr(getattr(source_recommendation, 'analyst', None), 'analyst_code', None))
            stored_source_type = getattr(trade, 'source_type', None)
            if getattr(trade, 'source_recommendation_id', None) is not None and stored_source_type in (None, 'FORWARD'):
                stored_source_type = 'TRACKED_RECOMMENDATION'
            setattr(trade_entity, 'source_type', stored_source_type or 'DIRECT_INPUT')
            # PR B: the closed card's result reason is read from the record's OWN events (owner
            # 155385741 item 2) - the read model must carry them, or the reason can never render.
            trade_entity.events = list(getattr(trade, 'events', None) or [])
            trade_entity.record_family = 'USER_TRADE'  # the read path's family marker for the card
            setattr(trade_entity, 'source_recommendation_id', trade.source_recommendation_id)
            setattr(trade_entity, 'orm_status_value', safe_trade_status.value) # Use normalized value
            setattr(trade_entity, 'market_assumed', getattr(trade, 'market_assumed', None))
            if trade.pnl_percentage is not None:
                setattr(trade_entity, 'final_pnl_percentage', float(trade.pnl_percentage))
                setattr(trade_entity, 'pnl_basis', getattr(trade, 'pnl_basis', None) or 'LEGACY_LAST_EXIT')
            
            setattr(trade_entity, 'market', user_trade_market(trade))  # stored market; a NULL legacy row is Futures (was hardcoded Futures)
            setattr(trade_entity, 'notes', None)
            setattr(trade_entity, 'activated_at', trade.activated_at)
            
            return trade_entity
        except Exception as e:
            logger.error("Error translating ORM UserTrade ID %s: error_type=%s", getattr(trade, 'id', 'N/A'), type(e).__name__)
            return None

    def list_all_for_user(self, session: Session, user_telegram_id: int) -> List[RecommendationEntity]:
        """Recommendation analytics read only the analyst's own published lifecycle."""
        from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection

        rows = (session.query(Recommendation)
                .join(Recommendation.analyst)
                .options(joinedload(Recommendation.analyst), selectinload(Recommendation.events))
                .filter(User.telegram_user_id == user_telegram_id, Recommendation.is_shadow.is_(False),
                        scalar_recommendation_projection())
                .order_by(Recommendation.id).all())
        return [entity for row in rows if (entity := self._to_entity(row)) is not None]

    def get(self, session: Session, rec_id: int) -> Optional[Recommendation]:
        return session.query(Recommendation).options(joinedload(Recommendation.analyst), selectinload(Recommendation.events)).filter(Recommendation.id == rec_id).first()

    def get_for_update(self, session: Session, rec_id: int) -> Optional[Recommendation]:
        return session.query(Recommendation).filter(Recommendation.id == rec_id).with_for_update().populate_existing().first()

    def list_all_active_triggers_data(self, session: Session) -> List[Dict[str, Any]]:
        from capitalguard.application.services.native_stage_b_recovery import live_plan_trigger
        from capitalguard.application.services.scalar_target_terms import scalar_target_terms

        # This method returns raw dicts for the engine.
        # It queries based on Enum values. Since we sanitized DB, this is safe.
        trigger_data = []
        
        # 1. Recommendations
        active_recs = session.query(Recommendation).options(selectinload(Recommendation.events), joinedload(Recommendation.analyst)).filter(
            Recommendation.status.in_([RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE]),
            Recommendation.is_shadow.is_(False),
            Recommendation.native_acceptance_revision.is_(None)
            | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX),
        ).all()
        
        for rec in active_recs:
            try:
                entry_dec = self._to_decimal(rec.entry)
                sl_dec = self._to_decimal(rec.stop_loss)
                targets_list = [{"price": self._to_decimal(t.get("price")) if isinstance(t, dict) else Decimal(0), "close_percent": t.get("close_percent", 0.0) if isinstance(t, dict) else 0.0} for t in (rec.targets or [])]
                if not targets_list: continue
                user_id_str = str(rec.analyst.telegram_user_id) if rec.analyst else None
                if not user_id_str: continue

                data = {
                    **(live_plan_trigger(rec) or {}),
                    "id": rec.id, "item_type": "recommendation", "user_id": user_id_str, "user_db_id": rec.analyst_id,
                    "asset": rec.asset, "side": rec.side, "entry": entry_dec, "stop_loss": sl_dec, "targets": targets_list,
                    "status": rec.status, "order_type": rec.order_type, "market": _index_market(rec.market),
                    "native_order_kind": getattr(rec, "native_order_kind", None),
                    "native_acceptance_revision": getattr(rec, "native_acceptance_revision", None),
                    "processed_events": {e.event_type for e in rec.events},
                    # Stuck-row settlement routing must survive index
                    # rebuild exactly as in the incremental path.
                    "open_size_percent": (Decimal(str(rec.open_size_percent))
                                          if getattr(rec, "open_size_percent", None) is not None else None),
                    "recorded_target_prices": _recorded_target_prices(rec.events),
                    "trailing_version": max((e.id for e in rec.events), default=None),
                    **({'scalar_target_terms': scalar_target_terms(rec.targets, rec.events)}
                       if rec.native_order_kind is None else {}),
                    "profit_stop_mode": getattr(rec, 'profit_stop_mode', 'NONE'),
                    # F-75: an unset value is None (as in the incremental path), never Decimal(0).
                    "profit_stop_price": self._opt_decimal(getattr(rec, 'profit_stop_price', None)),
                    "profit_stop_trailing_value": self._opt_decimal(getattr(rec, 'profit_stop_trailing_value', None)),
                    "profit_stop_trailing_unit": getattr(rec, 'profit_stop_trailing_unit', None),
                    "profit_stop_active": getattr(rec, 'profit_stop_active', False),
                    "entry_activation_price": self._to_decimal(getattr(rec, "entry_activation_price", None)) if getattr(rec, "entry_activation_price", None) is not None else None,
                    "original_published_at": None,
                    "created_at": rec.created_at,
                }
                trigger_data.append(data)
            except Exception as e: logger.error("Trigger data error Rec %s: error_type=%s", rec.id, type(e).__name__)

        # 2. UserTrades
        active_trades = session.query(UserTrade).options(joinedload(UserTrade.user), joinedload(UserTrade.source_recommendation), selectinload(UserTrade.events)).filter(
            UserTrade.status.in_([UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.ACTIVATED])
        ).all()

        for trade in active_trades:
            if is_unconfirmed_watch(trade):   # owner item 1: an unconfirmed-market WATCH item is not in the price index
                continue
            if getattr(trade, 'entry_plan_terms', None) is not None:
                continue  # Copies display the source result; they are not scalar evaluation candidates.
            try:
                entry_dec = self._to_decimal(trade.entry)
                sl_dec = self._to_decimal(trade.stop_loss)
                targets_list = [{"price": self._to_decimal(t.get("price")) if isinstance(t, dict) else Decimal(0), "close_percent": t.get("close_percent", 0.0) if isinstance(t, dict) else 0.0} for t in (trade.targets or [])]
                if not targets_list: continue
                user_id_str = str(trade.user.telegram_user_id) if trade.user else None
                if not user_id_str: continue
                src = getattr(trade, "source_recommendation", None)

                data = {
                    "id": trade.id, "item_type": "user_trade", "tracking_kind": getattr(trade, "tracking_kind", None), "user_id": user_id_str, "user_db_id": trade.user_id,
                    "asset": trade.asset, "side": trade.side, "entry": entry_dec, "stop_loss": sl_dec, "targets": targets_list,
                    "status": trade.status, "order_type": OrderTypeEnum.LIMIT, "market": user_trade_market(trade),
                    "processed_events": {e.event_type for e in trade.events},
                    "open_size_percent": (Decimal(str(trade.open_size_percent))
                                          if getattr(trade, "open_size_percent", None) is not None else None),
                    "recorded_target_prices": _recorded_target_prices(trade.events),
                    # F-75 (owner decision D7): a tracked trade inherits its source recommendation's
                    # protection exactly as the incremental path does; direct inputs keep NONE.
                    "profit_stop_mode": getattr(src, "profit_stop_mode", None) or "NONE",
                    "profit_stop_price": self._opt_decimal(getattr(src, "profit_stop_price", None)),
                    "profit_stop_trailing_value": self._opt_decimal(getattr(src, "profit_stop_trailing_value", None)),
                    "profit_stop_trailing_unit": getattr(trade, "profit_stop_trailing_unit", None) or getattr(src, "profit_stop_trailing_unit", None),
                    "profit_stop_active": bool(getattr(src, "profit_stop_active", False)),
                    "break_even_after_profit_pct": getattr(src, "break_even_after_profit_pct", None),
                    "break_even_buffer": getattr(src, "break_even_buffer", "0"),
                    "original_published_at": trade.original_published_at,
                    "created_at": trade.created_at,
                    "close_fill_ok": user_trade_close_fill_ok(trade),
                }
                trigger_data.append(data)
            except Exception as e: logger.error("Trigger data error Trade %s: error_type=%s", trade.id, type(e).__name__)

        return trigger_data

    def get_published_messages(self, session: Session, rec_id: int) -> List[PublishedMessage]:
        return session.query(PublishedMessage).filter(PublishedMessage.recommendation_id == rec_id).all()

    def get_open_recs_for_analyst(self, session: Session, analyst_user_id: int, *, scalar_web_only: bool = False) -> List[Recommendation]:
        query = session.query(Recommendation).options(
            joinedload(Recommendation.channel), selectinload(Recommendation.channel_refs)).filter(
            Recommendation.analyst_id == analyst_user_id,
            Recommendation.is_shadow.is_(False),
            Recommendation.status.in_([RecommendationStatusEnum.PENDING, RecommendationStatusEnum.ACTIVE]),
        )
        if scalar_web_only:
            from capitalguard.infrastructure.db.plan_projection import scalar_recommendation_projection
            query = query.filter(scalar_recommendation_projection())
        return query.order_by(Recommendation.created_at.desc()).all()

    def get_open_trades_for_trader(self, session: Session, trader_user_id: int, *, scalar_web_only: bool = False) -> List[UserTrade]:
        query = session.query(UserTrade).options(
            selectinload(UserTrade.watched_channel), joinedload(UserTrade.source_recommendation)).filter(
            UserTrade.user_id == trader_user_id, UserTrade.is_personal,
            UserTrade.status.in_([UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.ACTIVATED]),
        )
        if scalar_web_only:
            from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection
            query = query.filter(scalar_user_trade_projection())
        return query.order_by(UserTrade.created_at.desc()).all()

    def get_user_trade_by_id(self, session: Session, trade_id: int) -> Optional[UserTrade]:
        return session.query(UserTrade).options(selectinload(UserTrade.events)).filter(UserTrade.id == trade_id).first()

    def find_user_trade_by_source_id(self, session: Session, user_id: int, rec_id: int) -> Optional[UserTrade]:
        return session.query(UserTrade).filter(
            UserTrade.user_id == user_id, UserTrade.source_recommendation_id == rec_id,
            UserTrade.status.in_([UserTradeStatusEnum.WATCHLIST, UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.ACTIVATED])
        ).first()

    def get_events_for_recommendation(self, session: Session, rec_id: int) -> List[RecommendationEvent]:
        return session.query(RecommendationEvent).filter(RecommendationEvent.recommendation_id == rec_id).order_by(RecommendationEvent.event_timestamp.asc(), RecommendationEvent.id.asc()).all()

    def get_watched_channels_summary(self, session: Session, user_id: int) -> List[Dict[str, Any]]:
        from capitalguard.infrastructure.db.plan_projection import scalar_user_trade_projection

        try:
            active_statuses = [UserTradeStatusEnum.ACTIVATED, UserTradeStatusEnum.PENDING_ACTIVATION, UserTradeStatusEnum.WATCHLIST]
            subquery = (
                select(UserTrade.watched_channel_id, func.count(UserTrade.id).label("active_trade_count"))
                .where(UserTrade.user_id == user_id, UserTrade.is_personal, scalar_user_trade_projection(), UserTrade.status.in_(active_statuses))
                .group_by(UserTrade.watched_channel_id).subquery()
            )
            stmt = (
                select(WatchedChannel.id, WatchedChannel.channel_title, WatchedChannel.telegram_channel_id, func.coalesce(subquery.c.active_trade_count, 0).label("active_trade_count"))
                .join(subquery, subquery.c.watched_channel_id == WatchedChannel.id, isouter=True)
                .where(WatchedChannel.user_id == user_id)
                .order_by(WatchedChannel.channel_title)
            )
            results = session.execute(stmt).all()
            direct_input_count_stmt = (
                select(func.count(UserTrade.id))
                .where(UserTrade.user_id == user_id, UserTrade.is_personal, scalar_user_trade_projection(), UserTrade.status.in_(active_statuses), UserTrade.watched_channel_id.is_(None))
            )
            direct_input_count = session.execute(direct_input_count_stmt).scalar() or 0
            summary_list = [{"id": r.id, "title": r.channel_title, "count": r.active_trade_count} for r in results]
            if direct_input_count > 0: summary_list.append({"id": "direct", "title": "Direct Input", "count": direct_input_count})
            return summary_list
        except Exception as e:
            logger.error("Error fetching watched channels summary: error_type=%s", type(e).__name__)
            return []
#--- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/infrastructure/db/repository.py ---