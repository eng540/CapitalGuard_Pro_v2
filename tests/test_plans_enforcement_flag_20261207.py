"""Plans and caps PR 3: enforcement of the daily historical-forward cap, behind PLAN_LIMITS_ENFORCED (default false)."""
import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.config import Settings, settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, UserPlanAssignment
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_plans_forward_meter_shadow_20261207 import _batch, _stage, _user, seeded  # noqa: F401

SVC = EntitlementService(billing_enabled=False)


def _enforce(monkeypatch, on=True):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", on, raising=False)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", "1", raising=False)


def test_flag_defaults_to_false():
    assert Settings.model_fields["PLAN_LIMITS_ENFORCED"].default is False


def test_flag_off_never_refuses(seeded, monkeypatch):
    _enforce(monkeypatch, on=False)
    u = _user(seeded, 7201)
    b = _batch(seeded, u, code="CH-E-0", chat=-1009200)
    assert [_stage(seeded, b, u, i, chat=-1009200).validation_status for i in range(8)] == ["STAGED"] * 8


def test_flag_on_refuses_over_the_cap_and_rejected_receipts_are_not_counted(seeded, monkeypatch):
    _enforce(monkeypatch)
    u = _user(seeded, 7202)
    b = _batch(seeded, u, code="CH-E-1", chat=-1009201)
    out = [_stage(seeded, b, u, i, chat=-1009201) for i in range(9)]  # FREE cap is 5
    assert [r.validation_status for r in out] == ["STAGED"] * 5 + ["REJECTED_PLAN_LIMIT"] * 4
    assert SVC.historical_forwards_used(seeded, u.id) == 5  # refusals do not inflate the meter
    r6 = out[5]
    assert r6.rejection_reason == "DAILY_FORWARD_LIMIT used=6 limit=5"
    assert r6.metadata_json["plan_limit"]["used"] == 6 and r6.metadata_json["plan_limit"]["limit"] == 5
    assert r6.metadata_json["plan_limit"]["resets_at"].endswith("+00:00")


def test_refused_receipt_does_not_reach_the_message_foundation(seeded, monkeypatch):
    _enforce(monkeypatch)
    u = _user(seeded, 7203)
    b = _batch(seeded, u, code="CH-E-2", chat=-1009202)
    calls = []
    for i in range(5):
        _stage(seeded, b, u, i, chat=-1009202)
    foundation_cls = HistoricalForwardingService().message_foundation_service.__class__
    monkeypatch.setattr(foundation_cls, "record_receipt", lambda self, session, receipt: calls.append(receipt.id))
    r = _stage(seeded, b, u, 5, chat=-1009202)
    assert r.validation_status == "REJECTED_PLAN_LIMIT" and calls == []
    u2 = _user(seeded, 7213)
    ok = _stage(seeded, _batch(seeded, u2, code="CH-E-2b", chat=-1009212), u2, 1, chat=-1009212)
    assert ok.validation_status == "STAGED" and calls == [ok.id]


def test_flag_on_admin_is_never_refused(seeded, monkeypatch):
    u = _user(seeded, 7204)
    _enforce(monkeypatch)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(u.telegram_user_id), raising=False)
    b = _batch(seeded, u, code="CH-E-3", chat=-1009203)
    assert [_stage(seeded, b, u, i, chat=-1009203).validation_status for i in range(8)] == ["STAGED"] * 8


def test_flag_on_analyst_user_type_and_analyst_plan_are_unlimited(seeded, monkeypatch):
    _enforce(monkeypatch)
    a = UserRepository(seeded).find_or_create(telegram_id=7205, user_type=UserType.ANALYST, first_name="A")
    assert SVC.plan_for(seeded, a.id) == "ANALYST"
    b = _batch(seeded, a, code="CH-E-4", chat=-1009204)
    assert [_stage(seeded, b, a, i, chat=-1009204).validation_status for i in range(8)] == ["STAGED"] * 8
    t = _user(seeded, 7215)  # TRADER, no assignment -> FREE
    assert SVC.plan_for(seeded, t.id) == "FREE"
    seeded.add(UserPlanAssignment(user_id=t.id, plan_code="ANALYST", starts_at=datetime.now(timezone.utc) - timedelta(days=1),
                                  source="ADMIN_GRANT", idempotency_key="t-e-7215"))
    seeded.flush()
    assert SVC.plan_for(seeded, t.id) == "ANALYST"


def test_flag_on_fails_open_when_the_decision_errors_or_limit_row_is_missing(seeded, monkeypatch):
    _enforce(monkeypatch)
    u = _user(seeded, 7206)
    b = _batch(seeded, u, code="CH-E-5", chat=-1009205)

    def boom(*a, **k):
        raise RuntimeError("x")
    with monkeypatch.context() as m:
        m.setattr(EntitlementService, "historical_forward_decision", boom)
        assert [_stage(seeded, b, u, i, chat=-1009205).validation_status for i in range(7)] == ["STAGED"] * 7


