"""Reviewer final HOLD on d3167b3f, blockers 1 and 3 (blocker 2, the
native LIMIT settlement ledger, is covered by
test_outputs_e_settlement_parity_20261224.py):

1) Ordinary personal stop close built its notice from an undefined
   ``_result`` before committing, after removing the trigger: the
   stop never saved. The state, SL_HIT event and matching notice
   must save first; the trigger is dropped only after that save.
3) PLAN stuck settlement matched only the TARGET number and stamped
   the row's current revision: proof from an older revision at a
   different price was accepted, and proof without a result contract
   closed with no result. Only proof matching revision, price,
   target and the result contract may close; otherwise one explicit
   unproven state and no FINAL_CLOSE.

Reviewer case prices: entry 1900, stop 1850, TP1 recorded 1948.
"""
import contextlib
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services import lifecycle_service as ls_mod
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.application.services.position_returns import (
    recorded_recommendation_result,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    Recommendation, RecommendationEvent, RecommendationStatusEnum,
    UserTrade, UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)

ENTRY, STOP, TP1 = "1900", "1850", "1948"
REVISION = "rev-plan-current"


def _scope_for(session):
    @contextlib.contextmanager
    def scope():
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise
    return scope


def _life(notices=None):
    notices = notices if notices is not None else []
    outbox = SimpleNamespace(
        enqueue_operation=lambda *a, **k: notices.append(
            ("operation", (k.get("payload") or {}).get("text", ""))),
        enqueue_private_notice=lambda session, **k: notices.append(
            ("private", k.get("text", ""))),
    )
    return LifecycleService(RecommendationRepository(), notifier=None,
                            outbox_service=outbox)


# --- Blocker 1: ordinary personal stop saves before trigger removal ---

def _personal_trade(session, tg_id):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.TRADER, first_name="T")
    trade = UserTrade(
        user_id=user.id, public_ref=f"TRD-EFIN/{tg_id}",
        asset="ETHUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP),
        targets=[{"price": TP1, "close_percent": "100"}],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("100"), market="Spot")
    session.add(trade)
    session.commit()
    return trade


@pytest.mark.asyncio
async def test_personal_stop_saves_state_event_notice_then_drops_trigger(
        db_session, monkeypatch):
    trade = _personal_trade(db_session, 835001)
    order = []
    notices = []
    life = _life(notices)
    # Real _commit_and_dispatch: wrap the session commit to observe
    # the save itself, and the trigger removal to observe its place.
    real_commit = db_session.commit

    def commit():
        order.append("commit")
        return real_commit()

    monkeypatch.setattr(db_session, "commit", commit)
    orig_enqueue = life.outbox_service.enqueue_private_notice

    def enqueue(session, **kw):
        order.append("notice")
        return orig_enqueue(session, **kw)

    life.outbox_service.enqueue_private_notice = enqueue
    life.alert_service = SimpleNamespace(
        remove_single_trigger=AsyncMock(
            side_effect=lambda *a: order.append("remove_trigger")))
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_user_trade_sl_hit_event(trade.id, Decimal(STOP))

    # Notice staged in the transaction, commit saves state+event+
    # notice, and only then is the trigger dropped.
    assert order.index("notice") < order.index("commit")
    assert order.index("commit") < order.index("remove_trigger")
    life.alert_service.remove_single_trigger.assert_awaited_once_with(
        "user_trade", trade.id)
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade.id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.close_price)) == Decimal(STOP)
    assert Decimal(str(fresh.open_size_percent)) == Decimal("0")
    assert fresh.closed_at is not None
    # (1850-1900)/1900 on the whole position.
    assert Decimal(str(fresh.pnl_percentage)) == Decimal("-2.6316")
    events = [e for e in db_session.query(UserTradeEvent).filter(
        UserTradeEvent.user_trade_id == trade.id)
        if e.event_type == "SL_HIT"]
    assert len(events) == 1
    assert events[0].event_data["price"] == STOP
    private = [text for kind, text in notices if kind == "private"]
    assert len(private) == 1
    assert "تحقق وقف الخسارة" in private[0]
    assert "-2.63%" in private[0]


