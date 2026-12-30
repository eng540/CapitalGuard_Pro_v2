"""Reviewer interim HOLD 19009 (2026-12-30 12:13): the two remaining
owner-only event leaks after 38ca7fd.

Owner decision 2026-12-30 08:04: feed/evidence gaps, degradation and
recovery are the system owner's alone — never shown to users, analysts
or followers in cards, notices or Web.  ``PLAN_EVIDENCE_HELD`` was still
reaching (1) the analyst's Telegram ``/events`` log (proof mode
included) through ``audit_service`` with type, data and time, and
(2) the analyst's Web closed-results evidence as a generic recorded
event carrying its time.  Both paths now drop the event before the
limit and before serialization; only the owner (admin) still sees it,
and the durable row stays.
"""
import inspect
import json
import types
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services import closed_results_archive as archive
from capitalguard.application.services.audit_service import AuditService
from capitalguard.application.services.closed_results_archive import (
    ANALYST_SCOPE, PERSONAL_SCOPE, read_closed_result_evidence,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    RecommendationEvent, RecommendationStatusEnum, UserTrade,
    UserTradeEvent, UserTradeStatusEnum,
)
from capitalguard.infrastructure.db.repository import (
    RecommendationRepository, UserRepository,
)
from tests.test_publication_outbox import _recommendation

AT = datetime(2026, 12, 30, 6, tzinfo=timezone.utc)
ANALYST_TG = 840001
HELD_AT = AT + timedelta(minutes=2)
HELD_LABEL = "تعليق أدلة الخطة"
ORDINARY = ["CREATED_PENDING", "ACTIVATED", "TP1_HIT", "FINAL_CLOSE"]


@pytest.fixture
def analyst(db_session):
    return UserRepository(db_session).find_or_create(
        telegram_id=ANALYST_TG, is_active=True, user_type=UserType.ANALYST)


@pytest.fixture
def record(db_session, analyst):
    rec = _recommendation(db_session)
    rec.analyst_id = analyst.id
    rec.public_ref = "REC-" + "A" * 26
    rec.status = RecommendationStatusEnum.CLOSED
    rec.activated_at = AT
    rec.closed_at = AT + timedelta(minutes=4)
    rec.exit_price = Decimal("1950")
    for index, event_type in enumerate(
            ("CREATED_PENDING", "ACTIVATED", "PLAN_EVIDENCE_HELD",
             "TP1_HIT", "FINAL_CLOSE")):
        db_session.add(RecommendationEvent(
            recommendation_id=rec.id, event_type=event_type,
            event_timestamp=AT + timedelta(minutes=index),
            event_data={"mode": "NATIVE_PLAN", "revision": 1,
                        "reason": "FEED_GAP"}
            if event_type == "PLAN_EVIDENCE_HELD" else {}))
    db_session.flush()
    return rec


def _audit():
    return AuditService(RecommendationRepository(), UserRepository)


def _assert_no_held_trace(payload):
    text = json.dumps(payload, ensure_ascii=False, default=str)
    assert "PLAN_EVIDENCE_HELD" not in text
    assert HELD_LABEL not in text
    assert "FEED_GAP" not in text
    assert "OTHER_RECORDED" not in text
    assert HELD_AT.isoformat() not in text
    assert HELD_AT.strftime("%Y-%m-%d %H:%M:%S") not in text


def test_events_audit_reads_hide_held_from_analyst_incl_proof_mode(
        db_session, record):
    svc = _audit()
    plain = svc.get_recommendation_events_for_user(
        record.id, str(ANALYST_TG), session=db_session)
    assert [event["type"] for event in plain] == ORDINARY
    _assert_no_held_trace(plain)

    # Proof mode is a distinct call into the same read: same hiding,
    # and the diagnostic flags still come from the full event list.
    for kwargs in ({}, {"paper_proof": True}):
        events, flags = svc.get_recommendation_events_with_basis_for_user(
            record.id, str(ANALYST_TG), session=db_session, **kwargs)
        assert [event["type"] for event in events] == ORDINARY
        _assert_no_held_trace(events)
        assert flags["activation_price_flag"]

    # The owner (admin) still sees the durable event with its data.
    admin = svc.get_recommendation_events_for_user(
        record.id, str(ANALYST_TG), session=db_session, is_admin=True)
    assert [event["type"] for event in admin] == [
        "CREATED_PENDING", "ACTIVATED", "PLAN_EVIDENCE_HELD",
        "TP1_HIT", "FINAL_CLOSE"]
    held = admin[2]
    assert held["data"]["reason"] == "FEED_GAP"
    rows = db_session.query(RecommendationEvent).filter_by(
        recommendation_id=record.id, event_type="PLAN_EVIDENCE_HELD").all()
    assert len(rows) == 1


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_html(self, text, *args, **kwargs):
        self.sent.append(text)


