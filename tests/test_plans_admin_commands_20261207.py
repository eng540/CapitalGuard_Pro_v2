"""Plans and caps PR 5: /setplan (ADMIN_GRANT only, idempotent) and /planusage (read-only). Admin-gated by numeric id."""
import asyncio
import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

import capitalguard.interfaces.telegram.admin_commands as ac
from capitalguard.application.services.entitlement_service import EntitlementService
from capitalguard.config import settings
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import UserPlanAssignment, UserTrade, UserTradeStatusEnum
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_plans_forward_meter_shadow_20261207 import _user, seeded  # noqa: F401

SVC = EntitlementService(billing_enabled=False)
ADMIN = 555000


def _upd(user_id=ADMIN, chat_id=ADMIN, chat_type="private", message_id=1):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type), effective_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=AsyncMock(), message_id=message_id))


def _run(cmd, update, args, db):
    ctx = SimpleNamespace(args=args, user_data={})
    asyncio.run(inspect.unwrap(cmd)(update, ctx, db_session=db))
    return [c.args[0] for c in update.message.reply_text.call_args_list]


@pytest.fixture
def admin(monkeypatch, seeded):
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_CHAT_ID", str(ADMIN), raising=False)
    UserRepository(seeded).find_or_create(telegram_id=ADMIN, first_name="Admin")
    return seeded


def _count(db):
    return db.execute(select(func.count()).select_from(UserPlanAssignment)).scalar_one()


def test_setplan_assigns_pro_with_admin_grant_source_and_actor(admin):
    t = _user(admin, 7501)
    out = _run(ac.set_plan_cmd, _upd(message_id=10), [str(t.telegram_user_id), "pro"], admin)
    assert out and "الخطة PRO عُيّنت" in out[0] and "بلا تحصيل" in out[0]
    row = admin.execute(select(UserPlanAssignment).where(UserPlanAssignment.user_id == t.id)).scalar_one()
    assert (row.plan_code, row.source, row.ends_at) == ("PRO", "ADMIN_GRANT", None)
    assert row.actor_user_id is not None and row.idempotency_key == f"admin-setplan:{ADMIN}:10"
    assert SVC.plan_for(admin, t.id) == "PRO"


def test_setplan_with_days_sets_an_end_date_and_it_expires(admin):
    t = _user(admin, 7502)
    _run(ac.set_plan_cmd, _upd(message_id=11), [str(t.telegram_user_id), "PRO", "30"], admin)
    row = admin.execute(select(UserPlanAssignment).where(UserPlanAssignment.user_id == t.id)).scalar_one()
    assert timedelta(days=29, hours=23) < row.ends_at - row.starts_at <= timedelta(days=30)
    assert SVC.plan_for(admin, t.id, at=row.ends_at + timedelta(seconds=1)) == "FREE"


def test_a_retried_update_writes_once(admin):
    t = _user(admin, 7503)
    _run(ac.set_plan_cmd, _upd(message_id=12), [str(t.telegram_user_id), "PRO"], admin)
    out = _run(ac.set_plan_cmd, _upd(message_id=12), [str(t.telegram_user_id), "PRO"], admin)
    assert "مسجلة من قبل" in out[0]
    assert _count(admin) == 1


def test_a_new_message_is_a_new_assignment_and_the_latest_wins(admin):
    t = _user(admin, 7504)
    _run(ac.set_plan_cmd, _upd(message_id=13), [str(t.telegram_user_id), "PRO"], admin)
    _run(ac.set_plan_cmd, _upd(message_id=14), [str(t.telegram_user_id), "FREE"], admin)
    assert _count(admin) == 2 and SVC.plan_for(admin, t.id) == "FREE"


@pytest.mark.parametrize("args", [["x", "PRO"], ["7505", "GOLD"], ["7505", "PRO", "0"], ["7505", "PRO", "99999"], ["7505", "PRO", "abc"], ["7505"], []])
def test_setplan_rejects_bad_input_and_writes_nothing(admin, args):
    _user(admin, 7505)
    out = _run(ac.set_plan_cmd, _upd(message_id=15), args, admin)
    assert out and _count(admin) == 0


