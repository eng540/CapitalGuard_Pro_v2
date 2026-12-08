"""M3 gate (b): WATCH to personal by its own command (never activate_pending), and a clearer message when a forward collides with
a live WATCH copy. The conversion changes the kind only; the status stays WATCHLIST."""
import asyncio
import types
from contextlib import nullcontext
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository
from tests.test_leverage_input_20261207 import _FWD_DATA, _forward_service  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


@pytest.fixture
def life():
    svc = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    svc.alert_service = MagicMock()
    svc._commit_and_dispatch = AsyncMock(side_effect=lambda session, obj, rebuild_alerts=True: session.commit())
    svc._notify_trade_event = AsyncMock()
    return svc


def _trade(db_session, tid, kind, status=UserTradeStatus.WATCHLIST):
    user = UserRepository(db_session).find_or_create(telegram_id=tid, first_name="W")
    user.is_active = True
    t = UserTrade(user_id=user.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110", "close_percent": 100.0}], status=status, tracking_kind=kind)
    db_session.add(t)
    db_session.commit()
    return t


def _convert(life, db_session, tid, trade_id):
    return asyncio.run(life.convert_watch_to_personal_async(str(tid), trade_id, db_session))


def test_a_live_watch_item_becomes_personal_and_stays_on_the_watchlist(db_session, life):
    t = _trade(db_session, 95001, "WATCH")
    out = _convert(life, db_session, 95001, t.id)
    db_session.expire_all()
    saved = db_session.query(UserTrade).filter(UserTrade.id == t.id).one()
    assert out.id == t.id and saved.tracking_kind == "PERSONAL" and saved.is_personal is True
    assert saved.status == UserTradeStatus.WATCHLIST and saved.activated_at is None       # not activated: that is the engine's job at entry
    ev = db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).all()
    assert [e.event_type for e in ev] == ["WATCH_CONVERTED"] and ev[0].event_data["from"] == "WATCH" and ev[0].event_data["to"] == "PERSONAL"
    life._commit_and_dispatch.assert_awaited_once()
    assert life._commit_and_dispatch.await_args.kwargs["rebuild_alerts"] is True      # the index must now carry the personal kind


def test_it_never_goes_through_activation(db_session, life):
    t = _trade(db_session, 95002, "WATCH")
    life.activate_pending_user_trade_async = AsyncMock()
    life.process_user_trade_activation_event = AsyncMock()
    _convert(life, db_session, 95002, t.id)
    life.activate_pending_user_trade_async.assert_not_awaited()
    life.process_user_trade_activation_event.assert_not_awaited()


@pytest.mark.parametrize("kind", [None, "PERSONAL"])
def test_converting_a_personal_item_is_a_noop(db_session, life, kind):
    t = _trade(db_session, 95010 + (kind == "PERSONAL"), kind)
    _convert(life, db_session, 95010 + (kind == "PERSONAL"), t.id)
    db_session.expire_all()
    assert db_session.query(UserTradeEvent).filter(UserTradeEvent.user_trade_id == t.id).count() == 0
    life._commit_and_dispatch.assert_not_awaited()


@pytest.mark.parametrize("n,status", [(1, UserTradeStatus.CANCELLED), (2, UserTradeStatus.ACTIVATED), (3, UserTradeStatus.CLOSED), (4, UserTradeStatus.PENDING_ACTIVATION)])
def test_only_a_live_watchlist_watch_item_converts(db_session, life, n, status):
    t = _trade(db_session, 95020 + n, "WATCH", status)
    with pytest.raises(ValueError, match="already ended"):
        _convert(life, db_session, 95020 + n, t.id)
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().tracking_kind == "WATCH"


