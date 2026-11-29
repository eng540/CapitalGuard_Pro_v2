"""F-76 on real PostgreSQL: a trade cancelled through the real service is reloaded as an ORM row and mapped/rendered.
Synthetic TEST* asset, fake Telegram, disposable cg_test* database."""
import asyncio

import pytest

from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_pg_trade_scenarios import _Harness, _cmd, _ref, TG


@pytest.fixture
def h(factory, monkeypatch):
    return _Harness(factory, monkeypatch)


def _service():
    from capitalguard.application.services.trade_service import TradeService
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    svc = object.__new__(TradeService)
    svc.repo = RecommendationRepository()
    return svc


def test_cancelled_row_reloaded_from_pg_maps_to_closed_with_display_status_and_renders_without_pnl(h):
    t = h.seed(asset="TESTF76USDT", ref=_ref(76), status="PENDING_ACTIVATION")
    _cmd(h, lambda s: h.life.cancel_pending_user_trade_async(TG, t, s))
    assert h.state(t)["status"] == "CANCELLED"
    s = h.factory()
    try:
        svc = _service()
        entity = svc.get_position_details_for_user(s, TG, "trade", t)
        assert entity is not None
        assert entity.status.value == "CLOSED"
        assert getattr(entity, "display_status", None) == "CANCELLED"
        from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard

        text = _build_status_dashboard(entity)
        assert "CANCELLED" in text
        assert "PnL" not in text and "Exit" not in text and "Result" not in text
    finally:
        s.close()


def test_closed_row_reloaded_from_pg_has_no_display_status(h):
    t = h.seed(asset="TESTF76BUSDT", ref=_ref(77), status="ACTIVATED")
    h.tick("TESTF76BUSDT", 85, 95)
    assert h.state(t)["status"] == "CLOSED"
    s = h.factory()
    try:
        entity = _service().get_position_details_for_user(s, TG, "trade", t)
        assert entity is not None and entity.status.value == "CLOSED"
        assert getattr(entity, "display_status", None) in (None, "")
    finally:
        s.close()
