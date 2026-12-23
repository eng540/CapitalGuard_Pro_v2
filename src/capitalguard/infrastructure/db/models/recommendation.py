# src/capitalguard/infrastructure/db/models/recommendation.py (v25.4 - R1-S1 Event Link)
"""
SQLAlchemy ORM models.
✅ THE FIX (R1-S1 Hotfix 10): Linked UserTrade model to the new UserTradeEvent
       model via the 'events' relationship to solve notification spam (Bug B).
"""
from decimal import Decimal
import sqlalchemy as sa
from sqlalchemy import (
    Column, Integer, String, DateTime, Boolean,
    ForeignKey, Enum, Text, BigInteger, Numeric, func
)
from sqlalchemy.orm import deferred, relationship
from sqlalchemy.ext.hybrid import hybrid_property
from .base import Base, JSON_TYPE
from capitalguard.domain.entities import (
    RecommendationStatus as RecommendationStatusEnum,
    OrderType as OrderTypeEnum,
    ExitStrategy as ExitStrategyEnum,
    UserTradeStatus as UserTradeStatusEnum
)

# ... (AnalystProfile, Channel classes remain unchanged)
class AnalystProfile(Base):
    __tablename__ = 'analyst_profiles'
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete="CASCADE"), nullable=False, unique=True)
    public_name = Column(String(120), nullable=True)
    bio = Column(Text, nullable=True)
    specialty_market = Column(String(80), nullable=True)
    strategy_style = Column(String(80), nullable=True)
    profile_updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    is_public = Column(Boolean, default=False, server_default='false', nullable=False)
    user = relationship("User", back_populates="analyst_profile")
    stats = relationship("AnalystStats", back_populates="analyst_profile", uselist=False, cascade="all, delete-orphan")