def test_flag_on_missing_limit_row_stays_allowed_not_refused(db_session, monkeypatch):
    _enforce(monkeypatch)
    u = _user(db_session, 7207)  # no plan rows seeded
    b = _batch(db_session, u, code="CH-E-6", chat=-1009206)
    assert [_stage(db_session, b, u, i, chat=-1009206).validation_status for i in range(7)] == ["STAGED"] * 7


def test_handler_reply_for_a_refused_forward(seeded, monkeypatch):
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h
    _enforce(monkeypatch)
    u = _user(seeded, 7208)
    b = _batch(seeded, u, code="CH-E-7", chat=-1009207)
    for i in range(5):
        _stage(seeded, b, u, i, chat=-1009207)
    monkeypatch.setattr(h, "_allowed", lambda *a, **k: True)
    replies = []

    async def reply_text(text, **k):
        replies.append(text)
    origin = type("MessageOriginChannel", (), {})()
    origin.chat = SimpleNamespace(id=-1009207)
    origin.message_id = 900
    origin.date = datetime(2025, 1, 1, 10, tzinfo=timezone.utc)
    msg = SimpleNamespace(chat_id=u.telegram_user_id, message_id=77, forward_origin=origin, text="#BTCUSDT LONG Entry 100 SL 95 TP1 105",
                          caption=None, photo=[], date=datetime(2026, 12, 7, tzinfo=timezone.utc), edit_date=None,
                          reply_to_message=None, reply_text=reply_text)
    ctx = SimpleNamespace(user_data={h.BATCH_KEY: b.id}, args=[])
    fn = inspect.unwrap(h.historical_forward_message_handler)
    asyncio.run(fn(SimpleNamespace(message=msg), ctx, db_session=seeded, db_user=u))
    asyncio.run(seeded.info.pop("telegram_after_commit")[0]())  # wrapper post-commit dispatch is covered separately
    assert replies and replies[0].startswith("⚠️ <b>لم تُنفَّذ العملية الآن</b>")
    assert "بلغت حد خطتك في إعادة التوجيه التاريخية اليومي (6/5)" in replies[0]
    assert "بتوقيت عدن" in replies[0] and "لم يُحفظ شيء من هذه الرسالة" in replies[0]
    from zoneinfo import ZoneInfo
    _reset=(datetime.now(timezone.utc).replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)).astimezone(ZoneInfo("Asia/Aden"))
    assert f"يتصفّر العدد {_reset:%Y-%m-%d %H:%M} بتوقيت عدن" in replies[0]
    assert "REJECTED_PLAN_LIMIT" not in replies[0]


def test_analyst_with_a_valid_free_assignment_resolves_to_free_and_is_limited(seeded, monkeypatch):
    """Pins plan_for priority: an explicit assignment beats the ANALYST user_type default."""
    _enforce(monkeypatch)
    a = UserRepository(seeded).find_or_create(telegram_id=7301, user_type=UserType.ANALYST, first_name="A")
    seeded.add(UserPlanAssignment(user_id=a.id, plan_code="FREE", starts_at=datetime.now(timezone.utc) - timedelta(days=1),
                                  source="ADMIN_GRANT", idempotency_key="t-e-7301"))
    seeded.flush()
    assert SVC.plan_for(seeded, a.id) == "FREE"
    b = _batch(seeded, a, code="CH-E-8", chat=-1009208)
    out = [_stage(seeded, b, a, i, chat=-1009208).validation_status for i in range(7)]
    assert out == ["STAGED"] * 5 + ["REJECTED_PLAN_LIMIT"] * 2


def test_expired_free_assignment_falls_back_to_the_analyst_default(seeded):
    a = UserRepository(seeded).find_or_create(telegram_id=7302, user_type=UserType.ANALYST, first_name="A")
    now = datetime.now(timezone.utc)
    seeded.add(UserPlanAssignment(user_id=a.id, plan_code="FREE", starts_at=now - timedelta(days=3), ends_at=now - timedelta(days=1),
                                  source="ADMIN_GRANT", idempotency_key="t-e-7302"))
    seeded.flush()
    assert SVC.plan_for(seeded, a.id) == "ANALYST"


def test_would_refuse_log_is_written_with_the_flag_on_too(seeded, monkeypatch, caplog):
    """Current wording: the 'plan cap SHADOW would refuse' line is emitted for every over-cap forward, flag on or off."""
    import logging
    _enforce(monkeypatch)
    u = _user(seeded, 7303)
    b = _batch(seeded, u, code="CH-E-9", chat=-1009209)
    caplog.set_level(logging.WARNING)
    for i in range(7):
        _stage(seeded, b, u, i, chat=-1009209)
    lines = [r.getMessage() for r in caplog.records if "plan cap SHADOW would refuse" in r.getMessage()]
    assert len(lines) == 2
    # refused receipts are not counted, so the 7th forward reports used=6 again (not 7)
    assert all(f"user_id={u.id} used=6 limit=5" in line for line in lines)
    assert lines[0] != lines[1]  # different receipt_id
