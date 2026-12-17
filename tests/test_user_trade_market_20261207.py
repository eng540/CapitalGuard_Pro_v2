"""M2a (Smart Forwarding): user_trades.market. A forwarded or tracked item keeps the market it was read as, and the
price engine keys it on that market. Before this, both trigger builders hardcoded 'Futures' for every user trade, so a
Spot item would have been measured against Futures prices. NULL (every legacy row) still means Futures."""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.application.services.creation_service import _stored_market
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository,
    user_trade_close_fill_ok,
    user_trade_market,
)
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import PAYLOAD, _service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


def test_column_is_nullable_string_without_default():
    col = UserTrade.__table__.c["market"]
    assert col.nullable is True and col.default is None and col.server_default is None


@pytest.mark.parametrize("value,expected", [
    ("Spot", "Spot"), ("SPOT", "Spot"), ("spot", "Spot"), ("Futures", "Futures"), ("future", "Futures"),
    (None, None), ("", None), ("Margin", None), ("perp-dex", None),
])
def test_stored_market_is_canonical_or_null_never_guessed(value, expected):
    assert _stored_market(value) == expected


@pytest.mark.parametrize("n,market,stored,assumed", [(1, "Spot", "Spot", False), (2, "Futures", "Futures", False),
                                                     (3, None, "Futures", True), (4, "Margin", "Futures", True)])
def test_forward_creation_stores_the_market(registry, n, market, stored, assumed):
    s = registry()
    analyst, _ = _analyst(s, 880300 + n)
    data = dict(_FWD_DATA) if market is None else dict(_FWD_DATA, market=market)

    async def go():
        return await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=data, original_text="fwd", db_session=s,
            status_to_set="WATCHLIST", original_published_at=None, channel_info=None)

    assert asyncio.run(go()).get("success") is True
    row = s.query(UserTrade).one()
    assert row.market == stored
    assert row.market_assumed is assumed  # M2b: an unstated or unrecognised market is Futures pre-filled AND marked assumed


def _trade(market):
    return SimpleNamespace(market=market, source_recommendation=None, source_recommendation_id=None, source_type="FORWARD")


def _tracked(stored, src_market):
    src = None if src_market == "__no_src__" else SimpleNamespace(market=src_market)
    return SimpleNamespace(market=stored, source_recommendation=src,
                           source_recommendation_id=(1 if src is not None else None), source_type="TRACKED_RECOMMENDATION")


def test_tracked_trade_reads_the_source_market_not_the_stored_key():
    # owner decision: an old row keyed Futures whose source recommendation is Spot is read as Spot, no row edits
    assert user_trade_market(_tracked("Futures", "Spot")) == "Spot"
    assert user_trade_market(_tracked("Spot", "Futures")) == "Futures"
    assert user_trade_market(_tracked("Futures", "Futures")) == "Futures"


def test_tracked_trade_falls_back_when_the_source_market_is_missing():
    assert user_trade_market(_tracked("Spot", None)) == "Spot"      # source NULL: stored wins
    assert user_trade_market(_tracked(None, None)) == "Futures"     # both NULL: legacy Futures
    assert user_trade_market(_tracked("", "")) == "Futures"         # both empty: legacy Futures
    assert user_trade_market(_tracked("Futures", None)) == "Futures"


def test_close_fill_ok_with_a_spot_source_regardless_of_the_stored_key():
    assert user_trade_close_fill_ok(_tracked("Futures", "Spot")) is False
    assert user_trade_close_fill_ok(_tracked("Spot", "Futures")) is True
    assert user_trade_close_fill_ok(_tracked("Futures", "Futures")) is True
    assert user_trade_close_fill_ok(_tracked("Futures", None)) is False


def test_user_trade_market_defaults_a_legacy_row_to_futures():
    assert user_trade_market(_trade(None)) == "Futures"
    assert user_trade_market(_trade("")) == "Futures"
    assert user_trade_market(_trade("Futures")) == "Futures"
    assert user_trade_market(_trade("spot")) == "Spot"


