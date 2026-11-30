"""Ownership guard on the lifecycle edit services (same rule close/partial_close already apply).
Owned positive, foreign negative (no mutation), role/None cases. No shared-edit policy exists in the sources read:
docs/engineering-takeover/13-Critical-Findings.md notes the normal UI only reaches the caller's own recs."""
import types
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
from tests.test_reconcile_independent_session import _make_rec, registry  # noqa: F401
import capitalguard.application.services.lifecycle_service as ls
from tests.test_be_outcome_delivery import _wire, _Query, _Bot, _state
import capitalguard.interfaces.telegram.management_handlers as mh
from capitalguard.interfaces.telegram.schemas import TypedCallback

pytestmark = pytest.mark.asyncio
OWNER, FOREIGN = 7911, 7912
WIRED_OWNER = 7900  # owner created by the shared _wire() fixture


def _life(monkeypatch):
    life = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())

    async def noop(*a, **k):
        return None
    life.notify_reply = noop
    life._commit_and_dispatch = lambda s, rec, **k: _commit(s)
    return life


async def _commit(s):
    s.flush()


def _setup(registry):
    s = registry()
    rec = _make_rec(s, OWNER)
    from capitalguard.infrastructure.db.repository import UserRepository
    UserRepository(s).find_or_create(telegram_id=FOREIGN, first_name="B")
    s.commit()
    return s, rec


def _snap(s, rec_id):
    s.expire_all()
    r = s.get(Recommendation, rec_id)
    return (r.notes, r.stop_loss, r.entry, str(r.targets), r.status, s.query(RecommendationEvent).filter_by(recommendation_id=rec_id).count())


CALLS = {
    "sl": lambda life, rid, uid, s: life.update_sl_for_user_async(rid, uid, Decimal("59000"), s),
    "targets": lambda life, rid, uid, s: life.update_targets_for_user_async(rid, uid, [{"price": "61000", "close_percent": 100}], s),
    "notes": lambda life, rid, uid, s: life.update_entry_and_notes_async(rid, uid, None, "hijack", s),
    "exit": lambda life, rid, uid, s: life.set_exit_strategy_async(rid, uid, "NONE", None, None, False, s),
    "be": lambda life, rid, uid, s: life.move_sl_to_breakeven_async(rid, s, user_id=uid),
}


@pytest.mark.parametrize("name", list(CALLS))
async def test_foreign_user_is_denied_and_nothing_changes(registry, monkeypatch, name):
    s, rec = _setup(registry)
    life = _life(monkeypatch)
    before = _snap(s, rec.id)
    try:
        with pytest.raises(ValueError) as ei:
            await CALLS[name](life, rec.id, str(FOREIGN), s)
        assert str(ei.value) == "Access Denied"
    finally:
        s.rollback()
    assert _snap(s, rec.id) == before


@pytest.mark.parametrize("name", list(CALLS))
async def test_unknown_telegram_id_is_denied(registry, monkeypatch, name):
    s, rec = _setup(registry)
    try:
        with pytest.raises(ValueError) as ei:
            await CALLS[name](_life(monkeypatch), rec.id, "999999", s)
        assert str(ei.value) == "Access Denied"
    finally:
        s.rollback()


def _wired_life(registry, monkeypatch):
    """Real LifecycleService (real outbox, deterministic live price 60300) from the BE test wiring."""
    s, rec, shown = _wire(registry, monkeypatch, Decimal("60300"))
    life = mh.get_service(None, "lifecycle_service", None)
    return s, rec, life


# What each service must really write for the owner (and for a system caller with user_id None).
EXPECT = {
    "sl": lambda r: r.stop_loss == Decimal("59000"),
    "targets": lambda r: str(r.targets[0]["price"]).startswith("61000"),
    "notes": lambda r: r.notes == "hijack",
    "exit": lambda r: r.profit_stop_mode == "FIXED" and r.profit_stop_active is True and r.profit_stop_price == Decimal("60500"),
    "be": lambda r: r.stop_loss == Decimal("60195.0825"),
}
CALLS["exit"] = lambda life, rid, uid, s: life.set_exit_strategy_async(rid, uid, "FIXED", price=Decimal("60500"), active=True, session=s)


