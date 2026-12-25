# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/boot.py --- v6
"""
src/capitalguard/boot.py — R3 Architecture
DI-Oriented Boot Layer compatible with:
- StrategyEngine v4.0
- AlertService v28-R3
- R3 Unified Services Architecture
"""

import logging
from typing import Dict, Any, Optional
from telegram.ext import Application, BasePersistence

from capitalguard.config import settings
from capitalguard.domain.protection_policy import TRAILING_PERCENT_MAX

# --- Core Service Imports (R3 DI Architecture) ---
from capitalguard.application.services import (
    TradeService,
    AnalyticsService,
    PriceService,
    AlertService,
    MarketDataService,
    AuditService,
    ImageParsingService,
    PerformanceService,
    CreationService,
    LifecycleService,
    DedupLedgerService,
    PublicationOutboxService,
)
from capitalguard.application.services.native_stage_b_spot import OfflineSpotEvidenceReader
from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
from capitalguard.application.services.native_stage_b_recovery import LivePlanEvidenceRegistry

# R3 Strategy engine v4.0
from capitalguard.application.strategy.engine import StrategyEngine

# Repository Layer
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository,
    UserRepository,
    ChannelRepository,
    ParsingRepository,
)
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository

# Notifiers, Executors
from capitalguard.infrastructure.notify.telegram import TelegramNotifier
from capitalguard.infrastructure.execution.binance_exec import BinanceExec, BinanceCreds

log = logging.getLogger(__name__)


