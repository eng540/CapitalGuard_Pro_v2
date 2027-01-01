# --- START OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE (Version 14.0.0 - ADR-003) ---
# src/capitalguard/config.py
"""
✅ THE FIX (ADR-003): Added `AI_SERVICE_URL` to the Settings model.
    - This fixes the `AttributeError: 'Settings' object has no attribute 'AI_SERVICE_URL'`
      that was causing a crash loop when the new `ImageParsingService`
      was initialized by `boot.py`.
"""

from datetime import datetime, timezone
from typing import Annotated

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    # Environment / DB
    ENV: str = Field(default="dev")
    DATABASE_URL: str = Field(default="sqlite:///./dev.db")
    
    # ❌ REMOVED: REDIS_URL is now read directly in main.py to avoid startup race conditions.

    # Telegram
    TELEGRAM_BOT_TOKEN: str | None = None
    TELEGRAM_CHAT_ID: str | None = None
    TELEGRAM_PRIVACY_NOTICE_ENABLED: bool = False
    TELEGRAM_WEBHOOK_URL: str | None = None
    TELEGRAM_WEB_APP_URL: str | None = None
    TELEGRAM_WEB_APP_OWNER_CHAT_ID: int | None = Field(default=None, gt=0)
    TELEGRAM_WEBHOOK_SECRET: str | None = None
    TELEGRAM_CHANNEL_INVITE_LINK: str | None = None
    TELEGRAM_ADMIN_CHAT_ID: str | None = None
    TELEGRAM_ROLE_MENU_TEST_CHAT_ID: int | None = Field(default=None, gt=0)
    TELEGRAM_ROLE_MENU_ADDITIONAL_TEST_CHAT_IDS: frozenset[Annotated[int, Field(gt=0, strict=True)]] = frozenset()

    # Plans and caps: refuse over-limit historical forwards only when true. Default false = shadow (log only).
    PLAN_LIMITS_ENFORCED: bool = False

    # Admin configuration
    ADMIN_USERNAMES: str | None = None
    ADMIN_CONTACT: str | None = None

    # API / Security
    API_KEY: str | None = None
    # Legacy: owner control web_personal_reads (open by default) is the gate; this env no longer blocks.
    WEB_PERSONAL_READS_ENABLED: bool = False
    # Dedicated, diagnostics-only credential for /internal/alert-diagnostics and /internal/ready
    # (>=32 random chars, host secret store only; unset/short = those routes return 503,
    # public /ready unaffected). Never reuse API_KEY. See docs/READINESS_DIAGNOSTICS.md.
    ALERT_DIAG_KEY: str | None = None
    ENABLE_LOCAL_AUTH: bool = False
    CORS_ORIGINS: str = "*"

    # External Webhooks
    TV_WEBHOOK_SECRET: str | None = None

    # ✅ NEW (ADR-003): URL for the AI microservice
    # This setting is now loaded from the .env file
    AI_SERVICE_URL: str | None = None
    # Shared secret for an independent ai worker; unset = embedded loopback.
    AI_SERVICE_SHARED_SECRET: str | None = None

    # Observability
    SENTRY_DSN: str | None = None
    METRICS_ENABLED: bool = True
    # Optional one-shot timing of the existing notification worker, scoped to a private lab channel.
    PUBLICATION_PICKUP_TRACE_LAB_CHANNEL: int | None = Field(default=None, lt=0)

    # A6: weekly awareness notice for PENDING recommendations that never activated (owner 2026-12-06).
    PENDING_REMINDER_INTERVAL_HOURS: int = 168

    # R3 commercial gate: keep billing/charging disabled until Alpha retention approval.
    BILLING_ENABLED: bool = False

    # R5 commercial gate: automatic execution and Copy Trading are prohibited until
    # a separately approved commercial decision; no current code path reads this as true.
    COPY_TRADING_ENABLED: bool = False
    AUTO_TRADE_ENABLED: bool = False
    TRADE_LIVE_ENABLED: bool = False
    R5_OBSERVATION_STARTED_AT: datetime | None = None
    R5_OBSERVATION_WINDOW_HOURS: int = Field(default=168, ge=1, le=8760)

    # Only credential-free Spot source proof, not recommendation acceptance.
    NATIVE_SPOT_SOURCE_PROBE_ENABLED: bool = False
    NATIVE_SPOT_SEQUENCE_ACCEPTANCE_ENABLED: bool = False
    NATIVE_SPOT_PAPER_ANALYST_TELEGRAM_ID: int | None = Field(default=None, gt=0)

    # Historical connector gate: disabled until owner approval and connector acceptance.
    HISTORY_CONNECTOR_ENABLED: bool = False
    HISTORICAL_TRUST_PUBLIC_RANKING_ENABLED: bool = False
    # Exact administrator-approved analyst/channel code pairs. Empty means no no-account data release.
    PUBLIC_EVIDENCE_FILE_APPROVALS: dict[str, list[str]] = Field(default_factory=dict)
    # A message that states no market: OFF keeps it blocked for review. ON lets the simulation run on the price series
    # named below, always labelled "assumed" and never stored as the signal's market. Awaiting the user's choice.
    HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED: bool = False
    HISTORICAL_ASSUMED_MARKET: str = Field(default="FUTURES", pattern="^(FUTURES|SPOT)$")
    # Optional comma-separated historical signal ids the hourly q9 sweep classifies explicitly in
    # its admission log (diagnostics only; empty = off, no behaviour change). Bounded: first 20.
    Q9_ADMISSION_FOCUS_SIGNAL_IDS: str = ""
    HISTORICAL_TRUST_MIN_SAMPLE_SIZE: int = Field(default=20, ge=1, le=100000)
    HISTORICAL_TRUST_MIN_REPLAY_COVERAGE_PERCENT: float = Field(default=95.0, ge=0.0, le=100.0)

    # Temporal Forward Decisioning gate: metadata/explainability can ship before routing changes.
    TEMPORAL_DECISIONING_ENABLED: bool = False
    HISTORY_READER_ACCOUNT_ALIAS: str | None = None
    HISTORY_SESSION_SECRET_REF: str | None = None
    HISTORY_ALLOWED_CHANNEL_IDS: str = ""

    # Architecture phase 1: shadow market-event log beside the live path.
    # OFF by default.  The streamer re-reads EVENT_LOG_SHADOW_ENABLED
    # from the environment on every offer/flush, so flipping it stops
    # or starts the writer without a deploy; no decision reads the log
    # in this phase.  Queue bytes and total retained bytes are hard
    # caps; the retention cap stops the shadow, never deletes raw rows.
    EVENT_LOG_SHADOW_ENABLED: bool = False
    EVENT_LOG_SHADOW_MAX_QUEUE: int = Field(default=20000, ge=100)
    EVENT_LOG_SHADOW_BATCH_SIZE: int = Field(default=500, ge=10)
    EVENT_LOG_SHADOW_FLUSH_SECONDS: float = Field(default=1.0, ge=0.1)
    EVENT_LOG_SHADOW_MAX_QUEUE_BYTES: int = Field(
        default=16 * 1024 * 1024, ge=65536)
    EVENT_LOG_SHADOW_MAX_TOTAL_BYTES: int = Field(
        default=256 * 1024 * 1024, ge=1048576)

    # Architecture phase 3: path partitioning platform x market x
    # symbol at the PriceStreamer delivery point.  Each path owns a
    # bounded queue and forwarder into the router queue, so one
    # symbol's backlog or forwarder crash cannot stall the venue
    # callback or the other paths.  Only the governing platform
    # forwards to evaluation; another platform is a named witness.
    PATH_PARTITIONS_ENABLED: bool = True
    PATH_PARTITIONS_GOVERNING_PLATFORM: str = "binance"
    PATH_PARTITIONS_MAX_QUEUE_PER_PATH: int = Field(
        default=1000, ge=10)
    PATH_PARTITIONS_MAX_BYTES_PER_PATH: int = Field(
        default=8 * 1024 * 1024, ge=65536)
    PATH_PARTITIONS_MAX_TOTAL_BYTES: int = Field(
        default=64 * 1024 * 1024, ge=1048576)
    PATH_PARTITIONS_CRASH_CAP: int = Field(default=3, ge=1, le=100)
    PATH_PARTITIONS_QUARANTINE_SECONDS: float = Field(
        default=30.0, ge=0.0, le=3600.0)

    # Deployment profile (owner decision 2026-12-31 21:17/21:18 Aden):
    # CapitalGuard is built complete and host-agnostic.  The defaults
    # below preserve the current small deployment profile only; they are
    # operating settings, never architectural ceilings.  A larger
    # environment raises them by configuration with the same contracts,
    # without redesigning or shrinking the system.  Bounded queues and
    # lanes remain backpressure/safety controls, and venue-official
    # limits remain binding regardless of profile.
    DEPLOYMENT_PROFILE: str = "compact"
    # DECLARED ONLY (see infrastructure/deployment_profile.py and
    # docs/DEPLOYMENT_PROFILES.md): the intended role split for one
    # codebase across one process / several processes / many hosts.
    # Parsed and validated, but no startup path reads it yet, so it
    # neither starts nor suppresses any role in this process.
    WORKER_ROLES: str = "api,feed,evaluator,recovery,audit,outbox"
    # DECLARED ONLY: validated backend names for the future ports;
    # no adapter is selected or connected from these values, and
    # scale/distributed presets recording e.g. "nats"/"s3" here do
    # not activate a broker or object store.
    EVENT_BUS_BACKEND: str = "none"
    COORDINATION_BACKEND: str = "postgres"
    OBJECT_STORE_BACKEND: str = "none"
    ROUTER_QUEUE_SIZE: int = Field(default=5000, ge=10)
    SYMBOL_QUEUE_SIZE: int = Field(default=1000, ge=10)
    DISPATCH_PARKED_MAX_PER_KEY: int = Field(default=20000, ge=10)
    RESOURCE_LANE_RECOVERY_CAP: int = Field(default=2, ge=1)
    RESOURCE_LANE_SIMULATION_CAP: int = Field(default=1, ge=1)
    RESOURCE_LANE_AUDIT_CAP: int = Field(default=3, ge=1)
    CORE_IO_THREAD_WORKERS: int = Field(default=8, ge=1)
    ALERT_DB_THREAD_WORKERS: int = Field(default=8, ge=1)
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0)
    AGGTRADES_FUTURES_CALLS_PER_MINUTE: float = Field(default=60.0, gt=0)
    AGGTRADES_FUTURES_BURST_CALLS: int = Field(default=5, ge=0)
    AGGTRADES_SPOT_CALLS_PER_MINUTE: float = Field(default=40.0, gt=0)
    AGGTRADES_SPOT_BURST_CALLS: int = Field(default=3, ge=0)
    AGGTRADES_SPOT_RESERVED_CALLS_PER_MINUTE: float = Field(default=16.0, ge=0)
    AGGTRADES_SPOT_RESERVED_BURST_CALLS: int = Field(default=1, ge=0)

    @model_validator(mode="after")
    def _apply_deployment_profile(self):
        """Size the operating layer from the profile preset.

        Explicit settings (environment or constructor) always win over
        preset values; upgrading profile changes no logic.  Numeric
        preset values size existing settings; the scale/distributed
        backend names and WORKER_ROLES are declarations only and
        activate no adapter, role gating or extra host.
        """
        from capitalguard.infrastructure.deployment_profile import (
            COORDINATION_BACKENDS, EVENT_BUS_BACKENDS,
            OBJECT_STORE_BACKENDS, parse_worker_roles, profile_preset)
        for name, value in profile_preset(self.DEPLOYMENT_PROFILE).items():
            if name not in self.model_fields_set:
                object.__setattr__(self, name, value)
        parse_worker_roles(self.WORKER_ROLES)
        for field, allowed in (
                ("EVENT_BUS_BACKEND", EVENT_BUS_BACKENDS),
                ("COORDINATION_BACKEND", COORDINATION_BACKENDS),
                ("OBJECT_STORE_BACKEND", OBJECT_STORE_BACKENDS)):
            value = getattr(self, field).strip().lower()
            if value not in allowed:
                raise ValueError(
                    f"{field} must be one of {sorted(allowed)}; got {value!r}")
            object.__setattr__(self, field, value)
        return self

    @property
    def worker_roles(self) -> frozenset:
        from capitalguard.infrastructure.deployment_profile import (
            parse_worker_roles)
        return parse_worker_roles(self.WORKER_ROLES)


