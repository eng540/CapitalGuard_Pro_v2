# tests/test_f50_trailing_unit_20261206.py
"""F-50: a stored trailing unit wins over the <=10 heuristic; without one, the heuristic is byte-identical.

Acceptance shape: trailing 5 as a percentage and trailing 5 as a price
distance give different stops. LONG, reference high 120: 5% -> SL 114,
absolute 5 -> SL 115. Removing the engine's unit read fails the first two
tests; legacy rows (None/'legacy_guess') keep the old interpretation.
"""
import asyncio
from decimal import Decimal

from capitalguard.application.strategy.engine import MoveSLAction, StrategyEngine
from capitalguard.domain.protection_policy import describe_trailing

D = Decimal


def _trigger(unit):
    return {
        "id": 950,
        "status": "ACTIVATED",
        "side": "LONG",
        "entry": D("100"),
        "stop_loss": D("95"),
        "profit_stop_active": True,
        "profit_stop_mode": "TRAILING",
        "profit_stop_trailing_value": D("5"),
        "profit_stop_trailing_unit": unit,
    }


def _new_sl(unit):
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate(_trigger(unit), {"high": "120", "low": "118", "close": "119", "ts": 1}))
    assert len(actions) == 1 and isinstance(actions[0], MoveSLAction)
    return D(str(actions[0].new_sl))


def test_stored_percentage_unit_interprets_5_as_percent():
    assert _new_sl("percentage") == D("114")  # 120 - 5% of 120


def test_stored_price_distance_unit_interprets_5_as_absolute():
    assert _new_sl("price_distance") == D("115")  # 120 - 5


def test_missing_or_legacy_unit_keeps_heuristic():
    assert _new_sl(None) == D("114")  # 5 <= 10 heuristic: percent
    assert _new_sl("legacy_guess") == D("114")


def test_describe_trailing_honors_unit():
    assert "%" in describe_trailing(D("5"), "LONG", unit="percentage")
    assert "price distance" in describe_trailing(D("5"), "LONG", unit="price_distance")
    assert "%" in describe_trailing(D("5"), "LONG", unit="legacy_guess")
    assert "%" in describe_trailing(D("5"), "LONG")


# ---- Review round: >10 percentage, end-to-end carry, one-object value+unit for tracked trades ----
import types
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.alert_service import AlertService
from capitalguard.infrastructure.db.models import Recommendation, User, UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository
import capitalguard.interfaces.telegram.management_handlers as mh
from tests.test_be_outcome_delivery import _wire  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


def _engine_sl(trigger, high="120"):
    engine = StrategyEngine(lifecycle_service=None)
    actions = asyncio.run(engine.evaluate(trigger, {"high": high, "low": "118", "close": "119", "ts": 1}))
    assert len(actions) == 1 and isinstance(actions[0], MoveSLAction)
    return D(str(actions[0].new_sl))


def test_percentage_above_ten_is_a_percent_not_a_distance():
    t = _trigger("percentage")
    t["profit_stop_trailing_value"] = D("12")
    assert _engine_sl(t) == D("105.6")  # 120 - 12% of 120; a distance reading would give 108
    t["profit_stop_trailing_unit"] = "price_distance"
    assert _engine_sl(t) == D("108")
    t["profit_stop_trailing_unit"] = None
    assert _engine_sl(t) == D("108")  # legacy heuristic: 12 > 10 is a distance


