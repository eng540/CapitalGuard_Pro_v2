"""Real-PostgreSQL acceptance for selective legacy recovery.

Reviewer 20591: the settlement / plan-effect path mutates
Recommendation and its event ledger under get_for_update, so its
transaction semantics need a real PostgreSQL proof, forced into
the PG integration job (ci.yml step 1a, no-skip guard) -- not a
mocked session or SQLite.  Skipped only where no disposable
local cg_test* PostgreSQL is configured (Core job).
"""
import asyncio
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

URL = os.environ.get("CG_TEST_PG_URL", "")
from tests.test_pg_migrations_roundtrip import _parse, _is_local  # noqa: E402

DBNAME, _HOST = _parse(URL)
pytestmark = pytest.mark.skipif(
    not (URL.startswith("postgresql")
         and DBNAME.startswith("cg_test") and _is_local(_HOST)),
    reason="set CG_TEST_PG_URL to a local cg_test* PostgreSQL database",
)


@pytest.fixture(scope="module")
def engine():
    from capitalguard.infrastructure.db.models.base import Base
    import capitalguard.infrastructure.db.models  # noqa: F401

    eng = create_engine(URL, pool_size=10)
    with eng.connect() as conn:
        actual = str(conn.execute(text(
            "select system_identifier from pg_control_system()"
        )).scalar())
    expected = os.environ.get("CG_TEST_PG_CLUSTER_ID", "")
    if expected and actual != expected:
        eng.dispose()
        pytest.skip("CG_TEST_PG_CLUSTER_ID does not match the "
                    "disposable cluster (refusing to TRUNCATE)")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine):
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(text("TRUNCATE users CASCADE"))
    maker = sessionmaker(bind=engine, expire_on_commit=False)
    sessions = []

    class _TrackingFactory:
        def __call__(self, **kwargs):
            session = maker(**kwargs)
            sessions.append(session)
            return session

        @contextmanager
        def scope(self):
            session = self()
            try:
                yield session
            finally:
                session.rollback()
                session.close()

    yield _TrackingFactory()
    for session in sessions:
        try:
            session.rollback()
        except Exception:
            pass
        session.close()


def _plan_rec(factory, *, status="PENDING"):
    from capitalguard.domain.entry_plan import EntryPlan
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationEvent, RecommendationStatusEnum)
    from capitalguard.infrastructure.db.repository import (
        UserRepository)
    plan = EntryPlan.from_terms([{"price": "100", "weight": "100"}])
    with factory.scope() as session:
        user = UserRepository(session).find_or_create(
            telegram_id=990701, first_name="Selective PG")
        rec = Recommendation(
            analyst_id=user.id, asset="ETHUSDT", side="LONG",
            entry=Decimal(100), stop_loss=Decimal(80),
            market="Futures",
            targets=[{"price": "110", "close_percent": 100}],
            status=RecommendationStatusEnum[status],
            native_order_kind="PLAN",
            native_price_policy="ENGINE_PLAN",
            native_acceptance_revision="synthetic-accepted-plan",
            is_shadow=False,
            native_eligible_at=datetime.fromtimestamp(
                4_000, tz=timezone.utc),
            entry_plan_terms=plan.as_terms())
        session.add(rec)
        session.flush()
        session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type="CREATED_PENDING",
            event_data={}))
        rec_id = rec.id
        session.commit()
    return rec_id


