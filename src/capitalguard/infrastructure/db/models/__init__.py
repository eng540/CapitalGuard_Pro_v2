from .backup_schedule import BackupSchedule
# --- src/capitalguard/infrastructure/db/models/__init__.py ---
"""
This file makes the 'models' directory a package and ensures all SQLAlchemy ORM
models are discoverable by Alembic and the application.
✅ THE FIX (R1-S1 HOTFIX 10): Added UserTradeEvent to the imports and __all__ list.
"""

from .base import Base 
from .auth import User, UserType 
from .recommendation import (
    RecommendationStatusEnum,
    OrderTypeEnum,
    ExitStrategyEnum,
    UserTradeStatusEnum,
    AnalystProfile,
    Channel,
    Recommendation,
    UserTrade,
    RecommendationEvent,
    Subscription,
    AnalystStats,
    PublishedMessage,
) 
from .parsing import ParsingTemplate, ParsingAttempt 
from .watched_channel import WatchedChannel
# ✅ R1-S1 HOTFIX 10: Import the new event model
from .user_trade_event import UserTradeEvent
from .source_declared_result import SourceDeclaredResult
from .dedup import DedupLedger
from .ai_retry_job import AiRetryJob
from .chart_levels_record import ChartLevelsRecord
from .publication_delivery import PublicationDelivery, PublicationDeliveryOperation, PublicationDeliveryStatus
from .identity import ScopedIdentityCounter
from .channel_catalog import ChannelCatalog
from .recommendation_channel_ref import RecommendationChannelRef
from .entitlement import EntitlementGrant, SubscriptionLedgerEntry
from .plan import PlanDefinition, PlanLimit, UsageEvent, UserPlanAssignment
from .historical_signal import (
    HistoricalImportBatch,
    HistoricalMarketEvidence,
    HistoricalSignalEvidence,
    HistoricalSignal,
    HistoricalSignalEvent,
    HistoricalSignalAttribution,
    HistoricalCompletionAttempt,
)
from .provider_throttle import ProviderThrottle
from .historical_forwarding import HistoricalForwardReceipt
from .historical_message import HistoricalCanonicalMessage, HistoricalMessageRevision, HistoricalMessageRelationship
from .historical_content_interpretation import HistoricalContentInterpretation
from .historical_financial_candidate import HistoricalFinancialCandidate
from .historical_adjudication import HistoricalRecommendationDraft
from .historical_signal_materialization import HistoricalSignalMaterialization
from .historical_replay_run import HistoricalReplayRun
from .historical_shadow_channel import HistoricalShadowChannel
from .temporal_forward_decision import TemporalForwardDecision
from .web_command_audit import WebCommandAudit
from .native_spot_probe import NativeSpotProbeGate
from .owner_surface_control import OwnerSurfaceControl
from .event_log import (MarketEventLog, MarketEventBatchHead,
                        MarketEventLogAnchor)
from .evaluation_checkpoint import (
    EvaluationCheckpoint, EvaluationIntervalDeposit, EvaluationResult)
from .path_lease import PathLease, ShardAssignment
from .progress_checkpoint import (
    PathProgressCheckpoint, MarketEventReceipt, EvidenceManifest)
from .role_menu_scope import RoleMenuScope
from .channel_audit_retry_job import ChannelAuditRetryJob
from .telegram_persistence import TelegramPersistenceEntry
from .analyst_upgrade_request import AnalystUpgradeRequest
from .market_gap import MarketGapRow, MarketGapEvidenceRow

# Backward-compatible export used by existing service tests and integrations.
UserTradeStatus = UserTradeStatusEnum

__all__ = [
    "Base",
    "User",
    "UserType",
    "AnalystProfile",
    "Channel",
    "Recommendation",
    "UserTrade",
    "RecommendationEvent",
    "Subscription",
    "AnalystStats",
    "PublishedMessage",
    "RecommendationStatusEnum",
    "OrderTypeEnum",
    "ExitStrategyEnum",
    "UserTradeStatusEnum",
    "UserTradeStatus",
    "ParsingTemplate", 
    "ParsingAttempt", 
    "WatchedChannel",
    # ✅ R1-S1 HOTFIX 10: Export the new event model
    "UserTradeEvent",
    "SourceDeclaredResult",
    "DedupLedger",
    "AiRetryJob",
    "ChannelAuditRetryJob",
    "TelegramPersistenceEntry",
    "ChartLevelsRecord",
    "PublicationDelivery",
    "PublicationDeliveryOperation",
    "PublicationDeliveryStatus",
    "ScopedIdentityCounter",
    "ChannelCatalog",
    "RecommendationChannelRef",
    "EntitlementGrant",
    "SubscriptionLedgerEntry",
    "PlanDefinition",
    "PlanLimit",
    "UserPlanAssignment",
    "UsageEvent",
    "HistoricalImportBatch",
    "HistoricalMarketEvidence",
    "HistoricalSignalEvidence",
    "HistoricalSignal",
    "HistoricalSignalEvent",
    "HistoricalSignalAttribution",
    "HistoricalForwardReceipt",
    "HistoricalCanonicalMessage",
    "HistoricalMessageRevision",
    "HistoricalMessageRelationship",
    "HistoricalContentInterpretation",
    "HistoricalFinancialCandidate",
    "HistoricalRecommendationDraft",
    "HistoricalSignalMaterialization",
    "HistoricalReplayRun",
    "HistoricalShadowChannel",
    "TemporalForwardDecision",
    "WebCommandAudit",
    "NativeSpotProbeGate",
    "RoleMenuScope",
    "AnalystUpgradeRequest",
    "MarketEventLog",
    "MarketEventBatchHead",
    "MarketEventLogAnchor",
    "EvaluationCheckpoint",
    "EvaluationIntervalDeposit",
    "EvaluationResult",
    "MarketGapRow",
    "MarketGapEvidenceRow",
    "PathLease",
    "ShardAssignment",
    "PathProgressCheckpoint",
    "MarketEventReceipt",
    "EvidenceManifest",
]
# --- END of models init ---
