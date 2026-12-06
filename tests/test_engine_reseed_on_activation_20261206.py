"""Engine state re-seed on the PENDING -> ACTIVATED transition (H2, Waffar backlog note a).

The engine state can be seeded while the recommendation is still PENDING (raw entry basis).
After activation the basis must be the recorded activation price, or highest/lowest are pinned
at the raw entry. The test drives the REAL activation sequence (process_activation_event),
not a direct initialize call (backlog note b)."""
import asyncio
from decimal import Decimal as D
from unittest.mock import MagicMock

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.strategy.engine import StrategyEngine
from capitalguard.infrastructure.db.models import Recommendation, RecommendationStatusEnum
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _wire():
    repo = RecommendationRepository()
    svc = AlertService(MagicMock(), MagicMock(), repo, StrategyEngine(MagicMock()))
    svc.schedule_rebuild_index = lambda: True
    life = LifecycleService(repo=repo, notifier=MagicMock(), outbox_service=MagicMock())
    life.alert_service = svc
    return svc, life


def _pending_rec(s, tg=992001):
    user = UserRepository(s).find_or_create(telegram_id=tg, first_name="R")
    rec = Recommendation(analyst_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"),
                         stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}],
                         status=RecommendationStatusEnum.PENDING, market="Futures")
    s.add(rec)
    s.commit()
    s.refresh(rec)
    return rec


def test_activation_reseeds_engine_state_to_activation_price(registry):
    s = registry()
    rec = _pending_rec(s)
    svc, life = _wire()
    # Seed as the trigger path does when the PENDING recommendation is published (raw entry basis).
    svc.strategy_engine.initialize_state_for_recommendation(svc.build_trigger_data_from_orm(rec))
    assert svc.strategy_engine._state[rec.id].highest == D("100")
    # Real activation sequence: STOP filled away from entry at 103.
    asyncio.run(life.process_activation_event(rec.id, activation_price=D("103")))
    state = svc.strategy_engine._state[rec.id]
    assert state.highest == D("103") and state.lowest == D("103")


def test_activation_without_gap_keeps_raw_entry_basis(registry):
    s = registry()
    rec = _pending_rec(s, tg=992002)
    svc, life = _wire()
    svc.strategy_engine.initialize_state_for_recommendation(svc.build_trigger_data_from_orm(rec))
    asyncio.run(life.process_activation_event(rec.id))
    # No gap: no activation price is recorded, so the basis stays the raw entry (fallback path).
    s.expire_all()
    from capitalguard.infrastructure.db.models import Recommendation as _R
    assert s.get(_R, rec.id).entry_activation_price is None
    state = svc.strategy_engine._state[rec.id]
    assert state.highest == D("100") and state.lowest == D("100")


def test_pending_seed_moves_to_activation_price_only_via_reseed(registry):
    """Before activation the PENDING seed stays on the raw entry basis; the re-seed, not tick
    convergence, is what moves the basis to the activation price."""
    s = registry()
    rec = _pending_rec(s, tg=992003)
    svc, life = _wire()
    svc.strategy_engine.initialize_state_for_recommendation(svc.build_trigger_data_from_orm(rec))
    asyncio.run(life.process_activation_event(rec.id, activation_price=D("105")))
    assert svc.strategy_engine._state[rec.id].initialized_at is not None
    assert svc.strategy_engine._state[rec.id].highest == D("105")


def test_reversed_before_entry_counts_market_reversals_not_voluntary_cancel():
    """Waffar backlog: INVALIDATED/REVERSED_BEFORE_ENTRY carry no PnL, so the health stat must
    count them over every closed recommendation, not only the ones with a PnL. PENDING_CANCELLED
    is a voluntary withdrawal, not a market reversal, and is deliberately excluded."""
    from types import SimpleNamespace as SN
    from datetime import datetime, timezone
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
    from capitalguard.domain.entities import RecommendationStatus

    ts = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ev = lambda kind: SN(event_type=kind, event_timestamp=ts)
    base = dict(status=RecommendationStatus.CLOSED, is_shadow=False, asset="BTCUSDT", side="LONG",
                entry=D("100"), entry_activation_price=None, stop_loss=D("90"),
                closed_at=ts, created_at=ts)
    cancelled = SN(**base, id=1, activated_at=None, exit_price=None, events=[ev("PENDING_CANCELLED")])
    invalidated = SN(**base, id=2, activated_at=None, exit_price=None, events=[ev("INVALIDATED")])
    normal = SN(**base, id=3, exit_price=D("110"), activated_at=ts, events=[ev("ACTIVATED")])
    stats = AnalystDiscoveryService()._stats([cancelled, invalidated, normal])
    assert stats["signal_health"]["reversed_before_entry_count"] == 1


def test_reseed_failure_is_swallowed_but_logged_and_activation_completes(registry, caplog):
    """If the re-seed raises, activation must still complete (status ACTIVE, ACTIVATED event)
    and the failure must be logged, never silent."""
    import logging
    s = registry()
    rec = _pending_rec(s, tg=992004)
    svc, life = _wire()

    def _boom(_rec):
        raise RuntimeError("reseed boom")

    svc.build_trigger_data_from_orm = _boom
    with caplog.at_level(logging.ERROR):
        asyncio.run(life.process_activation_event(rec.id, activation_price=D("103")))
    s.expire_all()
    from capitalguard.infrastructure.db.models import Recommendation as _R
    refreshed = s.get(_R, rec.id)
    assert refreshed.status == RecommendationStatusEnum.ACTIVE
    assert refreshed.entry_activation_price == D("103")
    assert any(e.event_type == "ACTIVATED" for e in refreshed.events)
    assert any("reseed_engine_state_for_recommendation failed" in r.getMessage() for r in caplog.records)