def build_services(ptb_app: Optional[Application] = None, *,
                   offline_spot_evidence: Optional[OfflineSpotEvidenceReader] = None) -> Dict[str, Any]:
    """
    R3 — Full Dependency Tree Construction
    Unified DI Container:
      - Repositories
      - Core Services
      - Strategy Engine v4
      - AlertService (Action Executor)
      - Facade Services
    """
    log.info("Building services (R3 Architecture)...")

    services: Dict[str, Any] = {}

    try:
        # --- Notifier ---
        notifier = TelegramNotifier()
        if ptb_app:
            notifier.set_ptb_app(ptb_app)
        services["notifier"] = notifier

        # --- Repositories (singleton instances) ---
        recommendation_repo = RecommendationRepository()
        services["recommendation_repo"] = recommendation_repo
        services["recommendation_repo_class"] = RecommendationRepository
        services["user_repo_class"] = UserRepository
        services["channel_repo_class"] = ChannelRepository
        services["parsing_repo_class"] = ParsingRepository
        services["performance_repo_class"] = PerformanceRepository

        # --- Core Non-DI Services ---
        services["price_service"] = PriceService()
        services["market_data_service"] = MarketDataService()
        services["analytics_service"] = AnalyticsService(repo=recommendation_repo)
        services["performance_service"] = PerformanceService(repo_class=PerformanceRepository)
        services["audit_service"] = AuditService(
            rec_repo=recommendation_repo,
            user_repo_class=UserRepository
        )
        services["image_parsing_service"] = ImageParsingService()

        # --- R3 Specialized Services ---
        dedup_service = DedupLedgerService()
        services["dedup_service"] = dedup_service
        publication_outbox_service = PublicationOutboxService(
            repo=recommendation_repo,
            notifier=notifier,
            pickup_trace_lab_channel=settings.PUBLICATION_PICKUP_TRACE_LAB_CHANNEL,
        )
        services["publication_outbox_service"] = publication_outbox_service

        creation_service = CreationService(
            repo=recommendation_repo,
            notifier=notifier,
            market_data_service=services["market_data_service"],
            price_service=services["price_service"],
            dedup_service=dedup_service,
            outbox_service=publication_outbox_service,
        )

        lifecycle_service = LifecycleService(
            repo=recommendation_repo,
            notifier=notifier,
            outbox_service=publication_outbox_service,
        )

        # --- Strategy Engine v4 ---
        strategy_engine = StrategyEngine(
            lifecycle_service=lifecycle_service,
            storage=None,
            metrics=None,
            config={"percentage_threshold": TRAILING_PERCENT_MAX, "min_sl_move": "0"}
        )

        # --- AlertService (Action Executor) ---
        alert_service = AlertService(
            lifecycle_service=lifecycle_service,
            price_service=services["price_service"],
            repo=recommendation_repo,
            strategy_engine=strategy_engine,
        )

        alert_service.plan_evidence_owner = LivePlanEvidenceRegistry()
        # G: owner ops alarm reads live price-stream age from here.
        from capitalguard.application.services.owner_operations import (
            set_health_providers, set_outbox_waker)
        set_health_providers(health=alert_service.monitoring_health)
        set_outbox_waker(publication_outbox_service.wake)

        if offline_spot_evidence is not None:
            if type(offline_spot_evidence) is not OfflineSpotEvidenceReader:
                raise TypeError('Expected an offline Spot evidence reader')
            alert_service.native_stage_b_evidence_owner = offline_spot_evidence
        elif settings.NATIVE_SPOT_SOURCE_PROBE_ENABLED:
            from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate
            from capitalguard.infrastructure.db.uow import engine, independent_read_session, session_scope
            sequence_dispatch = None
            if settings.NATIVE_SPOT_SEQUENCE_ACCEPTANCE_ENABLED:
                from capitalguard.config import validate_r5_noncommercial_controls
                from capitalguard.application.services.native_stage_b_spot_sequence import NativeSpotSequenceDispatch
                validate_r5_noncommercial_controls()
                paper_analyst = settings.NATIVE_SPOT_PAPER_ANALYST_TELEGRAM_ID
                if paper_analyst is None:
                    raise RuntimeError('Native Spot sequence requires a dedicated paper analyst')
                sequence_dispatch = NativeSpotSequenceDispatch(
                    lifecycle_service, independent_read_session, session_scope, paper_analyst=paper_analyst,
                    writer_fence=PostgresSpotProbeGate.fences_writer,
                )
                creation_service.native_stage_b_acceptance_enabled = True
                creation_service.native_spot_sequence_only = True
                creation_service.native_spot_paper_analyst = paper_analyst
            live_spot = LiveSpotEvidenceOwner(PostgresSpotProbeGate(engine), on_verified_page=sequence_dispatch)
            alert_service.native_stage_b_evidence_owner = live_spot
            services['native_spot_evidence_owner'] = live_spot
            notifier.native_spot_card_quote_reader = live_spot.live_card_quote

        # --- Trade Facade (wraps creation + lifecycle) ---
        trade_service_facade = TradeService(
            repo=recommendation_repo,
            notifier=notifier,
            market_data_service=services["market_data_service"],
            price_service=services["price_service"],
            creation_service=creation_service,
            lifecycle_service=lifecycle_service
        )

        # --- Circular DI (R3 Safe Wiring) ---
        creation_service.alert_service = alert_service
        creation_service.lifecycle_service = lifecycle_service

        lifecycle_service.alert_service = alert_service

        trade_service_facade.alert_service = alert_service

        strategy_engine.lifecycle_service = lifecycle_service

        # --- Register all in container ---
        services["trade_service"] = trade_service_facade
        services["creation_service"] = creation_service
        services["lifecycle_service"] = lifecycle_service
        services["strategy_engine"] = strategy_engine
        services["alert_service"] = alert_service
        notifier.card_quote_reader = alert_service.observed_card_quote

        log.info("Services built successfully (R3 Architecture).")
        return services

    except Exception as e:
        log.critical("Service building failed: error_type=%s", type(e).__name__)
        raise


def bootstrap_app(persistence: Optional[BasePersistence] = None) -> Optional[Application]:
    """
    Telegram Application Bootstrapper (unchanged)
    Responsible for initiating PTB App.
    """
    if not settings.TELEGRAM_BOT_TOKEN:
        log.error("TELEGRAM_BOT_TOKEN not set.")
        return None

    try:
        if persistence is None:
            if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED:
                raise RuntimeError("Telegram privacy notice mode requires production persistence (Redis or PostgreSQL).")
            from telegram.ext import PicklePersistence
            persistence = PicklePersistence(filepath="./telegram_bot_persistence")

        ptb_app = (
            Application.builder()
            .token(settings.TELEGRAM_BOT_TOKEN)
            .persistence(persistence)
            .build()
        )

        log.info("Telegram Application built.")
        return ptb_app

    except Exception as e:
        log.critical("Application bootstrap failed: error_type=%s", type(e).__name__)
        raise
# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE: src/capitalguard/boot.py ---