@pytest.mark.parametrize("uid", [str(WIRED_OWNER), None], ids=["owner", "system_none"])
@pytest.mark.parametrize("name", list(CALLS))
async def test_owner_and_system_none_really_write(registry, monkeypatch, name, uid):
    s, rec, life = _wired_life(registry, monkeypatch)
    await CALLS[name](life, rec.id, uid, s)
    s.expire_all()
    assert EXPECT[name](s.get(Recommendation, rec.id)), (name, uid)


async def test_alert_movesl_trigger_owner_id_and_unmatched_none_both_write(registry, monkeypatch):
    """Executed through AlertService._find_user_id_for_rec exactly as alert_service passes it to update_sl_for_user_async."""
    from capitalguard.application.services.alert_service import AlertService
    s, rec, life = _wired_life(registry, monkeypatch)
    svc = AlertService(MagicMock(), MagicMock(), RecommendationRepository(), MagicMock())
    owner_trigger = [{"item_type": "recommendation", "id": rec.id, "user_id": str(WIRED_OWNER)}]
    uid = svc._find_user_id_for_rec(rec.id, owner_trigger)
    assert uid == str(WIRED_OWNER)
    await life.update_sl_for_user_async(rec_id=rec.id, user_id=uid, new_sl=Decimal("59000"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).stop_loss == Decimal("59000")
    none_uid = svc._find_user_id_for_rec(rec.id, [{"item_type": "user_trade", "id": rec.id, "user_id": str(FOREIGN)}])
    assert none_uid is None
    await life.update_sl_for_user_async(rec_id=rec.id, user_id=none_uid, new_sl=Decimal("59100"))
    s.expire_all()
    assert s.get(Recommendation, rec.id).stop_loss == Decimal("59100")
    # a foreign id in the trigger would be refused (no write)
    with pytest.raises(ValueError) as ei:
        await life.update_sl_for_user_async(rec_id=rec.id, user_id=str(FOREIGN), new_sl=Decimal("59200"))
    assert str(ei.value) == "Access Denied"
    s.rollback()
    s.expire_all()
    assert s.get(Recommendation, rec.id).stop_loss == Decimal("59100")


def test_telegram_handlers_pass_the_actor_id_to_every_guarded_call():
    """Pin: every handler call site passes a user id positionally or by keyword (no accidental None bypass)."""
    import ast, inspect
    tree = ast.parse(inspect.getsource(mh))
    guarded = {"update_sl_for_user_async", "update_targets_for_user_async", "update_entry_and_notes_async", "set_exit_strategy_async", "move_sl_to_breakeven_async"}
    seen = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in guarded:
            if n.func.attr == "move_sl_to_breakeven_async":
                ok = any(k.arg == "user_id" and "telegram_user_id" in ast.unparse(k.value) for k in n.keywords)
            else:
                ok = len(n.args) >= 2 and ast.unparse(n.args[1]) in ("uid", "str(db_user.telegram_user_id)")
            seen.setdefault(n.func.attr, []).append(ok)
    assert set(seen) == guarded, seen
    assert all(all(v) for v in seen.values()), seen


def test_guard_helper_is_the_single_rule():
    assert ls._require_rec_owner(MagicMock(), types.SimpleNamespace(analyst_id=1), None) is None


# ---- handler level: the BE button passes the caller's telegram id, so a foreign caller is refused ----


async def test_be_button_from_a_foreign_user_is_refused_and_writes_nothing(registry, monkeypatch):
    s, rec, shown = _wire(registry, monkeypatch, Decimal("61000"))
    before = _state(s, rec.id)
    cb = TypedCallback.parse(f"mgmt:{mh.ManagementAction.MOVE_TO_BE.value}:{rec.id}")
    from capitalguard.infrastructure.db.repository import UserRepository
    UserRepository(s).find_or_create(telegram_id=FOREIGN, first_name="B")
    s.commit()
    upd = types.SimpleNamespace(callback_query=_Query())
    ctx = types.SimpleNamespace(bot_data={}, user_data={}, bot=_Bot())
    await mh.PortfolioController.handle_immediate_action(upd, ctx, s, types.SimpleNamespace(id=2, telegram_user_id=FOREIGN), cb)
    assert _state(s, rec.id) == before
    s.expire_all()
    assert s.get(Recommendation, rec.id).stop_loss == Decimal("59565")
    assert shown == []
