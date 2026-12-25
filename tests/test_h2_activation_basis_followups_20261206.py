"""H2 follow-ups (Waffar's review of #486): the recorded activation price is the result basis
everywhere: strategy engine break-even anchor and state seed, both trigger-data builders carry
entry_activation_price, the lifecycle partial-close PnL basis gets its missing test, and the
analyst comparison/discovery stats and risk exposure use the effective entry."""
import asyncio
import types
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from tests.test_reconcile_independent_session import registry  # noqa: F401


def _engine():
    from capitalguard.application.strategy.engine import StrategyEngine
    return StrategyEngine(lifecycle_service=None)


def test_break_even_moves_sl_to_activation_price_after_gap():
    eng = _engine()
    rec = {"id": 1, "status": "ACTIVE", "side": "LONG", "entry": D("100"),
           "entry_activation_price": D("103"), "stop_loss": D("95"),
           "profit_stop_mode": "BREAK_EVEN", "profit_stop_active": True,
           "break_even_after_profit_pct": D("1"), "break_even_buffer": D("0")}
    acts = asyncio.run(eng.evaluate(rec, {"high": "104.05", "low": "103.5", "close": "104", "ts": 1}))
    moves = [a for a in acts if hasattr(a, "new_sl")]
    assert moves and moves[0].new_sl == D("103")  # raw entry would move the SL to 100


def test_engine_state_seeds_highest_lowest_from_activation_price():
    eng = _engine()
    eng.initialize_state_for_recommendation({"id": 7, "entry": D("100"), "entry_activation_price": D("103")})
    assert eng._state[7].highest == D("103") and eng._state[7].lowest == D("103")
    eng.initialize_state_for_recommendation({"id": 8, "entry": D("100")})
    assert eng._state[8].highest == D("100")


def test_both_trigger_builders_carry_activation_price(registry, monkeypatch):
    from unittest.mock import MagicMock
    from capitalguard.application.services.alert_service import AlertService
    from capitalguard.infrastructure.db.models import Recommendation
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    from tests.test_be_outcome_delivery import _wire

    s, rec, _shown = _wire(registry, monkeypatch, D("60300"))
    row = s.get(Recommendation, rec.id)
    row.entry_activation_price = D("60350")
    s.flush()
    data = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["id"] == rec.id][0]
    assert data["entry_activation_price"] == D("60350")
    built = AlertService(MagicMock(), MagicMock(), RecommendationRepository(), MagicMock()).build_trigger_data_from_orm(row)
    assert built["entry_activation_price"] == D("60350")
    row.entry_activation_price = None
    s.flush()
    data2 = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["id"] == rec.id][0]
    assert data2["entry_activation_price"] is None


class _FakeRepo:
    def __init__(self, record):
        self.record = record

    def get_for_update(self, session, record_id):
        return self.record

    def get(self, session, record_id):
        return self.record

    def get_published_messages(self, session, record_id):
        return []

    def _to_entity(self, record):
        return record


class _FakeSession:
    def __init__(self):
        self.added = []

    def add(self, value):
        self.added.append(value)

    def commit(self):
        return None

    def refresh(self, value):
        return None


def test_partial_close_after_gap_activation_uses_activation_price():
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum

    record = SimpleNamespace(
        id=1, public_ref="REC-1", status=RecommendationStatusEnum.ACTIVE, analyst_id=1,
        open_size_percent=D("100"), entry=D("100"), entry_activation_price=D("103"), side="LONG", targets=[], events=[], native_kind=None, profit_stop_mode=None, stop_loss=D("95"), market="FUTURES")
    service = LifecycleService(_FakeRepo(record), SimpleNamespace())
    session = _FakeSession()

    async def no_tracked_trade_sync(*args, **kwargs):
        return None

    service._sync_tracked_trades_from_recommendation = no_tracked_trade_sync
    asyncio.run(service.partial_close_async(1, None, D("50"), D("101"), session, triggered_by="AUTO"))

    partial = [e for e in session.added if getattr(e, "event_type", None) == "PARTIAL"]
    assert len(partial) == 1
    # (101 - 103) / 103 = -1.94%; the raw entry 100 would show +1.0%
    assert partial[0].event_data["observed_return_pct"] == pytest.approx(-1.94, abs=0.01)


def test_analyst_stats_use_activation_price():
    from capitalguard.application.services.analyst_comparison_service import AnalystComparisonService
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService

    rec = SimpleNamespace(entry=D("100"), entry_activation_price=D("103"), exit_price=D("101"), side="LONG")
    assert float(AnalystComparisonService._pnl_pct(rec)) == pytest.approx(-1.94, abs=0.01)
    assert float(AnalystDiscoveryService._pnl_pct(rec)) == pytest.approx(-1.94, abs=0.01)
    plain = SimpleNamespace(entry=D("100"), entry_activation_price=None, exit_price=D("101"), side="LONG")
    assert float(AnalystComparisonService._pnl_pct(plain)) == pytest.approx(1.0)
    assert float(AnalystDiscoveryService._pnl_pct(plain)) == pytest.approx(1.0)


def test_analyst_discovery_risk_exposure_uses_activation_price():
    from capitalguard.application.services.analyst_discovery_service import AnalystDiscoveryService
    from capitalguard.domain.entities import RecommendationStatus

    rec = SimpleNamespace(status=RecommendationStatus.ACTIVE, is_shadow=False, asset="BTCUSDT",
                          entry=D("100"), entry_activation_price=D("103"), stop_loss=D("98"),
                          exit_price=None, side="LONG")
    stats = AnalystDiscoveryService()._stats([rec])
    # |103 - 98| / 103 = 4.85%; the raw entry 100 would give 2.0%
    assert float(stats["risk_exposure_pct"]) == pytest.approx(4.85, abs=0.01)
