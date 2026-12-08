"""M2 one-tap market confirm button: keyboard, routing, handler (owner, flip, index refresh for both keys), card wiring."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import capitalguard.application.services  # noqa: F401
import capitalguard.interfaces.telegram.management_handlers as mh
from capitalguard.infrastructure.db.models import UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram.keyboards import build_user_trade_control_keyboard
from tests.test_market_confirm_20261208 import _row, _fresh
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _cbs(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def test_keyboard_offers_both_markets_only_when_assumed():
    kb = build_user_trade_control_keyboard(7, "WATCHLIST", True)
    assert "pos:mkt:F:7" in _cbs(kb) and "pos:mkt:S:7" in _cbs(kb)
    assert all(len(c.encode()) <= 64 for c in _cbs(kb))
    for flag in (False, None):
        assert not [c for c in _cbs(build_user_trade_control_keyboard(7, "WATCHLIST", flag)) if ":mkt:" in c]
    assert "pos:mkt:S:7" in _cbs(build_user_trade_control_keyboard(7, "ACTIVATED", True))


def _update(data):
    q = SimpleNamespace(data=data, answer=AsyncMock(), message=SimpleNamespace(chat_id=1, message_id=2))
    return SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=123), message=None)


def test_router_sends_mkt_to_the_confirm_handler_not_the_card():
    with patch.object(mh.PortfolioController, "confirm_market", new=AsyncMock()) as c, \
         patch.object(mh.PortfolioController, "show_position", new=AsyncMock()) as show:
        asyncio.run(mh.ActionRouter.dispatch(_update("pos:mkt:S:7"), MagicMock(), MagicMock(), SimpleNamespace(user_type=None, id=1, telegram_user_id=1)))
    c.assert_awaited_once(); show.assert_not_called()


def _ctx():
    alerts = MagicMock()
    return SimpleNamespace(bot_data={"services": {"alert_service": alerts}}), alerts


def _press(s, t, user_id, data):
    ctx, alerts = _ctx()
    u = _update(data)
    with patch.object(mh.PortfolioController, "show_position", new=AsyncMock()) as show:
        asyncio.run(mh.PortfolioController.confirm_market(u, ctx, s, SimpleNamespace(id=user_id), mh.TypedCallback.parse(data)))
    return u, alerts, show


def test_flip_commits_refreshes_both_index_keys_and_redraws_the_card(registry):
    s = registry(); t = _row(s, 882001)
    u, alerts, show = _press(s, t, t.user_id, f"pos:mkt:S:{t.id}")
    t = _fresh(s, t)
    assert (t.market, t.market_assumed, t.arrival_price) == ("Spot", False, None)
    assert [c.args for c in alerts.note_committed_mutation.call_args_list] == [("BTCUSDT", "Futures"), ("BTCUSDT", "Spot")]
    alerts.schedule_rebuild_index.assert_called_once(); show.assert_awaited_once()
    keyed = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["item_type"] == "user_trade" and d["id"] == t.id]
    assert keyed and f"{keyed[0]['asset'].upper()}:{keyed[0]['market']}" == "BTCUSDT:Spot"


def test_index_is_refreshed_only_after_the_commit(registry):
    s = registry(); t = _row(s, 882003)
    order = []
    real = s.commit
    s.commit = lambda: (order.append("commit"), real())[1]
    ctx, alerts = _ctx()
    alerts.note_committed_mutation.side_effect = lambda *a: order.append("note")
    alerts.schedule_rebuild_index.side_effect = lambda: order.append("rebuild")
    with patch.object(mh.PortfolioController, "show_position", new=AsyncMock()):
        asyncio.run(mh.PortfolioController.confirm_market(_update(f"pos:mkt:S:{t.id}"), ctx, s, SimpleNamespace(id=t.user_id), mh.TypedCallback.parse(f"pos:mkt:S:{t.id}")))
    assert order == ["commit", "note", "note", "rebuild"]


def test_same_market_confirm_does_not_touch_the_index(registry):
    s = registry(); t = _row(s, 882002)
    _, alerts, show = _press(s, t, t.user_id, f"pos:mkt:F:{t.id}")
    t = _fresh(s, t)
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", False, Decimal("100"))
    alerts.note_committed_mutation.assert_not_called(); alerts.schedule_rebuild_index.assert_not_called(); show.assert_awaited_once()


@pytest.mark.parametrize("n,data_fmt,who", [(1, "pos:mkt:S:{id}", "other"), (2, "pos:mkt:X:{id}", "owner"), (3, "pos:mkt:S:999999", "owner"), (4, "pos:mkt:S", "owner")])
def test_other_users_trade_or_bad_input_changes_nothing(registry, n, data_fmt, who):
    s = registry(); t = _row(s, 882010 + n)
    uid = t.user_id + 999 if who == "other" else t.user_id
    u, alerts, show = _press(s, t, uid, data_fmt.format(id=t.id))
    t = _fresh(s, t)
    assert (t.market, t.market_assumed, t.arrival_price) == ("Futures", True, Decimal("100"))
    alerts.note_committed_mutation.assert_not_called(); show.assert_not_called(); u.callback_query.answer.assert_awaited_once()


def test_card_passes_the_stored_assumed_flag_to_the_keyboard():
    pos = SimpleNamespace(asset=SimpleNamespace(value="BTCUSDT"), market="Futures", unified_status="WATCHLIST", is_user_trade=True,
                          orm_status_value="WATCHLIST", market_assumed=True)
    trade_svc = MagicMock(); trade_svc.get_position_details_for_user.return_value = pos
    price = MagicMock(); price.get_cached_price = AsyncMock(return_value=None)
    svcs = {"trade_service": trade_svc, "price_service": price}
    ctx = SimpleNamespace(bot=SimpleNamespace(username="b"), bot_data={})
    u = _update("pos:sh:trade:7")
    with patch.object(mh, "get_service", side_effect=lambda c, n, t: svcs[n]), patch.object(mh, "build_trade_card_text", new=AsyncMock(return_value="x")), \
         patch.object(mh, "safe_edit_message", new=AsyncMock()) as edit:
        asyncio.run(mh.PortfolioController.show_position(u, ctx, MagicMock(), SimpleNamespace(telegram_user_id=1), mh.TypedCallback.parse("pos:sh:trade:7")))
    assert "pos:mkt:S:7" in _cbs(edit.await_args.args[4])
    pos.market_assumed = None
    with patch.object(mh, "get_service", side_effect=lambda c, n, t: svcs[n]), patch.object(mh, "build_trade_card_text", new=AsyncMock(return_value="x")), \
         patch.object(mh, "safe_edit_message", new=AsyncMock()) as edit:
        asyncio.run(mh.PortfolioController.show_position(u, ctx, MagicMock(), SimpleNamespace(telegram_user_id=1), mh.TypedCallback.parse("pos:sh:trade:7")))
    assert not [c for c in _cbs(edit.await_args.args[4]) if ":mkt:" in c]


def test_the_position_entity_carries_market_assumed(registry):
    s = registry(); t = _row(s, 882020)
    ent = RecommendationRepository._to_entity_from_user_trade(t)
    assert ent is not None and ent.market_assumed is True
    s.query(UserTrade).filter_by(id=t.id).update({"market_assumed": False}); s.commit(); s.expire_all()
    assert RecommendationRepository._to_entity_from_user_trade(s.get(UserTrade, t.id)).market_assumed is False