def test_a_spot_item_never_gets_the_futures_close_fill():
    assert user_trade_close_fill_ok(_trade(None)) is True      # legacy behaviour unchanged
    assert user_trade_close_fill_ok(_trade("Futures")) is True
    assert user_trade_close_fill_ok(_trade("Spot")) is False


def _persisted(registry, market, tid):
    s = registry()
    analyst, _ = _analyst(s, tid)
    t = UserTrade(user_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "105", "close_percent": 100.0}], status=UserTradeStatusEnum.WATCHLIST, market=market)
    s.add(t)
    s.commit()
    return s, t


@pytest.mark.parametrize("n,market,key_market", [(1, None, "Futures"), (2, "Futures", "Futures"), (3, "Spot", "Spot")])
def test_both_trigger_builders_key_a_user_trade_on_its_market(registry, n, market, key_market):
    s, t = _persisted(registry, market, 880400 + n)
    full = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["item_type"] == "user_trade" and d["id"] == t.id]
    assert full and full[0]["market"] == key_market
    inc = AlertService.__new__(AlertService).build_trigger_data_from_orm(t)
    assert inc and inc["market"] == key_market


def test_migration_is_one_nullable_column_chained_to_the_single_head():
    root = Path("alembic/versions")
    text = (root / "20261207c_add_user_trade_market.py").read_text()
    assert 'down_revision = "20261207b_add_tracking_kind"' in text
    assert text.count("add_column(") == 1 and "nullable=True" in text
    assert "server_default" not in text and "execute(" not in text
    kids = [p for p in root.glob("*.py") if 'down_revision = "20261207b_add_tracking_kind"' in p.read_text()]
    assert len(kids) == 1, "no second head"


@pytest.mark.parametrize("n,rec_market,stored", [(1, "Futures", "Futures"), (2, "Spot", "Spot")])
def test_tracked_trade_inherits_the_source_market(registry, monkeypatch, n, rec_market, stored):
    from capitalguard.infrastructure.db.models import Recommendation
    s = registry()
    svc, _ = _service(monkeypatch)
    svc.alert_service.build_trigger_data_from_orm = lambda rec: {"asset": rec.asset, "id": rec.id}
    analyst, _ch = _analyst(s, 880500 + n)
    asyncio.run(persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **dict(PAYLOAD, market=rec_market)))
    rec = s.query(Recommendation).one()
    out = asyncio.run(svc.create_trade_from_recommendation(str(analyst.telegram_user_id), rec.id, s))
    assert out.get("success") or out.get("trade_id")
    assert s.query(UserTrade).one().market == stored


@pytest.mark.parametrize("n,market,key_market", [(1, None, "Futures"), (2, "Futures", "Futures"), (3, "Spot", "Spot")])
def test_commit_safety_net_key_equals_the_worker_index_key(registry, n, market, key_market):
    """_commit_and_dispatch records the committed symbol key; the worker looks it up by the index key. They must be the
    same string for a NULL (legacy), Futures and Spot user trade (a NULL row once became 'SYM:None' and the net missed)."""
    from capitalguard.application.services import alert_service as als
    from capitalguard.application.services.lifecycle_service import LifecycleService
    s, t = _persisted(registry, market, 880500 + n)
    index_key = None
    for d in RecommendationRepository().list_all_active_triggers_data(s):
        if d["item_type"] == "user_trade" and d["id"] == t.id:
            index_key = f"{str(d['asset']).upper()}:{d['market']}"
    assert index_key == f"BTCUSDT:{key_market}"
    bag = set()
    token = als._TICK_COMMITS.set(bag)
    try:
        svc = LifecycleService.__new__(LifecycleService)
        svc.alert_service = AlertService.__new__(AlertService)
        svc.alert_service.schedule_rebuild_index = lambda *a, **k: None
        try:
            asyncio.run(svc._commit_and_dispatch(s, t, rebuild_alerts=False))
        except Exception:
            pass
    finally:
        als._TICK_COMMITS.reset(token)
    assert bag == {index_key}