@pytest.mark.asyncio
async def test_personal_stop_failed_save_keeps_trigger_and_row(
        db_session, monkeypatch):
    trade = _personal_trade(db_session, 835002)
    life = _life()
    life._commit_and_dispatch = AsyncMock(
        side_effect=RuntimeError("commit failed"))
    life.alert_service = SimpleNamespace(
        remove_single_trigger=AsyncMock())
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    with pytest.raises(RuntimeError, match="commit failed"):
        await life.process_user_trade_sl_hit_event(trade.id, Decimal(STOP))

    # No save, no trigger removal, and the rollback leaves the row
    # exactly as it was: still ACTIVATED, no SL_HIT.
    life.alert_service.remove_single_trigger.assert_not_awaited()
    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade.id)
    assert fresh.status == UserTradeStatusEnum.ACTIVATED
    assert fresh.close_price is None
    assert not [e for e in db_session.query(UserTradeEvent).filter(
        UserTradeEvent.user_trade_id == trade.id)
        if e.event_type == "SL_HIT"]


@pytest.mark.asyncio
async def test_personal_stuck_null_target_without_amount_stays_unavailable(
        db_session, monkeypatch):
    """Reviewer-accepted state kept: [null] target, TP1 recorded at
    1948 with no amount — closes at the recorded price, result
    unavailable, never a remainder share invented as proven."""
    user = UserRepository(db_session).find_or_create(
        telegram_id=835003, user_type=UserType.TRADER, first_name="T")
    trade = UserTrade(
        user_id=user.id, public_ref="TRD-EFIN/835003",
        asset="ETHUSDT", side="LONG", entry=Decimal(ENTRY),
        stop_loss=Decimal(STOP), targets=[None],
        status=UserTradeStatusEnum.ACTIVATED,
        open_size_percent=Decimal("0.00"), market="Spot")
    db_session.add(trade)
    db_session.flush()
    db_session.add(UserTradeEvent(
        user_trade_id=trade.id, event_type="TP1_HIT",
        event_data={"price": TP1, "mode": "AUTO"}))
    db_session.commit()
    life = _life()
    life._commit_and_dispatch = AsyncMock(
        side_effect=lambda s, obj, **kw: s.commit())
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_user_trade_tp_hit_event(trade.id, 1, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(UserTrade, trade.id)
    assert fresh.status == UserTradeStatusEnum.CLOSED
    assert Decimal(str(fresh.close_price)) == Decimal(TP1)
    assert fresh.pnl_percentage is None
    staged = db_session.info.get(ls_mod.FOLLOWER_NOTICES_KEY) or []
    assert staged and "النتيجة غير متاحة" in staged[0][2]


# --- Blocker 3: PLAN stuck proof must match revision/price/result ---

def _plan_rec(session, tg_id, ref, proof):
    user = UserRepository(session).find_or_create(
        telegram_id=tg_id, user_type=UserType.ANALYST, first_name="A")
    rec = Recommendation(
        public_ref=ref, analyst_id=user.id, asset="ETHUSDT", side="LONG",
        entry=Decimal(ENTRY), stop_loss=Decimal(STOP),
        targets=[{"price": TP1, "close_percent": "99.999"}],
        status=RecommendationStatusEnum.ACTIVE,
        open_size_percent=Decimal("0.00"),
        native_order_kind="PLAN", native_acceptance_revision=REVISION,
        entry_plan_terms={
            "legs": [{"kind": "LIMIT", "price": ENTRY, "weight": "100",
                      "price_to": None}],
            "close_interval_ms": None, "close_inclusive": True})
    session.add(rec)
    session.flush()
    session.add_all([
        RecommendationEvent(
            recommendation_id=rec.id, event_type="ACTIVATED",
            event_data={"mode": "NATIVE_PLAN", "revision": REVISION,
                        "price": ENTRY,
                        "plan_effect": {"id": "fill-1", "position": 1,
                                        "kind": "FILL", "price": ENTRY,
                                        "leg": 0, "target": None,
                                        "close_share": None},
                        "entry_basis": ENTRY, "funded_share": "100"}),
        RecommendationEvent(
            recommendation_id=rec.id, event_type="TP1_HIT",
            event_data={"price": float(TP1), "mode": "NATIVE_PLAN"}),
        RecommendationEvent(
            recommendation_id=rec.id, event_type="PARTIAL",
            event_data=proof),
    ])
    session.commit()
    return rec


def _proof(**overrides):
    proof = {
        "price": TP1,
        "mode": "NATIVE_PLAN",
        "revision": REVISION,
        "plan_effect": {
            "id": "target-1", "position": 3, "kind": "TARGET",
            "price": TP1, "leg": None, "target": 1,
            "unfilled_at_stop": [], "stop_exception": None,
            "close_share": "99.999", "final_candle": None},
        "result_basis": "WEIGHTED_EXITS",
        "weighted_price_return_pct": "2.5263",
        "entry_basis": ENTRY,
        "funded_share": "100",
    }
    proof.update(overrides)
    return proof


def _events(session, rec_id, event_type):
    return [e for e in session.query(RecommendationEvent).filter(
        RecommendationEvent.recommendation_id == rec_id).order_by(
        RecommendationEvent.id) if e.event_type == event_type]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,proof", [
    # Older revision, different price, foreign return (reviewer case).
    ("old-revision", _proof(
        revision="rev-plan-old", price="1930",
        weighted_price_return_pct="9.8754",
        plan_effect={**_proof()["plan_effect"], "price": "1930"})),
    # Current revision but the proof price is not the settle price.
    ("price-mismatch", _proof(
        price="1930",
        plan_effect={**_proof()["plan_effect"], "price": "1930"})),
    # Matching target/revision/price but no result contract.
    ("no-result-basis", {k: v for k, v in _proof().items()
                         if k != "result_basis"}),
    ("no-weighted", {k: v for k, v in _proof().items()
                     if k != "weighted_price_return_pct"}),
    ("unquantized-weighted", _proof(weighted_price_return_pct="2.52631")),
    ("no-entry-basis", {k: v for k, v in _proof().items()
                        if k != "entry_basis"}),
    ("wrong-mode", _proof(mode="AUTO")),
])
async def test_plan_stuck_inconsistent_proof_is_unproven_never_closes(
        db_session, monkeypatch, label, proof):
    tg_id = 835100 + sum(label.encode()) % 800
    rec = _plan_rec(db_session, tg_id, f"REC-EFIN/PLAN-{label}", proof)
    life = _life()
    life._commit_and_dispatch = AsyncMock(
        side_effect=lambda s, obj, **kw: s.commit())
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))
    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.ACTIVE
    assert fresh.exit_price is None
    assert _events(db_session, rec.id, "FINAL_CLOSE") == []
    # One explicit unproven state, recorded once.
    assert len(_events(
        db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN")) == 1


@pytest.mark.asyncio
async def test_plan_stuck_matching_proof_closes_and_reader_reads_result(
        db_session, monkeypatch):
    rec = _plan_rec(db_session, 835200, "REC-EFIN/PLAN-OK", _proof())
    life = _life()
    life._commit_and_dispatch = AsyncMock(
        side_effect=lambda s, obj, **kw: s.commit())
    monkeypatch.setattr(ls_mod, "session_scope", _scope_for(db_session))

    await life.process_tp_hit_event(rec.id, 1, Decimal(TP1))

    db_session.expire_all()
    fresh = db_session.get(Recommendation, rec.id)
    assert fresh.status == RecommendationStatusEnum.CLOSED
    assert Decimal(str(fresh.exit_price)) == Decimal(TP1)
    closes = _events(db_session, rec.id, "FINAL_CLOSE")
    assert len(closes) == 1
    data = closes[0].event_data
    assert data["mode"] == "NATIVE_PLAN"
    assert data["revision"] == REVISION
    assert Decimal(str(data["price"])) == Decimal(TP1)
    assert data["plan_effect"]["price"] == TP1
    assert data["plan_effect"]["target"] == 1
    assert data["result_basis"] == "WEIGHTED_EXITS"
    assert data["weighted_price_return_pct"] == "2.5263"
    assert _events(db_session, rec.id, "LEGACY_SETTLEMENT_UNPROVEN") == []
    # The native result reader accepts the saved record.
    fresh.events = _events(db_session, rec.id, "FINAL_CLOSE")
    assert recorded_recommendation_result(fresh) == (
        True, Decimal("2.5263"))
