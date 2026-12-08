"""A NULL market is Futures for every index key (the stream subscribes it as Futures; 'SYMBOL:None' never matched a tick)."""
import asyncio
from decimal import Decimal as D

import pytest
import sqlalchemy as sa

import capitalguard.application.services  # noqa: F401
from capitalguard.application.services import alert_service as als
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.repository import RecommendationRepository
from tests.test_instrument_identity_20261208 import _svc
from tests.test_f75_rebuild_parity_20261206 import _user
from tests.test_reconcile_independent_session import registry  # noqa: F401


def test_incremental_add_of_explicit_none_market_joins_the_futures_key():
    s = _svc()
    asyncio.run(s.add_trigger_data({"id": 1, "item_type": "recommendation", "asset": "BTCUSDT", "market": None}))
    asyncio.run(s.add_trigger_data({"id": 2, "item_type": "recommendation", "asset": "BTCUSDT", "market": "Futures"}))
    assert list(s.active_triggers) == ["BTCUSDT:Futures"] and len(s.active_triggers["BTCUSDT:Futures"]) == 2


def test_full_rebuild_keys_a_null_market_recommendation_as_futures(registry):
    db = registry(); u = _user(db)
    r = Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                       targets=[{"price": "120", "close_percent": 100.0}], market=None)
    db.add(r); db.commit()
    db.execute(sa.text("UPDATE recommendations SET market = NULL WHERE id = :i"), {"i": r.id}); db.commit(); db.expire_all()
    assert db.execute(sa.text("SELECT market FROM recommendations WHERE id = :i"), {"i": r.id}).scalar() is None
    got = [d for d in RecommendationRepository().list_all_active_triggers_data(db) if d["item_type"] == "recommendation" and d["id"] == r.id]
    assert got and got[0]["market"] == "Futures"


def test_mutation_keys_for_none_market_equal_the_index_key():
    s = _svc(); s._mutated_keys = set()
    s._mark_mutated({"asset": "btcusdt", "market": None})
    assert s._mutated_keys == {"BTCUSDT:Futures"}
    bag = set(); tok = als._TICK_COMMITS.set(bag)
    try:
        s.note_committed_mutation("btcusdt", None)
    finally:
        als._TICK_COMMITS.reset(tok)
    assert bag == {"BTCUSDT:Futures"}


def test_unknown_market_still_stays_unmatched_and_spot_stays_spot():
    s = _svc()
    for i, m in enumerate(["Margin", "spot"]):
        asyncio.run(s.add_trigger_data({"id": i, "item_type": "recommendation", "asset": "BTCUSDT", "market": m}))
    assert sorted(s.active_triggers) == ["BTCUSDT:Margin", "BTCUSDT:Spot"]


def test_full_index_build_places_a_null_market_item_under_futures():
    s = _svc(); s._triggers_lock = None; s._mutated_keys = set()
    captured = {}
    s.repo = type("R", (), {"list_all_active_triggers_data": staticmethod(lambda session: [{"id": 7, "item_type": "recommendation", "asset": "BTCUSDT", "market": None}])})()
    s._apply_new_index = lambda idx, seq0, preserve: captured.update(idx)
    from unittest.mock import patch
    with patch.object(als, "session_scope"):
        asyncio.run(s._build_triggers_index_inner(0))
    assert list(captured) == ["BTCUSDT:Futures"]


def test_orm_builder_of_a_null_market_recommendation_says_futures(registry):
    db = registry(); u = _user(db)
    r = Recommendation(analyst_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                       targets=[{"price": "120", "close_percent": 100.0}], market="Futures")
    db.add(r); db.commit()
    r.market = None  # in memory: the builder reads the attribute, no DB round trip
    out = als.AlertService.__new__(als.AlertService).build_trigger_data_from_orm(r)
    assert out and out["market"] == "Futures"