def test_setplan_unknown_user_writes_nothing(admin):
    out = _run(ac.set_plan_cmd, _upd(message_id=16), ["424242", "PRO"], admin)
    assert "غير موجود" in out[0] and _count(admin) == 0


def test_inactive_plan_is_refused(admin):
    from capitalguard.infrastructure.db.models import PlanDefinition
    admin.get(PlanDefinition, "PRO").is_active = 0
    admin.flush()
    t = _user(admin, 7506)
    _run(ac.set_plan_cmd, _upd(message_id=17), [str(t.telegram_user_id), "PRO"], admin)
    assert _count(admin) == 0


@pytest.mark.parametrize("cmd,args", [(ac.set_plan_cmd, ["7507", "PRO"]), (ac.plan_usage_cmd, ["7507"])])
@pytest.mark.parametrize("who", [dict(user_id=999, chat_id=999), dict(user_id=ADMIN, chat_id=-100123, chat_type="supergroup"),
                                 dict(user_id=999, chat_id=ADMIN)])
def test_non_admin_group_and_spoofed_chat_get_no_reply_and_no_write(admin, cmd, args, who):
    _user(admin, 7507)
    upd = _upd(**who)
    assert _run(cmd, upd, args, admin) == []
    assert _count(admin) == 0


def test_planusage_shows_plan_limits_use_and_enforcement_off(admin, monkeypatch):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", False, raising=False)
    t = _user(admin, 7508)
    for i in range(2):
        admin.add(UserTrade(user_id=t.id, asset="BTCUSDT", side="LONG", entry=Decimal("1"), stop_loss=Decimal("0.5"),
                            targets=[{"price": "2", "close_percent": 100}], status=UserTradeStatusEnum.ACTIVATED,
                            source_type="FORWARD", public_ref=f"T-PU-{i}"))
    admin.flush()
    before = _count(admin)
    out = _run(ac.plan_usage_cmd, _upd(), [str(t.telegram_user_id)], admin)
    text = out[0]
    assert "الخطة: FREE" in text and "التوصيات المتعقبة النشطة: المستعمل 2 من الحد 5" in text
    assert "إعادة التوجيه التاريخية يومياً: المستعمل 0 من الحد 5" in text and "القنوات: المستعمل غير مقاس من الحد 1" in text
    assert "بتوقيت عدن" in text and "غير مفعّل" in text
    assert _count(admin) == before  # read-only


def test_planusage_analyst_unlimited_and_enforcement_on(admin, monkeypatch):
    monkeypatch.setattr(settings, "PLAN_LIMITS_ENFORCED", True, raising=False)
    a = UserRepository(admin).find_or_create(telegram_id=7509, user_type=UserType.ANALYST, first_name="A")
    text = _run(ac.plan_usage_cmd, _upd(), [str(a.telegram_user_id)], admin)[0]
    assert "الخطة: ANALYST" in text and "بلا حد" in text and "مفعّل" in text


def test_planusage_missing_limit_row_is_not_shown_as_unlimited(admin):
    from sqlalchemy import delete
    from capitalguard.infrastructure.db.models import PlanLimit
    t = _user(admin, 7510)
    admin.execute(delete(PlanLimit).where(PlanLimit.plan_code == "FREE", PlanLimit.limit_key == "CHANNELS"))
    admin.flush()
    text = _run(ac.plan_usage_cmd, _upd(), [str(t.telegram_user_id)], admin)[0]
    assert "القنوات: المستعمل غير مقاس من الحد غير مهيأ" in text


def test_commands_are_registered_behind_the_admin_filter_and_listed_in_the_panel(admin):
    from telegram.ext import CommandHandler
    registered = {}

    class App:
        def add_handler(self, h, *a, **k):
            if isinstance(h, CommandHandler):
                registered.update({c: h for c in h.commands if c not in registered})  # first match wins (admin before refusal)
    ac.register_admin_commands(App())
    for name in ("setplan", "planusage"):
        assert name in registered and registered[name].filters is ac.admin_filter
    upd = _upd()
    upd.message.reply_html = AsyncMock()
    asyncio.run(ac.admin_panel_cmd(upd, SimpleNamespace()))
    panel = upd.message.reply_html.call_args.args[0]
    assert "/setplan" in panel and "/planusage" in panel
