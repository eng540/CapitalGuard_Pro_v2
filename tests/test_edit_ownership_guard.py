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

pytestmark = pytest.mark.asyncio
OWNER, FOREIGN = 7911, 7912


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


async def test_owner_notes_edit_still_works(registry, monkeypatch):
    s, rec = _setup(registry)
    await CALLS["notes"](_life(monkeypatch), rec.id, str(OWNER), s)
    s.expire_all()
    assert s.get(Recommendation, rec.id).notes == "hijack"
    s.rollback()


async def test_owner_sl_edit_passes_the_guard(registry, monkeypatch):
    s, rec = _setup(registry)
    try:
        await CALLS["sl"](_life(monkeypatch), rec.id, str(OWNER), s)
    except ValueError as e:
        assert str(e) != "Access Denied"
    s.rollback()


@pytest.mark.parametrize("name", ["sl", "notes", "exit", "be", "targets"])
async def test_owner_is_never_denied(registry, monkeypatch, name):
    s, rec = _setup(registry)
    try:
        await CALLS[name](_life(monkeypatch), rec.id, str(OWNER), s)
    except ValueError as e:
        assert str(e) != "Access Denied"
    s.rollback()


async def test_system_caller_without_user_id_is_not_checked(registry, monkeypatch):
    s, rec = _setup(registry)
    try:
        await CALLS["be"](_life(monkeypatch), rec.id, None, s)
    except ValueError as e:
        assert str(e) != "Access Denied"
    s.rollback()


def test_guard_helper_is_the_single_rule():
    assert ls._require_rec_owner(MagicMock(), types.SimpleNamespace(analyst_id=1), None) is None


# ---- handler level: the BE button passes the caller's telegram id, so a foreign caller is refused ----
from tests.test_be_outcome_delivery import _wire, _Query, _Bot, _state  # noqa: E402
import capitalguard.interfaces.telegram.management_handlers as mh  # noqa: E402
from capitalguard.interfaces.telegram.schemas import TypedCallback  # noqa: E402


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
