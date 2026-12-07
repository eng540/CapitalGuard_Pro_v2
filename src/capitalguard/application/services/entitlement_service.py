"""R3 non-commercial entitlements and zero-value ledger service."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import desc, func, select, text
from sqlalchemy.orm import Session

from capitalguard.config import settings
from capitalguard.infrastructure.db.models import EntitlementGrant, SubscriptionLedgerEntry


class BillingDisabledError(RuntimeError):
    """Raised when a commercial operation is attempted before the R3 gate opens."""


logger = logging.getLogger(__name__)

# Process-local count of meter-lock waits that timed out and failed open (read by /ready, informational). Stays 0 while
# PLAN_LIMITS_ENFORCED is false, because the lock is never attempted then.
METER_LOCK_TIMEOUTS = 0


class EntitlementService:
    """Auditable feature grants for Alpha; deliberately contains no charge operation."""

    def __init__(self, billing_enabled: bool | None = None):
        self.billing_enabled = settings.BILLING_ENABLED if billing_enabled is None else bool(billing_enabled)

    def assert_commercially_disabled(self) -> None:
        if self.billing_enabled:
            raise BillingDisabledError(
                "Commercial billing is not implemented in this R3 slice; keep BILLING_ENABLED=false."
            )

    @staticmethod
    def _utc(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def grant_alpha(
        self,
        session: Session,
        user_id: int,
        feature_codes: Iterable[str],
        *,
        idempotency_key: str,
        actor_user_id: int | None = None,
        starts_at: datetime | None = None,
        ends_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> list[EntitlementGrant]:
        """Grant zero-cost Alpha features; repeated keys are safe and do not duplicate rows."""
        self.assert_commercially_disabled()
        features = sorted({str(code).strip().upper() for code in feature_codes if str(code).strip()})
        if not features:
            raise ValueError("At least one feature code is required")
        if len(idempotency_key.strip()) < 8:
            raise ValueError("idempotency_key must contain at least 8 characters")

        now = self._utc(starts_at) or datetime.now(timezone.utc)
        expiry = self._utc(ends_at)
        grants: list[EntitlementGrant] = []
        for feature_code in features:
            grant_key = f"{idempotency_key.strip()}:{feature_code}"
            existing = session.execute(
                select(EntitlementGrant).where(EntitlementGrant.idempotency_key == grant_key)
            ).scalar_one_or_none()
            if existing is not None:
                grants.append(existing)
                continue
            ledger_key = f"{grant_key}:ledger"
            ledger = session.execute(
                select(SubscriptionLedgerEntry).where(
                    SubscriptionLedgerEntry.idempotency_key == ledger_key
                )
            ).scalar_one_or_none()
            if ledger is None:
                session.add(
                    SubscriptionLedgerEntry(
                        user_id=user_id,
                        entry_type="ALPHA_GRANT",
                        plan_code="ALPHA",
                        feature_code=feature_code,
                        amount_minor=0,
                        currency="USD",
                        provider="INTERNAL",
                        status="RECORDED",
                        actor_user_id=actor_user_id,
                        idempotency_key=ledger_key,
                        metadata_json=metadata or {},
                        occurred_at=now,
                    )
                )
            grant = EntitlementGrant(
                user_id=user_id,
                feature_code=feature_code,
                source="ALPHA_GRANT",
                status="GRANTED",
                starts_at=now,
                ends_at=expiry,
                actor_user_id=actor_user_id,
                idempotency_key=grant_key,
                metadata_json=metadata or {},
            )
            session.add(grant)
            grants.append(grant)
        session.flush()
        return grants

    def revoke(
        self,
        session: Session,
        user_id: int,
        feature_code: str,
        *,
        idempotency_key: str,
        actor_user_id: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> EntitlementGrant:
        """Append a revoke decision; no grant row is deleted."""
        self.assert_commercially_disabled()
        feature = str(feature_code).strip().upper()
        if not feature:
            raise ValueError("feature_code is required")
        if len(idempotency_key.strip()) < 8:
            raise ValueError("idempotency_key must contain at least 8 characters")
        revoke_key = f"{idempotency_key.strip()}:{feature}:revoke"
        existing = session.execute(
            select(EntitlementGrant).where(EntitlementGrant.idempotency_key == revoke_key)
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        now = datetime.now(timezone.utc)
        session.add(
            SubscriptionLedgerEntry(
                user_id=user_id,
                entry_type="REVOKE",
                plan_code="ALPHA",
                feature_code=feature,
                amount_minor=0,
                currency="USD",
                provider="INTERNAL",
                status="RECORDED",
                actor_user_id=actor_user_id,
                idempotency_key=f"{revoke_key}:ledger",
                metadata_json=metadata or {},
                occurred_at=now,
            )
        )
        decision = EntitlementGrant(
            user_id=user_id,
            feature_code=feature,
            source="INTERNAL",
            status="REVOKED",
            starts_at=now,
            revoked_at=now,
            actor_user_id=actor_user_id,
            idempotency_key=revoke_key,
            metadata_json=metadata or {},
        )
        session.add(decision)
        session.flush()
        return decision

    def has_feature(self, session: Session, user_id: int, feature_code: str, *, at: datetime | None = None) -> bool:
        feature = str(feature_code).strip().upper()
        moment = self._utc(at) or datetime.now(timezone.utc)
        rows = session.execute(
            select(EntitlementGrant)
            .where(
                EntitlementGrant.user_id == user_id,
                EntitlementGrant.feature_code == feature,
                EntitlementGrant.starts_at <= moment,
            )
            .order_by(desc(EntitlementGrant.created_at), desc(EntitlementGrant.id))
        ).scalars().all()
        if not rows:
            return False
        latest = rows[0]
        return latest.status == "GRANTED" and (latest.ends_at is None or latest.ends_at >= moment)

    def list_active(self, session: Session, user_id: int, *, at: datetime | None = None) -> list[str]:
        moment = self._utc(at) or datetime.now(timezone.utc)
        rows = session.execute(
            select(EntitlementGrant)
            .where(
                EntitlementGrant.user_id == user_id,
                EntitlementGrant.starts_at <= moment,
            )
            .order_by(EntitlementGrant.feature_code.asc(), desc(EntitlementGrant.created_at), desc(EntitlementGrant.id))
        ).scalars().all()
        active: dict[str, bool] = {}
        for row in rows:
            if row.feature_code in active:
                continue
            active[row.feature_code] = (
                row.status == "GRANTED"
                and (row.ends_at is None or row.ends_at >= moment)
            )
        return sorted(feature for feature, is_active in active.items() if is_active)

    # --- Plans and caps (PR 1 of the plans design note): read-only resolution, wired to no handler, no enforcement ---
    DEFAULT_PLAN = "FREE"

    def plan_for(self, session: Session, user_id: int, *, at: datetime | None = None) -> str:
        """Plan code in force at `at` (latest assignment whose window covers it). With no assignment: ANALYST for a
        user whose user_type is ANALYST (owner default: Analyst without numeric caps in phase 1), else FREE."""
        from capitalguard.infrastructure.db.models import User, UserPlanAssignment

        moment = self._utc(at) or datetime.now(timezone.utc)
        rows = session.execute(
            select(UserPlanAssignment)
            .where(UserPlanAssignment.user_id == user_id, UserPlanAssignment.starts_at <= moment)
            .order_by(desc(UserPlanAssignment.starts_at), desc(UserPlanAssignment.id))
        ).scalars().all()
        for row in rows:
            ends = self._utc(row.ends_at)
            if ends is None or ends >= moment:
                return row.plan_code
        user = session.get(User, user_id)
        if user is not None and str(getattr(user.user_type, "value", user.user_type)).upper() == "ANALYST":
            return "ANALYST"
        return self.DEFAULT_PLAN

    LIMIT_KEYS = frozenset({"ACTIVE_TRACKED_RECS", "CHANNELS", "HISTORICAL_FORWARDS_PER_DAY"})

    def limit_for(self, session: Session, user_id: int, limit_key: str, *, at: datetime | None = None) -> int | None:
        """Configured limit for the user's plan. None means UNLIMITED (stored NULL).

        An unknown key (not in LIMIT_KEYS) raises ValueError, and a known key with no configured row for the plan
        raises LookupError: a typo or a missing config row must never read as "unlimited"."""
        from capitalguard.infrastructure.db.models import PlanLimit

        key = str(limit_key).strip().upper()
        if key not in self.LIMIT_KEYS:
            raise ValueError(f"Unknown limit key: {key!r}")
        plan = self.plan_for(session, user_id, at=at)
        row = session.execute(
            select(PlanLimit).where(PlanLimit.plan_code == plan, PlanLimit.limit_key == key)
        ).scalar_one_or_none()
        if row is None:
            raise LookupError(f"No limit configured for plan {plan} key {key}")
        return row.limit_value

    # --- Plans and caps PR 2: historical forward meter, SHADOW only (measures and decides, refuses nothing) ---
    @staticmethod
    def utc_day_window(at: datetime | None = None) -> tuple[datetime, datetime]:
        """[start, next start) of the UTC calendar day containing `at` (owner decision: UTC calendar-day reset)."""
        moment = (at or datetime.now(timezone.utc))
        moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, start + timedelta(days=1)

    def historical_forwards_used(self, session: Session, user_id: int, *, at: datetime | None = None) -> int:
        """STAGED historical forward receipts of this user in the current UTC day. The receipts table is the
        meter (design note section 3): no second counter, so nothing can drift."""
        from capitalguard.infrastructure.db.models import HistoricalForwardReceipt

        start, end = self.utc_day_window(at)
        return int(session.execute(
            select(func.count()).select_from(HistoricalForwardReceipt).where(
                HistoricalForwardReceipt.forwarding_user_id == user_id,
                HistoricalForwardReceipt.validation_status == "STAGED",
                HistoricalForwardReceipt.created_at >= start,
                HistoricalForwardReceipt.created_at < end,
            )
        ).scalar_one())

    def historical_forward_decision(
        self, session: Session, user_id: int, *, is_admin: bool = False, at: datetime | None = None,
    ) -> "ForwardCapDecision":
        """What enforcement WOULD do for the user's latest staged forward. `used` includes that forward, so
        `allowed` is False only when used > limit. Admin is never capped. A missing plan_limits row is reported as
        NO_LIMIT_CONFIGURED (allowed) rather than silently reading as unlimited."""
        _, resets_at = self.utc_day_window(at)
        used = self.historical_forwards_used(session, user_id, at=at)
        if is_admin:
            return ForwardCapDecision(True, used, None, resets_at, "ADMIN_UNCAPPED")
        try:
            limit = self.limit_for(session, user_id, "HISTORICAL_FORWARDS_PER_DAY", at=at)
        except LookupError:
            return ForwardCapDecision(True, used, None, resets_at, "NO_LIMIT_CONFIGURED")
        if limit is None:
            return ForwardCapDecision(True, used, None, resets_at, "UNLIMITED")
        return ForwardCapDecision(used <= limit, used, limit, resets_at, "WITHIN_LIMIT" if used <= limit else "OVER_LIMIT")


    # --- Plans and caps PR 4: ACTIVE_TRACKED_RECS meter, SHADOW only ---
    ACTIVE_TRACKED_STATUSES = ("PENDING_ACTIVATION", "ACTIVATED")  # owner: PENDING counts as active; WATCHLIST does not

    def active_tracked_recs_used(self, session: Session, user_id: int) -> int:
        """Live count of the user's active tracked trades (current state, no second counter)."""
        from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum

        statuses = [UserTradeStatusEnum[name] for name in self.ACTIVE_TRACKED_STATUSES]
        return int(session.execute(
            select(func.count()).select_from(UserTrade).where(UserTrade.user_id == user_id, UserTrade.is_personal, UserTrade.status.in_(statuses))
        ).scalar_one())

    def tracked_rec_decision(self, session: Session, user_id: int, *, is_admin: bool = False) -> "ForwardCapDecision":
        """What enforcement WOULD do for a tracked trade that was just added. `used` includes it, so `allowed` is False
        only when used > limit. Same rules as the forward cap: admin never capped, a missing limit row is reported as
        NO_LIMIT_CONFIGURED, NULL limit is UNLIMITED. There is no reset window: this is a current-state count."""
        used = self.active_tracked_recs_used(session, user_id)
        if is_admin:
            return ForwardCapDecision(True, used, None, None, "ADMIN_UNCAPPED")
        try:
            limit = self.limit_for(session, user_id, "ACTIVE_TRACKED_RECS")
        except LookupError:
            return ForwardCapDecision(True, used, None, None, "NO_LIMIT_CONFIGURED")
        if limit is None:
            return ForwardCapDecision(True, used, None, None, "UNLIMITED")
        return ForwardCapDecision(used <= limit, used, limit, None, "WITHIN_LIMIT" if used <= limit else "OVER_LIMIT")

    # --- Plans and caps PR 5: admin assignment (ADMIN_GRANT only) and a read-only usage view ---
    MAX_ASSIGNMENT_DAYS = 3650

    def assign_plan(
        self, session: Session, user_id: int, plan_code: str, *, actor_user_id: int | None, idempotency_key: str,
        days: int | None = None, at: datetime | None = None,
    ):
        """Record an ADMIN_GRANT assignment starting now (optionally for `days`). Returns (assignment, created).
        The plan must exist and be active. A repeated idempotency_key (unique constraint, savepoint) returns the stored row (created=False): a retried
        Telegram update never writes twice. Source PAYMENT does not exist in this phase."""
        from sqlalchemy.exc import IntegrityError
        from capitalguard.infrastructure.db.models import PlanDefinition, UserPlanAssignment

        code = str(plan_code or "").strip().upper()
        plan = session.get(PlanDefinition, code)
        if plan is None or not plan.is_active:
            raise ValueError(f"Unknown or inactive plan: {code!r}")
        if days is not None and not (1 <= int(days) <= self.MAX_ASSIGNMENT_DAYS):
            raise ValueError("days must be between 1 and %d" % self.MAX_ASSIGNMENT_DAYS)
        start = self._utc(at) or datetime.now(timezone.utc)
        row = UserPlanAssignment(
            user_id=user_id, plan_code=code, starts_at=start, ends_at=start + timedelta(days=int(days)) if days else None,
            source="ADMIN_GRANT", actor_user_id=actor_user_id, idempotency_key=idempotency_key,
        )
        try:
            with session.begin_nested():
                session.add(row)
        except IntegrityError:
            existing = session.execute(
                select(UserPlanAssignment).where(UserPlanAssignment.idempotency_key == idempotency_key)
            ).scalar_one()
            return existing, False
        return row, True

    def usage_summary(self, session: Session, user_id: int, *, at: datetime | None = None) -> dict:
        """Read-only: plan in force, each limit and current use. Refuses and writes nothing."""
        _, resets_at = self.utc_day_window(at)
        out = {"plan": self.plan_for(session, user_id, at=at), "resets_at": resets_at, "meters": {}}
        used = {
            "HISTORICAL_FORWARDS_PER_DAY": self.historical_forwards_used(session, user_id, at=at),
            "ACTIVE_TRACKED_RECS": self.active_tracked_recs_used(session, user_id),
        }
        for key in sorted(self.LIMIT_KEYS):
            try:
                limit, configured = self.limit_for(session, user_id, key, at=at), True
            except LookupError:
                limit, configured = None, False
            out["meters"][key] = {"used": used.get(key), "limit": limit, "configured": configured}
        return out

    @staticmethod
    def is_plan_admin(session: Session, user_id: int) -> bool:
        """Admin = the numeric TELEGRAM_ADMIN_CHAT_ID user (same rule as the admin filter); never capped."""
        from capitalguard.infrastructure.db.models import User

        user = session.get(User, user_id)
        admin_id = str(getattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "") or "")
        return bool(user is not None and admin_id and str(user.telegram_user_id) == admin_id)

    METER_LOCK_NAMESPACE = 7142
    METER_LOCK_WAIT_SECONDS = 2.0

    @classmethod
    def lock_user_meters(cls, session: Session, user_id: int, *, wait_seconds: float | None = None) -> bool:
        """Serialise the count-based meters per user (concurrent transactions each read used=N and both passed, #553).
        A transaction-scoped PostgreSQL advisory lock, taken just BEFORE the count and held to commit/rollback, so a
        competing transaction counts only after this one committed. Only when PLAN_LIMITS_ENFORCED is on and the bind
        is PostgreSQL (otherwise False, nothing happens). Bounded wait via try-lock polling (no SET LOCAL side effects);
        on timeout or any error it fails OPEN: logs, returns False, never raises, never blocks creation for good."""
        if not bool(getattr(settings, "PLAN_LIMITS_ENFORCED", False)):
            return False
        wait = cls.METER_LOCK_WAIT_SECONDS if wait_seconds is None else wait_seconds
        try:
            if session.get_bind().dialect.name != "postgresql":
                return False
            deadline = time.monotonic() + wait
            with session.begin_nested():
                while True:
                    got = session.execute(
                        text("SELECT pg_try_advisory_xact_lock(:ns, :k)"), {"ns": cls.METER_LOCK_NAMESPACE, "k": int(user_id)}
                    ).scalar()
                    if got:
                        return True
                    if time.monotonic() >= deadline:
                        global METER_LOCK_TIMEOUTS
                        METER_LOCK_TIMEOUTS += 1
                        logger.warning("plan meter lock timeout, failing open: user_id=%s", user_id)
                        return False
                    time.sleep(0.05)
        except Exception as exc:
            logger.warning("plan meter lock skipped: error_type=%s", type(exc).__name__)
            return False

    def shadow_tracked_rec_cap(self, session: Session, trade) -> "ForwardCapDecision | None":
        """SHADOW: log what the tracked-rec cap would decide for a just-flushed trade. Refuses nothing, never raises
        (a failure returns None and must not touch trade creation). Only trades that count as active are checked."""
        try:
            if getattr(trade.status, "name", str(trade.status)) not in self.ACTIVE_TRACKED_STATUSES:
                return None
            self.lock_user_meters(session, trade.user_id)
            with session.begin_nested():
                decision = self.tracked_rec_decision(session, trade.user_id, is_admin=self.is_plan_admin(session, trade.user_id))
            if not decision.allowed:
                logger.warning("plan cap SHADOW would refuse tracked rec: user_id=%s used=%s limit=%s trade_id=%s",
                               trade.user_id, decision.used, decision.limit, trade.id)
            return decision
        except Exception as exc:
            logger.warning("tracked rec cap shadow check skipped: error_type=%s", type(exc).__name__)
            return None


@dataclass(frozen=True)
class ForwardCapDecision:
    allowed: bool
    used: int
    limit: int | None
    resets_at: datetime | None
    reason: str
