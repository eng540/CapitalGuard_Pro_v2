"""v4.1 M2 acceptance 'no double tracking of one instrument' (read as: no double subscription or evaluation; open [U] for the owner).
Two items on the same symbol and market (a WATCH and a personal one) go through the REAL index build from the database
(AlertService._build_triggers_index_inner over RecommendationRepository) and the REAL tick router. They share ONE index key
(one subscription), a tick reaches the evaluator once per key with each item present exactly once, and a Spot item on the
same symbol stays under its own key. The core evaluator is a stub (it records what it was handed); that is the declared limit."""
import asyncio
from decimal import Decimal

from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatusEnum
from tests.test_feed_provenance import _run_router, _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _item(s, analyst, kind, market):
    t = UserTrade(user_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("95"),
                  targets=[{"price": "105", "close_percent": 100.0}], status=UserTradeStatusEnum.WATCHLIST,
                  market=market, tracking_kind=kind)
    s.add(t)
    s.commit()
    return t.id


def _built(svc):
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    svc.repo = RecommendationRepository()
    assert asyncio.run(svc._build_triggers_index_inner(0)) is True


def test_two_items_on_one_symbol_and_market_share_one_key_each_present_once(registry):
    s = registry()
    analyst, _ = _analyst(s, 880950)
    a, b = _item(s, analyst, "WATCH", "Futures"), _item(s, analyst, None, "Futures")
    svc = _svc()
    _built(svc)
    assert set(svc.active_triggers) == {"BTCUSDT:Futures"}
    ids = [t["id"] for t in svc.active_triggers["BTCUSDT:Futures"] if t["item_type"] == "user_trade"]
    assert sorted(ids) == sorted([a, b])


def test_a_tick_evaluates_each_item_once_and_a_spot_item_keeps_its_own_key(registry):
    s = registry()
    analyst, _ = _analyst(s, 880951)
    a, b, c = (_item(s, analyst, "WATCH", "Futures"), _item(s, analyst, None, "Futures"), _item(s, analyst, "WATCH", "Spot"))
    svc = _svc()
    _built(svc)
    assert set(svc.active_triggers) == {"BTCUSDT:Futures", "BTCUSDT:Spot"}
    asyncio.run(_run_router(svc, [{"symbol": "BTCUSDT", "market": "Futures", "low": 99, "high": 101, "close": 100}]))
    seen = [t["id"] for call in svc.core_eval_calls for t in ([call[0]] if isinstance(call[0], dict) else call[0])
            if t.get("item_type") == "user_trade"]
    assert sorted(seen) == sorted([a, b]) and c not in seen          # each Futures item once, the Spot item not touched by a Futures tick


def test_a_spot_tick_reaches_only_the_spot_item_never_a_futures_item(registry):
    """The mirror of the Futures-tick case: a Spot pulse must not be evaluated against Futures items (a different price series)."""
    s = registry()
    analyst, _ = _analyst(s, 880952)
    a, b, c = (_item(s, analyst, "WATCH", "Futures"), _item(s, analyst, None, "Futures"), _item(s, analyst, "WATCH", "Spot"))
    svc = _svc()
    _built(svc)
    asyncio.run(_run_router(svc, [{"symbol": "BTCUSDT", "market": "Spot", "low": 99, "high": 101, "close": 100}], key="BTCUSDT:Spot"))
    seen = [t["id"] for call in svc.core_eval_calls for t in ([call[0]] if isinstance(call[0], dict) else call[0])
            if t.get("item_type") == "user_trade"]
    assert seen == [c] and a not in seen and b not in seen