@pytest.mark.asyncio
async def test_typed_12_percent_reaches_both_trigger_builders_and_the_engine(registry, monkeypatch):
    s, rec, _shown = _wire(registry, monkeypatch, D("60300"))
    life = mh.get_service(None, "lifecycle_service", None)
    async def _noop(*a, **k):
        return None
    life.notify_reply = _noop
    sent = []

    async def reply_text(t, **k):
        sent.append(t)

    state = {"action": mh.ManagementAction.SET_TRAILING.value, "rec_id": rec.id, "chat_id": 1, "message_id": 2,
             "ts": __import__("time").time()}
    holder = {"state": state}
    sess = types.SimpleNamespace(get_input_state=lambda: holder["state"],
                                 set_input_state=lambda v: holder.__setitem__("state", v),
                                 clear_input_state=lambda: holder.__setitem__("state", None))
    monkeypatch.setattr(mh, "SessionContext", lambda c: sess)
    upd = types.SimpleNamespace(message=types.SimpleNamespace(text="12%", reply_text=reply_text))
    ctx = types.SimpleNamespace(user_data={}, bot=types.SimpleNamespace(username="b"))
    import inspect
    fn = inspect.unwrap(mh.PortfolioController.handle_text_input)
    await fn(upd, ctx, s, types.SimpleNamespace(id=1, telegram_user_id=7900))
    assert "❌ رقم غير صالح." not in sent
    # Staged only: storage untouched until the confirm button.
    s.expire_all()
    assert s.get(Recommendation, rec.id).profit_stop_trailing_value != D("12")
    from unittest.mock import AsyncMock
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    token = holder["state"]["edit_token"]
    q = types.SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
    await mh.PortfolioController.handle_edit_confirm(
        types.SimpleNamespace(callback_query=q), ctx, s,
        types.SimpleNamespace(id=1, telegram_user_id=7900),
        TypedCallback.parse(f"mgmt:confirm_edit:{rec.id}:{token}"))
    s.expire_all()
    row = s.get(Recommendation, rec.id)
    assert row.profit_stop_mode == "TRAILING" and row.profit_stop_trailing_value == D("12")
    assert row.profit_stop_trailing_unit == "percentage"

    # repository builder
    data = [d for d in RecommendationRepository().list_all_active_triggers_data(s) if d["id"] == rec.id][0]
    assert data["profit_stop_trailing_unit"] == "percentage"
    # alert_service builder
    svc = AlertService(MagicMock(), MagicMock(), RecommendationRepository(), MagicMock())
    built = svc.build_trigger_data_from_orm(row)
    assert built["profit_stop_trailing_unit"] == "percentage"
    # and the engine turns the carried dict into the percent stop
    for d in (data, built):
        d = dict(d, status="ACTIVATED", entry=D("100"), stop_loss=D("90"), profit_stop_active=True)
        acts = await StrategyEngine(lifecycle_service=None).evaluate(d, {"high": "120", "low": "118", "close": "119", "ts": 1})
        assert D(str(acts[0].new_sl)) == D("105.6")

    # a bare number stores the legacy marker, not an explicit unit
    holder["state"] = {"action": mh.ManagementAction.SET_TRAILING.value, "rec_id": rec.id,
                       "chat_id": 1, "message_id": 2, "ts": __import__("time").time()}
    upd.message.text = "12"
    await fn(upd, ctx, s, types.SimpleNamespace(id=1, telegram_user_id=7900))
    from unittest.mock import AsyncMock
    from capitalguard.interfaces.telegram.schemas import TypedCallback
    token = holder["state"]["edit_token"]
    q = types.SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock())
    await mh.PortfolioController.handle_edit_confirm(
        types.SimpleNamespace(callback_query=q), ctx, s,
        types.SimpleNamespace(id=1, telegram_user_id=7900),
        TypedCallback.parse(f"mgmt:confirm_edit:{rec.id}:{token}"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).profit_stop_trailing_unit == "legacy_guess"


def test_tracked_trade_takes_value_and_unit_from_the_same_source_recommendation():
    """The trade's own unit column is 'legacy_guess' (clone/backfill); the source rec says 12 percentage.
    Value comes from the rec, so the unit must too: taking the trade's unit read 12 as a 12-unit distance."""
    rec = Recommendation(asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                         targets=[{"price": "130", "close_percent": 100}], profit_stop_mode="TRAILING",
                         profit_stop_trailing_value=D("12"), profit_stop_trailing_unit="percentage", profit_stop_active=True)
    trade = UserTrade(asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                      targets=[{"price": "130", "close_percent": 100}], profit_stop_trailing_unit="legacy_guess",
                      profit_stop_trailing_value=D("12"))
    trade.id = 5
    trade.user = User(telegram_user_id=1)
    trade.source_recommendation = rec
    svc = AlertService(MagicMock(), MagicMock(), RecommendationRepository(), MagicMock())
    built = svc.build_trigger_data_from_orm(trade)
    assert built["profit_stop_trailing_value"] == D("12")
    assert built["profit_stop_trailing_unit"] == "percentage"
    built = dict(built, status="ACTIVATED")
    assert _engine_sl(built) == D("105.6")


@pytest.mark.asyncio
async def test_session_scope_fallback_forwards_unit_and_active_by_name(monkeypatch):
    """Positional forwarding once put `active` into the unit slot; the fallback must pass them by name."""
    import capitalguard.application.services.lifecycle_service as ls
    from capitalguard.application.services.lifecycle_service import LifecycleService
    seen = {}

    class _Scope:
        def __enter__(self):
            return "SESSION"

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(ls, "session_scope", lambda: _Scope())
    life = LifecycleService.__new__(LifecycleService)
    orig = LifecycleService.set_exit_strategy_async

    async def spy(self, rec_id, user_id, mode, price=None, trailing_value=None, active=True, session=None, trailing_unit=None):
        if session is None:
            return await orig(self, rec_id, user_id, mode, price, trailing_value, active, session, trailing_unit=trailing_unit)
        seen.update(active=active, session=session, trailing_unit=trailing_unit)
    monkeypatch.setattr(LifecycleService, "set_exit_strategy_async", spy)
    await life.set_exit_strategy_async(1, "u", "TRAILING", trailing_value=D("12"), trailing_unit="percentage", active=True)
    assert seen == {"active": True, "session": "SESSION", "trailing_unit": "percentage"}