async def _run_events_cmd(monkeypatch, session, user, args):
    from capitalguard.interfaces.telegram import commands as c

    monkeypatch.setattr(c, "get_service", lambda *a, **k: _audit())
    msg = _Msg()
    update = types.SimpleNamespace(
        message=msg,
        effective_chat=types.SimpleNamespace(
            type="private", id=user.telegram_user_id))
    await inspect.unwrap(c.events_cmd)(
        update, types.SimpleNamespace(args=args),
        db_session=session, db_user=user)
    return "\n".join(msg.sent)


@pytest.mark.asyncio
async def test_events_command_and_proof_mode_hide_held_from_analyst(
        db_session, analyst, record, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    monkeypatch.setattr(c.settings, "TELEGRAM_ADMIN_CHAT_ID", "999999999")
    for args in ([record.public_ref], [record.public_ref, "proof"]):
        out = await _run_events_cmd(monkeypatch, db_session, analyst, args)
        assert "سجل أحداث التوصية" in out
        assert HELD_LABEL not in out
        assert "PLAN_EVIDENCE_HELD" not in out
        assert HELD_AT.strftime("%Y-%m-%d %H:%M:%S") not in out
        # Ordinary events still render, in order.
        assert out.index("أُنشئت بانتظار التفعيل") < out.index("تفعيل الدخول")
        assert "تحقّق الهدف 1" in out

    # The same analyst account configured as the owner (admin) sees it.
    monkeypatch.setattr(
        c.settings, "TELEGRAM_ADMIN_CHAT_ID", str(ANALYST_TG))
    out = await _run_events_cmd(
        monkeypatch, db_session, analyst, [record.public_ref])
    assert HELD_LABEL in out


def test_closed_results_evidence_hides_held_before_limit(
        db_session, analyst, record, monkeypatch):
    # Limit 3: unfiltered, the held event would take the third slot as
    # a generic recorded event and push ACTIVATED out.  Filtered in
    # the query, the three newest visible events fill the limit.
    monkeypatch.setattr(archive, "EVIDENCE_EVENT_LIMIT", 3)
    out = read_closed_result_evidence(
        db_session, analyst, ANALYST_SCOPE, record.public_ref)
    assert [event["event_type"] for event in out["events"]] == [
        "FINAL_CLOSE", "TP1_HIT", "ACTIVATED"]
    assert out["has_more_events"] is True
    _assert_no_held_trace(out)

    admin = read_closed_result_evidence(
        db_session, analyst, ANALYST_SCOPE, record.public_ref,
        is_admin=True)
    assert [event["event_type"] for event in admin["events"]] == [
        "FINAL_CLOSE", "TP1_HIT", "PLAN_EVIDENCE_HELD"]
    assert admin["events"][2]["event_timestamp"] == HELD_AT.isoformat()


def test_personal_closed_evidence_and_trade_reads_hide_held(
        db_session, analyst):
    trade = UserTrade(
        user_id=analyst.id, public_ref="PERSONAL-HELD-FIXTURE",
        tracking_kind=None, asset="BTCUSDT", market="Spot", side="LONG",
        entry=Decimal(100), stop_loss=Decimal(90), targets=[],
        status=UserTradeStatusEnum.CLOSED, closed_at=AT,
        activated_at=AT, pnl_percentage=Decimal(0),
        pnl_basis="WEIGHTED_EXITS")
    db_session.add(trade)
    db_session.flush()
    for index, event_type in enumerate(
            ("ACTIVATED", "PLAN_EVIDENCE_HELD", "FINAL_CLOSE")):
        db_session.add(UserTradeEvent(
            user_trade_id=trade.id, event_type=event_type,
            event_timestamp=AT + timedelta(minutes=10 + index),
            event_data={"reason": "FEED_GAP"}
            if event_type == "PLAN_EVIDENCE_HELD" else {}))
    db_session.flush()

    out = read_closed_result_evidence(
        db_session, analyst, PERSONAL_SCOPE, "PERSONAL-HELD-FIXTURE")
    assert [event["event_type"] for event in out["events"]] == [
        "FINAL_CLOSE", "ACTIVATED"]
    _assert_no_held_trace(out)

    svc = _audit()
    events = svc.get_user_trade_events_for_user(
        trade.id, str(ANALYST_TG), session=db_session)
    assert [event["type"] for event in events] == ["ACTIVATED", "FINAL_CLOSE"]
    _assert_no_held_trace(events)
    admin = svc.get_user_trade_events_for_user(
        trade.id, str(ANALYST_TG), session=db_session, is_admin=True)
    assert [event["type"] for event in admin] == [
        "ACTIVATED", "PLAN_EVIDENCE_HELD", "FINAL_CLOSE"]

    from capitalguard.interfaces.api.routers.webapp import (
        _serialize_trade_read_model,
    )

    db_session.refresh(trade)

    timeline = _serialize_trade_read_model(trade)["timeline"]
    assert [event["event_type"] for event in timeline] == [
        "FINAL_CLOSE", "ACTIVATED"]
    _assert_no_held_trace(timeline)
    admin_timeline = _serialize_trade_read_model(
        trade, is_admin=True)["timeline"]
    assert [event["event_type"] for event in admin_timeline] == [
        "FINAL_CLOSE", "PLAN_EVIDENCE_HELD", "ACTIVATED"]