def test_a_caller_marked_assumed_market_stays_assumed_even_with_a_value(registry):
    s = registry()
    analyst, _ = _analyst(s, 880601)

    async def go():
        return await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, market="Futures", market_source="ASSUMED"),
            original_text="fwd", db_session=s, status_to_set="WATCHLIST", original_published_at=None, channel_info=None)

    assert asyncio.run(go()).get("success") is True
    row = s.query(UserTrade).one()
    assert (row.market, row.market_assumed) == ("Futures", True)


@pytest.mark.parametrize("raw_market,expected", [("Spot", "Spot"), ("SPOT", "Spot"), ("futures", "Futures"), (None, None), ("", None), ("Margin", None)])
def test_review_hydration_keeps_the_market_the_ai_read(raw_market, expected):
    """Before M2b the review path dropped the AI's market, so a Spot post was stored as a Futures one."""
    from capitalguard.interfaces.telegram.forward_parsing_handler import _hydrate_review_data, _serialize_data_for_db
    raw = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95", "targets": [{"price": "105", "close_percent": 100}]}
    if raw_market is not None:
        raw["market"] = raw_market
    out = _hydrate_review_data(raw)
    assert out.get("market") == expected
    assert ("market" in out) is (expected is not None)  # absent = not stated, never a made-up value
    assert _serialize_data_for_db(out)["market"] == expected  # None stays None: no literal "Futures" for an unstated market
    again = _hydrate_review_data(_serialize_data_for_db(out))  # session recovery reads result_data back
    assert again.get("market") == expected and ("market" in again) is (expected is not None)


@pytest.mark.parametrize("n,raw_market,stored,assumed", [(1, None, "Futures", True), (2, "Spot", "Spot", False), (3, "Futures", "Futures", False)])
def test_recovered_session_keeps_assumed_through_serialize_and_creation(registry, n, raw_market, stored, assumed):
    """hydrate -> serialize (attempt.result_data) -> hydrate (recovery) -> create: an unstated market must still be assumed."""
    from capitalguard.interfaces.telegram.forward_parsing_handler import _hydrate_review_data, _serialize_data_for_db
    s = registry()
    analyst, _ = _analyst(s, 880700 + n)
    raw = {"asset": "BTCUSDT", "side": "LONG", "entry": "60000", "stop_loss": "59000", "targets": [{"price": "62000", "close_percent": 100}]}
    if raw_market:
        raw["market"] = raw_market
    recovered = _hydrate_review_data(_serialize_data_for_db(_hydrate_review_data(raw)))

    async def go():
        return await _forward_service().create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=recovered, original_text="fwd", db_session=s,
            status_to_set="WATCHLIST", original_published_at=None, channel_info=None)

    assert asyncio.run(go()).get("success") is True
    row = s.query(UserTrade).one()
    assert (row.market, row.market_assumed) == (stored, assumed)


def test_continuum_handoff_marks_a_missing_signal_market_assumed():
    from capitalguard.application.services.web_command_service import WebCommandService
    sig = lambda m: SimpleNamespace(asset="BTCUSDT", side="LONG", market=m, entry=1, stop_loss=1, targets=[])
    stated = WebCommandService._continuum_trade_data(sig("Spot"), {})
    assumed = WebCommandService._continuum_trade_data(sig(None), {})
    assert stated["market"] == "Spot" and "market_source" not in stated
    assert assumed["market"] == "Futures" and assumed["market_source"] == "ASSUMED"


def test_market_assumed_migration_is_one_nullable_boolean_on_the_head():
    root = Path("alembic/versions")
    text = (root / "20261208a_add_user_trade_market_assumed.py").read_text()
    assert 'down_revision = "20261207c_add_user_trade_market"' in text
    assert text.count("add_column(") == 1 and "sa.Boolean()" in text and "nullable=True" in text
    assert "server_default" not in text and "execute(" not in text
    kids = [p for p in root.glob("*.py") if 'down_revision = "20261207c_add_user_trade_market"' in p.read_text()]
    assert len(kids) == 1
    assert UserTrade.__table__.c["market_assumed"].nullable is True