def test_pg_plan_effect_staging_idempotent_under_row_lock(
        factory, monkeypatch):
    """Candle-proven plan STOP staged twice on real PG: one
    committed effect, exact retry idempotent, row CLOSED."""
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.application.services.lifecycle_service import (
        LifecycleService)
    from capitalguard.domain.entry_plan import EntryPlanEffect
    from capitalguard.domain.selective_recovery import (
        PeriodClass, PeriodVerdict)
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository)

    rec_id = _plan_rec(factory)
    lifecycle = LifecycleService.__new__(LifecycleService)
    lifecycle.repo = RecommendationRepository()
    # Fill the single leg through the existing ordered writer.
    with factory.scope() as session:
        assert lifecycle._stage_ordered_entry_plan_locked(
            session, lifecycle.repo.get_for_update(session, rec_id),
            "synthetic-accepted-plan",
            (EntryPlanEffect("venue-fill", 1, "FILL",
                             Decimal(100), leg=0),))
        session.commit()

    alert = object.__new__(alerts.AlertService)
    alert.lifecycle_service = lifecycle
    monkeypatch.setattr(alerts, "session_scope", factory.scope)
    period = PeriodVerdict(
        60_000, 120_000, PeriodClass.CANDLE_PROVEN,
        touched=("stop",), candle_fingerprint="pg-fingerprint",
        proven_price=Decimal(80), recommendation_id=str(rec_id))
    gap = SimpleNamespace(gap_id=7, symbol="ETHUSDT",
                          market="futures")
    assert alert._stage_selective_plan_period(gap, period) is True
    # Exact retry (a later interleaved point failed last run):
    # already in the ledger, no second effect, no refusal.
    assert alert._stage_selective_plan_period(gap, period) is True

    with factory.scope() as session:
        row = session.get(Recommendation, rec_id)
        assert row.status.value == "CLOSED"
        assert row.open_size_percent == 0
        effects = [
            (event.event_data or {}).get("plan_effect")
            for event in row.events]
        stop_effects = [e for e in effects
                        if isinstance(e, dict)
                        and e.get("kind") == "STOP"]
        assert len(stop_effects) == 1
        assert stop_effects[0]["id"].startswith(
            "selective-recovery:7:pg-fingerprint:stop:")
        finals = [e for e in row.events
                  if e.event_type == "FINAL_CLOSE"]
        assert len(finals) == 1


def test_pg_settlement_isolation_two_holds_same_symbol(
        factory, monkeypatch):
    """Closed-gap settlement on real PG settles only the hold
    contained in the gap window; the separate same-symbol hold
    keeps its protection (reviewer 20590/20591)."""
    import capitalguard.application.services.alert_service as alerts
    from capitalguard.infrastructure.db.models import (
        Recommendation, RecommendationStatusEnum)

    closed_id = _plan_rec(factory, status="CLOSED")
    active_id = _plan_rec(factory, status="ACTIVE")
    assert closed_id != active_id

    cleared, refreshed = [], []
    alert = object.__new__(alerts.AlertService)
    alert.active_triggers = {"ETHUSDT:Futures": [
        {"id": closed_id}, {"id": active_id}]}
    alert._bg_loop = SimpleNamespace(is_running=lambda: True)
    alert._evidence_gap_held = {
        ("ETHUSDT:Futures", "recommendation", closed_id): {
            "key": "ETHUSDT:Futures",
            "item_type": "recommendation", "id": closed_id,
            "window_start_ms": 1_000, "window_end_ms": 2_000},
        ("ETHUSDT:Futures", "recommendation", active_id): {
            "key": "ETHUSDT:Futures",
            "item_type": "recommendation", "id": active_id,
            "window_start_ms": 5_000, "window_end_ms": 6_000},
    }

    async def clear(records):
        cleared.extend(r["id"] for r in records)
        return len(records)

    alert._clear_holds = clear
    alert._refresh_card_face = refreshed.append
    alert._live_resync_proven = lambda *a: False
    monkeypatch.setattr(alerts, "session_scope", factory.scope)
    real_run = asyncio.run
    monkeypatch.setattr(
        alerts.asyncio, "run_coroutine_threadsafe",
        lambda coro, loop: SimpleNamespace(
            result=lambda timeout=None: real_run(coro)))

    alert._settle_selective_recovery_reports([{
        "status": "closed",
        "gap": {"symbol": "ETHUSDT", "market": "futures",
                "start_time_ms": 1_000,
                "end_time_ms_exclusive": 2_000}}])
    assert cleared == [closed_id]
    assert refreshed == [closed_id]
    with factory.scope() as session:
        assert session.get(
            Recommendation, active_id).status is \
            RecommendationStatusEnum.ACTIVE