def test_only_the_owner_can_convert_and_an_unknown_id_is_refused(db_session, life):
    t = _trade(db_session, 95030, "WATCH")
    _trade(db_session, 95031, None)
    with pytest.raises(ValueError, match="not found"):
        _convert(life, db_session, 95031, t.id)                 # another user's trade
    with pytest.raises(ValueError, match="not found"):
        _convert(life, db_session, 95030, 999999)
    with pytest.raises(ValueError, match="User not found"):
        _convert(life, db_session, 95999, t.id)
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().tracking_kind == "WATCH"


def test_a_converted_item_is_activated_by_the_engine_like_any_personal_one(db_session, life, monkeypatch):
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(db_session))
    life._notify_user_trade_update = AsyncMock()
    t = _trade(db_session, 95040, "WATCH")
    asyncio.run(life.process_user_trade_activation_event(t.id))      # still refused while WATCH
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().status == UserTradeStatus.WATCHLIST
    _convert(life, db_session, 95040, t.id)
    asyncio.run(life.process_user_trade_activation_event(t.id))
    db_session.expire_all()
    assert db_session.query(UserTrade).filter(UserTrade.id == t.id).one().status == UserTradeStatus.ACTIVATED


# --- the clearer duplicate message ---
def _dup_service(entity_id, entity_type="user_trade"):
    svc = _forward_service()
    svc.dedup_service.check_and_record.return_value = types.SimpleNamespace(
        duplicate=True, fingerprint="fp", ledger=types.SimpleNamespace(entity_type=entity_type, entity_id=entity_id))
    return svc


def _forward(svc, analyst, s):
    return asyncio.run(svc.create_trade_from_forwarding_async(
        user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA), original_text="fwd", db_session=s,
        status_to_set="WATCHLIST", original_published_at=None, channel_info=None))


def _prior(s, analyst, kind, status):
    t = UserTrade(user_id=analyst.id, asset="BTCUSDT", side="LONG", entry=D("60000"), stop_loss=D("59000"),
                  targets=[{"price": "62000", "close_percent": 100.0}], status=status, tracking_kind=kind)
    s.add(t)
    s.commit()
    return t


def test_a_collision_with_a_live_watch_copy_points_to_the_conversion(registry):
    s = registry()
    analyst, _ = _analyst(s, 880901)
    prior = _prior(s, analyst, "WATCH", UserTradeStatus.WATCHLIST)
    r = _forward(_dup_service(prior.id), analyst, s)
    assert r["duplicate"] is True and r["success"] is False and r["watch_trade_id"] == prior.id
    assert "watch item" in r["error"] and "Convert" in r["error"]
    assert s.query(UserTrade).count() == 1


@pytest.mark.parametrize("n,kind,status", [(1, None, UserTradeStatus.WATCHLIST), (2, "PERSONAL", UserTradeStatus.WATCHLIST),
                                           (3, "WATCH", UserTradeStatus.CANCELLED)])
def test_any_other_collision_keeps_the_generic_message(registry, n, kind, status):
    s = registry()
    analyst, _ = _analyst(s, 880910 + n)
    prior = _prior(s, analyst, kind, status)
    r = _forward(_dup_service(prior.id), analyst, s)
    assert r["duplicate"] is True and "watch_trade_id" not in r and r["error"].startswith("Duplicate signal already tracked")


def test_a_ledger_without_an_entity_or_of_another_type_keeps_the_generic_message(registry):
    s = registry()
    analyst, _ = _analyst(s, 880920)
    _prior(s, analyst, "WATCH", UserTradeStatus.WATCHLIST)
    for svc in (_dup_service(None), _dup_service(1, "recommendation")):
        r = _forward(svc, analyst, s)
        assert "watch_trade_id" not in r and r["error"].startswith("Duplicate signal already tracked")


def test_another_users_watch_row_is_never_pointed_to(registry):
    s = registry()
    analyst, _ = _analyst(s, 880930)
    other, _ = _analyst(s, 880931)
    prior = _prior(s, other, "WATCH", UserTradeStatus.WATCHLIST)
    r = _forward(_dup_service(prior.id), analyst, s)
    assert "watch_trade_id" not in r
