"""A user trade's position entity carries its stored market, and the card's live price comes from that venue."""
import asyncio
from decimal import Decimal

import pytest

import capitalguard.application.services  # noqa: F401
from capitalguard.application.services import price_service as ps_mod
from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_market_confirm_20261208 import _row
from tests.test_reconcile_independent_session import registry  # noqa: F401
from tests.test_breakeven_price_guard import _real_ps


@pytest.mark.parametrize("n,stored,expected", [(1, "Spot", "Spot"), (2, "Futures", "Futures"), (3, None, "Futures")])
def test_entity_market_is_the_stored_market_and_null_is_futures(registry, n, stored, expected):
    s = registry(); t = _row(s, 883000 + n)
    s.query(UserTrade).filter_by(id=t.id).update({"market": stored}); s.commit(); s.expire_all()
    ent = RecommendationRepository._to_entity_from_user_trade(s.get(UserTrade, t.id))
    assert ent.market == expected


@pytest.mark.parametrize("n,stored,spot_flag", [(1, "Spot", True), (2, "Futures", False)])
def test_card_price_is_fetched_on_the_entitys_venue(registry, monkeypatch, n, stored, spot_flag):
    s = registry(); t = _row(s, 883010 + n)
    s.query(UserTrade).filter_by(id=t.id).update({"market": stored}); s.commit(); s.expire_all()
    ent = RecommendationRepository._to_entity_from_user_trade(s.get(UserTrade, t.id))
    seen = []

    async def fake(symbol, spot, **kw):
        seen.append(spot)
        return 100.0

    monkeypatch.setattr(ps_mod.BinancePricing, "get_price", staticmethod(fake))
    ps = _real_ps()

    async def noop(*a, **k):
        return None
    ps._write_back_cache = noop
    assert asyncio.run(ps.get_cached_price(ent.asset.value, ent.market, force_refresh=True)) == 100.0
    assert seen == [spot_flag]