class Channel(Base):
    __tablename__ = 'channels'
    id = Column(Integer, primary_key=True)
    analyst_id = Column(Integer, ForeignKey('users.id', ondelete="CASCADE"), nullable=False, index=True)
    channel_catalog_id = Column(Integer, ForeignKey('channel_catalog.id', ondelete="SET NULL"), nullable=True, index=True)
    telegram_channel_id = Column(BigInteger, unique=True, nullable=False, index=True)
    username = Column(String, nullable=True)
    title = Column(String, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    analyst = relationship("User", back_populates="owned_channels")
    catalog = relationship("ChannelCatalog")
    recommendations = relationship("Recommendation", back_populates="channel")

class Recommendation(Base):
    __tablename__ = 'recommendations'
    id = Column(Integer, primary_key=True)
    public_ref = Column(String(40), unique=True, nullable=True, index=True)
    analyst_sequence = Column(Integer, nullable=True, index=True)
    analyst_id = Column(Integer, ForeignKey('users.id', ondelete="CASCADE"), nullable=False, index=True)
    channel_id = Column(Integer, ForeignKey('channels.id'), nullable=True)
    asset = Column(String, nullable=False, index=True)
    side = Column(String, nullable=False)
    entry = Column(Numeric(20, 8), nullable=False)
    stop_loss = Column(Numeric(20, 8), nullable=False)
    targets = Column(JSON_TYPE, nullable=False)
    status = Column(Enum(RecommendationStatusEnum, name="recommendationstatusenum"), nullable=False, default=RecommendationStatusEnum.PENDING, index=True)
    order_type = Column(Enum(OrderTypeEnum, name="ordertypeenum"), nullable=False, default=OrderTypeEnum.LIMIT)
    exit_strategy = Column(Enum(ExitStrategyEnum, name="exitstrategyenum"), nullable=False, default=ExitStrategyEnum.CLOSE_AT_FINAL_TP)
    market = Column(String, nullable=True, default="Futures")
    notes = Column(Text, nullable=True)
    # Optional Futures leverage (1..125); NULL for Spot and for records where it was never given.
    leverage_x = Column(Integer, nullable=True)
    open_size_percent = Column(Numeric(5, 2), nullable=False, server_default='100.00')
    exit_price = Column(Numeric(20, 8), nullable=True)
    is_shadow = Column(Boolean, default=False, server_default='false', nullable=False, index=True)
    
    profit_stop_mode = Column(String(32), nullable=False, server_default='NONE')
    profit_stop_price = Column(Numeric(20, 8), nullable=True)
    profit_stop_trailing_value = Column(Numeric(20, 8), nullable=True)
    profit_stop_trailing_unit = Column(String(20), nullable=True)  # F-50: explicit unit; NULL/'legacy_guess' = pre-F-50 rows keep the <=10 heuristic
    # Active scalar trailing checkpoint; written atomically with the existing stop mutation.
    trailing_restart_checkpoint = deferred(Column(JSON_TYPE, nullable=True))
    profit_stop_active = Column(Boolean, nullable=False, server_default=sa.text('false'), index=True)
    break_even_after_profit_pct = Column(Numeric(10, 4), nullable=True)
    break_even_buffer = Column(Numeric(20, 8), nullable=False, server_default='0')

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    activated_at = Column(DateTime(timezone=True), nullable=True)
    # H2: STOP_MARKET records the first observed price that met the activation condition (results are evaluated on
    # it) and whether the activation was late (gap, or first evaluation after a restart). NULL for LIMIT/MARKET.
    entry_activation_price = Column(Numeric(20, 8), nullable=True)
    entry_activation_late = Column(Boolean, nullable=True)
    # V5-01 storage only; do not select these fields in ordinary legacy row reads.
    # No current lifecycle or application writer supplies these values.
    native_order_kind = deferred(Column(String(24), nullable=True))
    native_price_policy = deferred(Column(String(24), nullable=True))
    native_acceptance_revision = deferred(Column(String(64), nullable=True))
    native_eligible_at = deferred(Column(DateTime(timezone=True), nullable=True))
    native_entry_progress = deferred(Column(JSON_TYPE, nullable=True))
    # Set only on an explicitly accepted structured recommendation. Legacy rows remain NULL.
    entry_plan_terms = deferred(Column(JSON_TYPE, nullable=True))
    closed_at = Column(DateTime(timezone=True), nullable=True)
    # Analyst-set pending validity (owner decision 2026-12-23): NULL = valid
    # until the analyst cancels; a set value expires the pending rec then.
    valid_until = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    analyst = relationship("User", back_populates="created_recommendations")
    channel = relationship("Channel", back_populates="recommendations")
    events = relationship(
        "RecommendationEvent", back_populates="recommendation", cascade="all, delete-orphan", lazy="selectin",
        order_by=lambda: (RecommendationEvent.event_timestamp, RecommendationEvent.id),
    )
    user_trades = relationship("UserTrade", back_populates="source_recommendation")
    published_messages = relationship("PublishedMessage", back_populates="recommendation", cascade="all, delete-orphan")
    publication_deliveries = relationship("PublicationDelivery", back_populates="recommendation", cascade="all, delete-orphan")
    channel_refs = relationship("RecommendationChannelRef", back_populates="recommendation", cascade="all, delete-orphan")

class UserTrade(Base):
    __tablename__ = 'user_trades'
    id = Column(Integer, primary_key=True)
    public_ref = Column(String(40), unique=True, nullable=True, index=True)
    trader_sequence = Column(Integer, nullable=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id', ondelete="CASCADE"), nullable=False, index=True)
    source_recommendation_id = Column(Integer, ForeignKey('recommendations.id', ondelete="SET NULL"), nullable=True, index=True)
    
    watched_channel_id = Column(Integer, ForeignKey('watched_channels.id', ondelete="SET NULL"), nullable=True, index=True)
    
    asset = Column(String, nullable=False, index=True)
    side = Column(String, nullable=False)
    entry = Column(Numeric(20, 8), nullable=False)
    stop_loss = Column(Numeric(20, 8), nullable=False)
    targets = Column(JSON_TYPE, nullable=False)
    # Exact read-only snapshot of a Core plan; source remains the sole lifecycle writer.
    entry_plan_terms = deferred(Column(JSON_TYPE, nullable=True))
    
    status = Column(Enum(UserTradeStatusEnum, name="usertradestatus"), nullable=False, default=UserTradeStatusEnum.WATCHLIST, index=True)
    
    close_price = Column(Numeric(20, 8), nullable=True)
    pnl_percentage = Column(Numeric(10, 4), nullable=True)
    # D2 option A (20261204): pnl_percentage is the weighted price return when pnl_basis == WEIGHTED_EXITS; NULL basis = legacy row, never recomputed.
    last_exit_pnl_percentage = Column(Numeric(10, 4), nullable=True)
    pnl_basis = Column(String(24), nullable=True)
    open_size_percent = Column(Numeric(5, 2), nullable=False, default=Decimal('100.00'))  # migrated schema has NO server default (20251208 drops it): the ORM supplies 100.00
    # Optional Futures leverage (1..125); tracked trades inherit it from their source recommendation.
    leverage_x = Column(Integer, nullable=True)
    source_forwarded_text = Column(Text, nullable=True)
    source_type = Column(String(32), nullable=False, server_default="FORWARD", index=True)
    # Smart Forwarding M1a: NULL or 'PERSONAL' = a trade in the user's own portfolio (every row that exists today);
    # 'WATCH' = a tracked item outside the portfolio. Nullable and unwritten by any code yet: no row carries 'WATCH'.
    tracking_kind = Column(String(16), nullable=True)
    # M4.2: the replay boundary of a WATCH item. A replay owns every event strictly BEFORE this time, live owns the marker and
    # everything after. NULL = never replayed (every existing row).
    replay_marker_at = Column(DateTime(timezone=True), nullable=True)
    # Smart Forwarding M2: the market the item was stated or read as ('Futures' or 'Spot'). NULL = a legacy row, which
    # is tracked as Futures exactly as before. Written once at creation; never rewritten by the price engine.
    market = Column(String(16), nullable=True)
    # M2b: True = the post did not state the market and Futures was pre-filled; False = stated; NULL = legacy or tracked row.
    market_assumed = Column(Boolean, nullable=True)
    # M2c: the market price captured ONCE at the original post time (not the entry the publisher stated). Write-once: the
    # before_update guard below refuses any change after it is set. NULL = not captured (every legacy row).
    arrival_price = Column(Numeric(20, 8), nullable=True)
    arrival_source = Column(String(24), nullable=True)
    arrival_at = Column(DateTime(timezone=True), nullable=True)

    # UserTrade protection policy mirrors Recommendation so tracked trades can
    # inherit one canonical StrategyEngine contract without a parallel engine.
    profit_stop_mode = Column(String(32), nullable=False, server_default="NONE")
    profit_stop_price = Column(Numeric(20, 8), nullable=True)
    profit_stop_trailing_value = Column(Numeric(20, 8), nullable=True)
    profit_stop_trailing_unit = Column(String(20), nullable=True)  # F-50: explicit unit; NULL/'legacy_guess' = pre-F-50 rows keep the <=10 heuristic
    profit_stop_active = Column(Boolean, nullable=False, server_default=sa.text("false"), index=True)
    break_even_after_profit_pct = Column(Numeric(10, 4), nullable=True)
    break_even_buffer = Column(Numeric(20, 8), nullable=False, server_default="0")

    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    
    original_published_at = Column(DateTime(timezone=True), nullable=True) 
    activated_at = Column(DateTime(timezone=True), nullable=True) 
    closed_at = Column(DateTime(timezone=True), nullable=True)
    
    user = relationship("User", back_populates="user_trades")
    source_recommendation = relationship("Recommendation", back_populates="user_trades")
    watched_channel = relationship("WatchedChannel", back_populates="user_trades")
    
    # ✅ R1-S1 HOTFIX 10: Add relationship to the new event table
    events = relationship("UserTradeEvent", back_populates="user_trade", cascade="all, delete-orphan", lazy="selectin")

    @property
    def source_plan_delivery_id(self):
        if not isinstance(self.entry_plan_terms, dict):
            return None
        events = [event for event in self.events if event.event_type == 'TRACKING_STARTED']
        if len(events) != 1 or not isinstance(events[0].event_data, dict):
            return None
        data = events[0].event_data
        delivery_id = data.get('plan_source_delivery_id')
        if (data.get('copied_source_plan') is not True or data.get('source_recommendation_id') != self.source_recommendation_id
                or type(delivery_id) is not int or delivery_id <= 0):
            return None
        return delivery_id

    @hybrid_property
    def is_personal(self):
        """True for a portfolio trade. NULL (every legacy row) counts as personal; only an explicit 'WATCH' is excluded."""
        return self.tracking_kind != "WATCH"

    @is_personal.expression
    def is_personal(cls):
        return sa.or_(cls.tracking_kind.is_(None), cls.tracking_kind != "WATCH")


class RecommendationEvent(Base):
    __tablename__ = 'recommendation_events'
    id = Column(Integer, primary_key=True)
    recommendation_id = Column(Integer, ForeignKey('recommendations.id', ondelete="CASCADE"), nullable=False, index=True)
    event_type = Column(String(50), nullable=False, index=True)
    event_data = Column(JSON_TYPE, nullable=True)
    event_timestamp = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    recommendation = relationship("Recommendation", back_populates="events")

class Subscription(Base):
    __tablename__ = 'subscriptions'
    id = Column(Integer, primary_key=True)
    trader_user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    analyst_user_id = Column(Integer, ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    start_date = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    end_date = Column(DateTime(timezone=True), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)

class AnalystStats(Base):
    __tablename__ = 'analyst_stats'
    analyst_profile_id = Column(Integer, ForeignKey('analyst_profiles.id', ondelete='CASCADE'), primary_key=True)
    win_rate = Column(Numeric(5, 2), nullable=True)
    total_pnl = Column(Numeric(10, 4), nullable=True)
    total_trades = Column(Integer, default=0)
    last_updated = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)
    analyst_profile = relationship("AnalystProfile", back_populates="stats")

class PublishedMessage(Base):
    __tablename__ = 'published_messages'
    id = Column(Integer, primary_key=True)
    recommendation_id = Column(Integer, ForeignKey('recommendations.id', ondelete="CASCADE"), nullable=False, index=True)
    telegram_channel_id = Column(BigInteger, nullable=False)
    telegram_message_id = Column(BigInteger, nullable=False)
    recommendation = relationship("Recommendation", back_populates="published_messages")

class ArrivalPriceImmutableError(ValueError):
    pass


@sa.event.listens_for(UserTrade, "before_update")
def _arrival_is_write_once(mapper, connection, target):
    """The arrival price, its source and its time are captured once; once set they never change (vision v4.1)."""
    for name in ("arrival_price", "arrival_source", "arrival_at"):
        hist = sa.inspect(target).attrs[name].history
        if hist.has_changes() and hist.deleted and hist.deleted[0] is not None:
            raise ArrivalPriceImmutableError(f"{name} is write-once")


def _arrival_set_guard(target, value, oldvalue, initiator):
    """active_history=True loads the stored value even on an expired instance, so a change is caught at the assignment
    (the before_update check cannot see the old value once the instance was expired)."""
    from sqlalchemy.orm.attributes import NO_VALUE, NEVER_SET
    if oldvalue in (None, NO_VALUE, NEVER_SET):
        return
    if value != oldvalue:
        raise ArrivalPriceImmutableError("arrival is write-once")


for _col in (UserTrade.arrival_price, UserTrade.arrival_source, UserTrade.arrival_at):
    sa.event.listen(_col, "set", _arrival_set_guard, active_history=True)