settings = Settings()


def validate_r5_noncommercial_controls() -> dict[str, bool]:
    """Fail closed if any prohibited commercial/execution flag is enabled during R5 HOLD."""
    controls = {
        "billing_enabled": settings.BILLING_ENABLED,
        "copy_trading_enabled": settings.COPY_TRADING_ENABLED,
        "auto_trade_enabled": settings.AUTO_TRADE_ENABLED,
        "trade_live_enabled": settings.TRADE_LIVE_ENABLED,
    }
    enabled = [name for name, value in controls.items() if value]
    if enabled:
        raise RuntimeError(f"R5 noncommercial gate rejected enabled controls: {', '.join(enabled)}")
    return controls


def get_r5_observation_status(now: datetime | None = None) -> dict[str, int | str | bool | None]:
    """Return a deterministic R5 observation-window snapshot without scheduling work."""
    started_at = settings.R5_OBSERVATION_STARTED_AT
    required_hours = settings.R5_OBSERVATION_WINDOW_HOURS
    if started_at is None:
        return {
            "started_at": None,
            "required_hours": required_hours,
            "elapsed_hours": 0,
            "remaining_hours": required_hours,
            "complete": False,
        }
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    elapsed_hours = max(0, int((reference - started_at).total_seconds() // 3600))
    return {
        "started_at": started_at.isoformat(),
        "required_hours": required_hours,
        "elapsed_hours": elapsed_hours,
        "remaining_hours": max(0, required_hours - elapsed_hours),
        "complete": elapsed_hours >= required_hours,
    }

# --- END OF FULL, FINAL, AND CONFIRMED READY-TO-USE FILE ---
