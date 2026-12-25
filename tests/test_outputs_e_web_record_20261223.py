"""Outputs E acceptance (Core): authorized layered record matrix (direct
link never anonymous; follower = owner/admin/verified publication-channel
member, deleted notices scoped to that channel), alerts centre with an
atomic read stamp, analyst drafts/publications, final-target remainder
behaviour, and the channel record button staying on the working bot."""
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.analyst_workspace_read import read_analyst_workspace
from capitalguard.application.services.personal_alert_receipts import (
    classify_alert, mark_personal_alert_read, read_personal_alert_receipts,
)
from capitalguard.application.services.recommendation_record import (
    RecordLayerRefused, read_recommendation_record,
)
from capitalguard.domain.entities import UserType
from capitalguard.infrastructure.db.models import (
    PublicationDelivery, PublishedMessage, RecommendationEvent, UserTrade,
)
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard
from tests.test_publication_outbox import _recommendation

AT = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
ANALYST_TG, TRADER_TG, OTHER_TG, ADMIN_TG, STRANGER_TG = 820001, 820002, 820003, 820004, 820005
CHANNEL, OTHER_CHANNEL = -100123, -100999


@pytest.fixture
def people(db_session):
    repo = UserRepository(db_session)
    return {
        "analyst": repo.find_or_create(telegram_id=ANALYST_TG, is_active=True, user_type=UserType.ANALYST),
        "trader": repo.find_or_create(telegram_id=TRADER_TG, is_active=True, user_type=UserType.TRADER),
        "other": repo.find_or_create(telegram_id=OTHER_TG, is_active=True, user_type=UserType.TRADER),
        "admin": repo.find_or_create(telegram_id=ADMIN_TG, is_active=True, user_type=UserType.TRADER),
        "stranger": repo.find_or_create(telegram_id=STRANGER_TG, is_active=True, user_type=UserType.TRADER),
    }


@pytest.fixture
def record(db_session, people):
    rec = _recommendation(db_session)
    rec.analyst_id = people["analyst"].id
    rec.public_ref = "REC-E-FIXTURE"
    rec.leverage_x = 5
    rec.targets = [{"price": "1950", "close_percent": 25.0},
                   {"price": "1900", "close_percent": 25.0}]
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="SL_UPDATED", event_timestamp=AT,
        event_data={"old_stop_loss": "2050", "new_stop_loss": "2020",
                    "internal_secret": "DO_NOT_LEAK"}))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=-100123, operation="REPLY",
        status="SENT", idempotency_key="e:reply", created_at=AT, sent_at=AT,
        payload_json={"text": "✅ <b>TP1</b> تحقّق الهدف الأول"}))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=11,
        operation="CREATE", status="SENT", idempotency_key="e:create",
        created_at=AT, sent_at=AT, payload_json={"text": "card"}))
    db_session.add(PublishedMessage(recommendation_id=rec.id,
                                    telegram_channel_id=CHANNEL, telegram_message_id=11))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=OTHER_CHANNEL, telegram_message_id=22,
        operation="CREATE", status="SENT", idempotency_key="e:create-other",
        created_at=AT, sent_at=AT, payload_json={"text": "card other"}))
    db_session.add(PublishedMessage(recommendation_id=rec.id,
                                    telegram_channel_id=OTHER_CHANNEL, telegram_message_id=22))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=OTHER_CHANNEL, operation="REPLY",
        status="SENT", idempotency_key="e:reply-other", created_at=AT, sent_at=AT,
        payload_json={"text": "إشعار القناة الخاصة الأخرى السري"}))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=ANALYST_TG, operation="DELIVERY_ALERT",
        status="SENT", idempotency_key="e:alarm-own", created_at=AT, sent_at=AT,
        payload_json={"text": "⚠️ إنذار المحلل"}))
    db_session.add(PublicationDelivery(
        recommendation_id=rec.id, telegram_channel_id=ADMIN_TG, operation="DELIVERY_ALERT",
        status="SENT", idempotency_key="e:alarm-admin", created_at=AT, sent_at=AT,
        payload_json={"text": "⚠️ إنذار الإدارة السري"}))
    db_session.add(UserTrade(
        user_id=people["trader"].id, source_recommendation_id=rec.id,
        public_ref="USR-E/T-1", tracking_kind="PERSONAL", asset=rec.asset,
        side=rec.side, entry=rec.entry, stop_loss=rec.stop_loss,
        targets=rec.targets, open_size_percent=Decimal("75"),
        pnl_percentage=Decimal("1.25")))
    db_session.add(UserTrade(
        user_id=people["other"].id, source_recommendation_id=rec.id,
        public_ref="USR-E/T-2", tracking_kind="PERSONAL", asset=rec.asset,
        side=rec.side, entry=rec.entry, stop_loss=rec.stop_loss,
        targets=rec.targets, open_size_percent=Decimal("40"),
        pnl_percentage=Decimal("9.99")))
    db_session.flush()
    return rec


def test_follower_member_layer_events_before_after_scoped_deleted_notices_costs(db_session, people, record):
    # Verified member of CHANNEL only: the other private channel's deleted
    # notice text never crosses into this scope.
    out = read_recommendation_record(db_session, "REC-E-FIXTURE",
                                     actor=people["stranger"],
                                     authorized_channels=frozenset({CHANNEL}))
    assert out["layer"] == "follower"
    assert [row["id"] for row in out["layers_available"]] == ["follower"]
    assert "القناة الخاصة الأخرى" not in json.dumps(out, ensure_ascii=False)
    assert out["timezone"] == "Asia/Aden" and "عدن" in out["timezone_label_ar"]
    body = out["record"]
    assert body["asset"] == "ETHUSDT" and body["side"] == "SHORT" and body["market"] == "Futures"
    assert body["entry"] == "2000" and body["stop_loss"] == "2050"
    assert body["targets"] == [{"n": 1, "label": "TP1", "price": "1950", "share": "25%"},
                               {"n": 2, "label": "TP2", "price": "1900", "share": "25%"}]
    # Shares below 100 stay as declared, and the declared remainder stays
    # open after the targets (owner contract; lifecycle honours it).
    assert "الباقي المعلن 50%" in body["final_target_note_ar"]
    assert "يبقى مفتوحاً بعد الأهداف" in body["final_target_note_ar"]
    assert body["margin_risk"]["label"] == "Margin risk at Stop (theoretical)"
    assert body["margin_risk"]["value_pct"] == "+12.50%"
    edit = [e for e in body["events"] if e["is_edit"]]
    assert edit and edit[0]["before_after"] == [
        {"field_ar": "Stop Loss", "before": "2050", "after": "2020"}]
    assert "DO_NOT_LEAK" not in json.dumps(out, ensure_ascii=False)
    assert body["deleted_channel_notices"][0]["text"] == "✅ TP1 تحقّق الهدف الأول"
    assert "قبل الرسوم" in body["costs_label_ar"]


@pytest.mark.parametrize("layer,actor_key,is_admin,channels,allowed", [
    # Direct link: anonymous opens nothing, whatever the layer.
    ("follower", None, False, frozenset({CHANNEL}), False),
    ("trader", None, False, frozenset(), False),
    ("analyst", None, False, frozenset(), False),
    ("admin", None, True, frozenset(), False),
    # Stranger: no membership -> no follower; verified member -> follower only.
    ("follower", "stranger", False, frozenset(), False),
    ("follower", "stranger", False, frozenset({CHANNEL}), True),
    ("follower", "stranger", False, frozenset({OTHER_CHANNEL}), True),
    ("follower", "stranger", False, frozenset({-100555}), False),
    ("trader", "stranger", False, frozenset({CHANNEL}), False),
    ("analyst", "stranger", False, frozenset({CHANNEL}), False),
    ("admin", "stranger", False, frozenset({CHANNEL}), False),
    # Own-trade holder without membership: own layer only, never follower.
    ("follower", "trader", False, frozenset(), False),
    ("follower", "trader", False, frozenset({CHANNEL}), True),
    ("trader", "trader", False, frozenset(), True),
    ("analyst", "trader", False, frozenset({CHANNEL}), False),
    ("admin", "trader", False, frozenset({CHANNEL}), False),
    ("trader", "other", False, frozenset(), True),
    # Owning analyst: follower + analyst without membership proof.
    ("follower", "analyst", False, frozenset(), True),
    ("analyst", "analyst", False, frozenset(), True),
    ("trader", "analyst", False, frozenset(), False),
    ("admin", "analyst", False, frozenset(), False),
    # Admin: follower + admin.
    ("follower", "admin", True, frozenset(), True),
    ("admin", "admin", True, frozenset(), True),
    ("analyst", "admin", True, frozenset(), False),
])
def test_direct_link_access_matrix(db_session, people, record, layer, actor_key,
                                   is_admin, channels, allowed):
    actor = people[actor_key] if actor_key else None
    if not allowed:
        with pytest.raises(RecordLayerRefused) as refused:
            read_recommendation_record(db_session, "REC-E-FIXTURE", layer=layer,
                                       actor=actor, is_admin=is_admin,
                                       authorized_channels=channels)
        # One neutral message: unknown and unauthorized read identically.
        assert "غير متاح لهذا الحساب أو رابطه غير صحيح" in refused.value.message_ar
        assert not hasattr(refused.value, "record")
        return
    out = read_recommendation_record(db_session, "REC-E-FIXTURE", layer=layer,
                                     actor=actor, is_admin=is_admin,
                                     authorized_channels=channels)
    assert out["layer"] == layer
    assert layer in [row["id"] for row in out["layers_available"]]


def test_unpublished_record_opens_for_owner_only(db_session, people, record):
    # Remove the actual-publication proof: membership of the named channel
    # no longer opens the follower layer; the owner still reads their own.
    for row in db_session.query(PublishedMessage).all():
        db_session.delete(row)
    db_session.flush()
    with pytest.raises(RecordLayerRefused):
        read_recommendation_record(db_session, "REC-E-FIXTURE",
                                   actor=people["stranger"],
                                   authorized_channels=frozenset({CHANNEL}))
    out = read_recommendation_record(db_session, "REC-E-FIXTURE",
                                     actor=people["analyst"])
    assert out["record"]["deleted_channel_notices"] == []


def test_trader_layer_is_only_own_trade(db_session, people, record):
    out = read_recommendation_record(db_session, "REC-E-FIXTURE", layer="trader",
                                     actor=people["trader"])
    assert out["record"]["remaining"] == "75%"
    assert out["record"]["result"]["value_pct"] == "+1.25%"
    assert "9.99" not in json.dumps(out) and "40%" not in json.dumps(out)
    assert "قبل الرسوم" in out["record"]["costs_label_ar"]


def test_analyst_layer_own_channels_and_alarms_only(db_session, people, record):
    out = read_recommendation_record(db_session, "REC-E-FIXTURE", layer="analyst",
                                     actor=people["analyst"])
    texts = [a["text"] for a in out["record"]["alarms"]]
    assert texts == ["⚠️ إنذار المحلل"]
    assert "السري" not in json.dumps(out, ensure_ascii=False)
    assert out["record"]["channels"][0]["delivery_label_ar"] == "أُرسلت إلى القناة"
    assert "التصحيح الموثق" in out["record"]["correction_tools_ar"]


def test_admin_layer_whole_record_and_unknown_ref_neutral(db_session, people, record):
    out = read_recommendation_record(db_session, "REC-E-FIXTURE", layer="admin",
                                     actor=people["admin"], is_admin=True)
    assert out["record"]["events"] and out["record"]["deliveries"]
    assert "DO_NOT_LEAK" not in json.dumps(out, ensure_ascii=False)
    # Unknown and shadow are the same neutral None as unauthorized.
    assert read_recommendation_record(db_session, "REC-NOPE",
                                      actor=people["admin"], is_admin=True) is None
    record.is_shadow = True
    db_session.flush()
    assert read_recommendation_record(db_session, "REC-E-FIXTURE",
                                      actor=people["admin"], is_admin=True) is None


@pytest.mark.parametrize("text,kind", [
    ("✅ TP1 تحقّق الهدف\nالحصة: 25%\nالمتبقي: 75%", "target"),
    ("🏁 الهدف الأخير تحقّق وأُغلقت التوصية", "final_target"),
    ("🛑 أُغلقت التوصية عند الوقف", "stop"),
    ("🔁 فُعّل الوقف المتحرك", "trailing_stop"),
    ("🏁 أُغلقت التوصية", "close"),
    ("▶️ تفعّلت التوصية", "activation"),
    ("🚫 أُلغيت التوصية قبل التفعيل", "cancellation"),
    ("✂️ إغلاق جزئي يدوي", "partial"),
])
def test_alert_classification_every_c_kind(text, kind):
    assert classify_alert("FOLLOWER_NOTICE", {}, text)[0] == kind


def test_alerts_centre_share_remaining_failure_and_real_read_at(db_session, people, record):
    rows = [
        ("FOLLOWER_NOTICE", "SENT", "✅ TP1 تحقّق الهدف\nالحصة: 25%\nالمتبقي: 75%\nالنتيجة: +1.25%\n🆔 REC-E-FIXTURE"),
        ("FOLLOWER_NOTICE", "FAILED", "🛑 أُغلقت التوصية عند الوقف"),
        ("FOLLOWER_NOTICE", "SENT", "قديم مستبدل"),
    ]
    for index, (operation, status, text) in enumerate(rows):
        db_session.add(PublicationDelivery(
            recommendation_id=record.id, telegram_channel_id=TRADER_TG,
            operation=operation, status=status, idempotency_key=f"e:alert:{index}",
            created_at=AT, sent_at=AT if status == "SENT" else None,
            last_error="SUPERSEDED_BY_NEWER_EVENT" if index == 2 else None,
            payload_json={"text": text}))
    db_session.flush()
    out = read_personal_alert_receipts(db_session, people["trader"])
    assert out["schema_version"] == "personal-alerts.2"
    assert out["coverage"]["read_receipt_available"] is True
    items = out["items"]
    assert len(items) == 2  # superseded row excluded
    target = next(i for i in items if i["kind"] == "target")
    assert target["share"] == "25%" and target["remaining"] == "75%"
    assert target["result_pct"] == "+1.25%" and target["read_at"] is None
    assert "🆔" not in (target["detail"] or "")
    failed = next(i for i in items if i["kind"] == "stop")
    assert failed["failed"] is True and failed["failure_step_ar"]
    # Another account cannot stamp this recipient's read action.
    assert mark_personal_alert_read(db_session, people["other"], target["alert_id"]) is None
    # The stamp's scope is the list's scope, never wider: a superseded row
    # and a non-alert operation addressed to the same recipient (a private
    # CREATE card) cannot be stamped through the alerts centre.
    superseded = db_session.query(PublicationDelivery).filter_by(
        idempotency_key="e:alert:2").one()
    assert mark_personal_alert_read(db_session, people["trader"], superseded.id) is None
    private_card = PublicationDelivery(
        recommendation_id=record.id, telegram_channel_id=TRADER_TG,
        operation="CREATE", status="SENT", idempotency_key="e:alert:card",
        created_at=AT, sent_at=AT, payload_json={"text": "بطاقة خاصة"})
    db_session.add(private_card)
    db_session.flush()
    assert mark_personal_alert_read(db_session, people["trader"], private_card.id) is None
    db_session.refresh(private_card)
    assert private_card.read_at is None
    marked = mark_personal_alert_read(db_session, people["trader"], target["alert_id"])
    assert marked["read_at"]
    again = mark_personal_alert_read(db_session, people["trader"], target["alert_id"])
    assert again["read_at"] == marked["read_at"]  # stamped once
    reread = read_personal_alert_receipts(db_session, people["trader"])["items"]
    assert next(i for i in reread if i["alert_id"] == target["alert_id"])["read_at"] == marked["read_at"]


def test_analyst_workspace_publications_with_size_events_no_followers(db_session, people, record):
    out = read_analyst_workspace(db_session, people["analyst"])
    assert out["drafts"] == []
    assert len(out["publications"]) == 1
    pub = out["publications"][0]
    assert pub["public_ref"] == "REC-E-FIXTURE" and pub["remaining"]
    assert pub["latest_events"] and "قبل الرسوم" in pub["costs_label_ar"]
    assert "9.99" not in json.dumps(out) and "USR-E" not in json.dumps(out)


def test_channel_record_button_stays_on_working_bot(monkeypatch):
    # Even with a configured Web origin and a record ref, the button keeps
    # the working bot destination until the Web record's authorized
    # private-channel access is proven live; it never replaces it early.
    from capitalguard.interfaces.telegram import keyboards
    monkeypatch.setattr(keyboards.settings, "TELEGRAM_WEB_APP_URL", "https://web.example")
    for kwargs in ({"record_ref": "REC-E-FIXTURE"},
                   {"record_ref": "REC-E-FIXTURE", "scalar_delivery_id": 42},
                   {"record_ref": "REC-E-FIXTURE", "channel_id": CHANNEL, "message_id": 11}):
        keyboard = public_channel_keyboard(7, "cg_bot", **kwargs)
        buttons = [b for row in keyboard.inline_keyboard for b in row]
        record_buttons = [b for b in buttons if "سجل التوصية" in b.text]
        assert record_buttons
        assert record_buttons[0].url.startswith("https://t.me/cg_bot?start=analysis_")
        assert "/record/" not in record_buttons[0].url


def test_target_shares_below_100_publish_with_declared_remainder():
    from capitalguard.domain.value_objects import close_percent_total_is_valid
    assert close_percent_total_is_valid(
        [{"price": "1950", "close_percent": 25}, {"price": "1900", "close_percent": 25}])
    assert close_percent_total_is_valid([{"price": "1950", "close_percent": 100}])
    assert not close_percent_total_is_valid(
        [{"price": "1950", "close_percent": 60}, {"price": "1900", "close_percent": 60}])


def test_final_target_keeps_declared_remainder_open(db_session, people, record, monkeypatch):
    """Owner contract: shares 25+25 leave a declared 50% remainder that
    stays open after TP2 — exactly what the signed review and the record
    promise. Even a legacy CLOSE_AT_FINAL_TP row must not auto-close it."""
    import asyncio
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, MagicMock

    from capitalguard.application.services import lifecycle_service as lifecycle_module
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import ExitStrategyEnum, RecommendationStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    record.status = RecommendationStatusEnum.ACTIVE
    record.exit_strategy = ExitStrategyEnum.CLOSE_AT_FINAL_TP
    record.open_size_percent = Decimal("75")  # TP1's 25% already closed
    db_session.flush()

    @contextmanager
    def same_session():
        yield db_session

    monkeypatch.setattr(lifecycle_module, "session_scope", same_session)
    service = LifecycleService(RecommendationRepository(), MagicMock())
    service.notify_reply = AsyncMock()
    service._commit_and_dispatch = AsyncMock()

    calls = []
    async def partial(rec_id, analyst_uid, percent, price, session, **kwargs):
        calls.append(("partial", percent))
        record.open_size_percent = Decimal("50")

    async def close(rec_id, analyst_uid, price, session, reason, **kwargs):
        calls.append(("close", reason))
        assert reason == "AUTO_FINAL"
        record.status = RecommendationStatusEnum.CLOSED
        record.open_size_percent = Decimal("0")

    service.partial_close_async = partial
    service.close_recommendation_async = close
    result = asyncio.run(service.process_tp_hit_event(record.id, 2, Decimal("1900")))
    assert calls == [("partial", Decimal("25.0"))], (result, calls, record.status, record.exit_strategy)
    assert record.status == RecommendationStatusEnum.ACTIVE
    assert record.open_size_percent == Decimal("50")


def test_record_endpoint_neutral_for_anonymous_unknown_and_non_member(db_session, people, record, monkeypatch):
    """Direct-link matrix at the HTTP boundary: anonymous, unknown ref and
    non-member of the private publication channel share one neutral 404;
    a verified member opens the follower layer."""
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fastapi import HTTPException, Request

    from capitalguard.interfaces.api.routers import webapp

    monkeypatch.setattr(webapp.settings, "API_KEY", "test-service-key")
    monkeypatch.setattr(webapp, "independent_read_session",
                        lambda: nullcontext(db_session))

    async def direct(request, fn, *args):
        return fn(*args)

    monkeypatch.setattr(webapp, "run_workspace_db_read", direct)

    class Bot:
        async def get_chat_member(self, chat_id, user_id):
            member = user_id == STRANGER_TG and chat_id == CHANNEL
            return SimpleNamespace(
                user=SimpleNamespace(id=user_id),
                status="member" if member else "left", is_member=member)

    def request():
        req = Request({"type": "http", "headers": [
            (b"authorization", b"Bearer test-service-key")]})
        req.scope["app"] = SimpleNamespace(
            state=SimpleNamespace(ptb_app=SimpleNamespace(bot=Bot())))
        return req

    def call(ref, actor_tg):
        try:
            response = asyncio.run(webapp.get_recommendation_record(
                ref, request(), layer="follower", actor_telegram_id=actor_tg))
        except HTTPException as exc:
            return exc.status_code, exc.detail
        return response.status_code, json.loads(response.body)

    anonymous = call("REC-E-FIXTURE", 0)
    unknown = call("REC-NOPE", STRANGER_TG)
    non_member = call("REC-E-FIXTURE", OTHER_TG)
    assert anonymous == unknown == non_member
    assert anonymous[0] == 404
    assert anonymous[1]["code"] == "RECORD_NOT_AVAILABLE"
    status, body = call("REC-E-FIXTURE", STRANGER_TG)
    assert status == 200 and body["layer"] == "follower"
    assert "القناة الخاصة الأخرى" not in json.dumps(body, ensure_ascii=False)


def test_share_precision_canonical_limit_refused_before_promise():
    """One declared limit: shares are storable exactly in 0.01% units
    (open_size_percent NUMERIC(5,2) on both tables). 99.999% promising a
    0.001% remainder and intermediate 50+49.999 are refused explicitly in
    Arabic before signing; 99.95/0.05, 100 and unstated (D rule) pass.
    Prices are the fixture's realistic ETHUSDT SHORT levels."""
    from capitalguard.application.services.creation_service import (
        CreationService, RecommendationValidationError,
    )
    from capitalguard.domain.value_objects import (
        SHARE_PRECISION_REFUSAL_AR, close_percent_total_is_valid,
        targets_share_precision_error,
    )
    from capitalguard.infrastructure.db.models import Recommendation

    for model in (Recommendation, UserTrade):
        column = model.__table__.c.open_size_percent
        assert (column.type.precision, column.type.scale) == (5, 2)

    validate = CreationService.__new__(CreationService).validate_recommendation_data
    for shares in ([99.999], [50, 49.999], [33.333, 33.333, 33.334]):
        targets = [{"price": Decimal("1950"), "close_percent": share} for share in shares]
        assert targets_share_precision_error(targets) == SHARE_PRECISION_REFUSAL_AR
        assert not close_percent_total_is_valid(targets)
        with pytest.raises(RecommendationValidationError, match="0.01"):
            validate("SHORT", Decimal("2000"), Decimal("2050"), targets)
    for shares in ([99.95], [100], [25, None], [50, 49.99]):
        targets = [{"price": Decimal("1950"), "close_percent": share} for share in shares]
        assert targets_share_precision_error(targets) is None
        assert close_percent_total_is_valid(targets)
        validate("SHORT", Decimal("2000"), Decimal("2050"), targets)


def test_final_target_995_remainder_reloads_open(db_session, people, record, monkeypatch):
    """99.95% written share: after the final target the declared 0.05%
    remainder is stored and reloaded open, never rounded to 0.00."""
    import asyncio
    from contextlib import contextmanager
    from unittest.mock import AsyncMock, MagicMock

    from capitalguard.application.services import lifecycle_service as lifecycle_module
    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.infrastructure.db.models import (
        ExitStrategyEnum, Recommendation, RecommendationStatusEnum,
    )
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    record.status = RecommendationStatusEnum.ACTIVE
    record.exit_strategy = ExitStrategyEnum.CLOSE_AT_FINAL_TP
    record.targets = [{"price": "1950", "close_percent": 99.95}]
    record.open_size_percent = Decimal("100")
    db_session.flush()

    @contextmanager
    def same_session():
        yield db_session

    monkeypatch.setattr(lifecycle_module, "session_scope", same_session)
    service = LifecycleService(RecommendationRepository(), MagicMock())
    service.notify_reply = AsyncMock()
    service._commit_and_dispatch = AsyncMock()

    async def partial(rec_id, analyst_uid, percent, price, session, **kwargs):
        record.open_size_percent = Decimal("100") - percent

    async def close(rec_id, analyst_uid, price, session, reason, **kwargs):
        raise AssertionError(f"declared 0.05% remainder must not close ({reason})")

    service.partial_close_async = partial
    service.close_recommendation_async = close
    asyncio.run(service.process_tp_hit_event(record.id, 1, Decimal("1950")))
    db_session.flush()
    db_session.expire_all()
    reloaded = db_session.get(Recommendation, record.id)
    assert reloaded.status == RecommendationStatusEnum.ACTIVE
    assert reloaded.open_size_percent == Decimal("0.05")


def test_trader_layer_router_independent_of_telegram_membership(
        db_session, people, record, monkeypatch):
    """Direct ?layer=trader through the real router: owning the trade
    authorizes it even when Telegram membership is unprovable, while the
    follower layer stays neutral-closed in the same conditions."""
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fastapi import HTTPException, Request

    from capitalguard.interfaces.api.routers import webapp

    monkeypatch.setattr(webapp.settings, "API_KEY", "test-service-key")
    monkeypatch.setattr(webapp, "independent_read_session",
                        lambda: nullcontext(db_session))

    async def direct(request, fn, *args):
        return fn(*args)

    monkeypatch.setattr(webapp, "run_workspace_db_read", direct)

    class Bot:
        async def get_chat_member(self, chat_id, user_id):
            raise OSError("telegram unreachable")

    def request():
        req = Request({"type": "http", "headers": [
            (b"authorization", b"Bearer test-service-key")]})
        req.scope["app"] = SimpleNamespace(
            state=SimpleNamespace(ptb_app=SimpleNamespace(bot=Bot())))
        return req

    def call(layer, actor_tg):
        try:
            response = asyncio.run(webapp.get_recommendation_record(
                "REC-E-FIXTURE", request(), layer=layer,
                actor_telegram_id=actor_tg))
        except HTTPException as exc:
            return exc.status_code, exc.detail
        return response.status_code, json.loads(response.body)

    status, body = call("trader", TRADER_TG)
    assert status == 200 and body["layer"] == "trader"
    assert body["record"]["remaining"] == "75%"
    status, detail = call("follower", TRADER_TG)
    assert status == 404 and detail["code"] == "RECORD_NOT_AVAILABLE"
    status, detail = call("trader", STRANGER_TG)
    assert status == 404 and detail["code"] == "RECORD_NOT_AVAILABLE"


def test_share_precision_refused_before_signing_and_on_edit(db_session, people, record):
    """Multi-target boundary: 33.33+33.33+33.33 (declared 0.01% remainder)
    signs and edits; any finer share is refused before a preview token
    exists and on target edit, with the Arabic limit, nothing stored."""
    import asyncio
    from unittest.mock import MagicMock

    from capitalguard.application.services.lifecycle_service import LifecycleService
    from capitalguard.domain.preview_binding import (
        PreviewBindingError, bind_analyst_preview,
    )
    from capitalguard.domain.value_objects import SHARE_PRECISION_REFUSAL_AR
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    def recommendation(shares):
        return {"asset": "ETHUSDT", "side": "SHORT", "market": "Futures",
                "order_type": "LIMIT", "entry": "2000", "stop_loss": "2050",
                "targets": [{"price": str(1950 - 50 * i), "close_percent": share}
                            for i, share in enumerate(shares)],
                "notes": "", "leverage_x": 5, "target_channel_ids": [CHANNEL]}

    preview = {"entry": "2000", "order_type": "LIMIT"}
    envelope = bind_analyst_preview("test-secret", ANALYST_TG,
                                    recommendation([33.33, 33.33, 33.33]), preview)
    assert envelope["preview_token"]
    for shares in ([99.999], [50, 49.999], [33.333, 33.333, 33.334], [0.001, 99.99]):
        with pytest.raises(PreviewBindingError) as exc:
            bind_analyst_preview("test-secret", ANALYST_TG, recommendation(shares), preview)
        assert str(exc.value) == SHARE_PRECISION_REFUSAL_AR

    service = LifecycleService(RecommendationRepository(), MagicMock())
    before = record.targets
    with pytest.raises(ValueError) as exc:
        asyncio.run(service.update_targets_for_user_async(
            record.id, str(ANALYST_TG),
            [{"price": "1950", "close_percent": 99.999}], db_session))
    assert str(exc.value) == SHARE_PRECISION_REFUSAL_AR
    db_session.expire_all()
    assert db_session.get(type(record), record.id).targets == before


def test_open_size_writers_quantize_to_stored_scale(db_session, people, record):
    """Every subtraction writer stores the NUMERIC(5,2) value itself: a
    legacy finer share can never leave ACTIVE 0.001 in memory over a
    stored 0.00 — the staged open size is the stored 0.00 and the dust
    close then owns the terminal state. Valid 0.01-unit shares subtract
    exactly (33.33 x3 leaves the declared 0.01)."""
    from unittest.mock import MagicMock

    from capitalguard.application.services.lifecycle_service import (
        LifecycleService, _stored_open_size,
    )
    from capitalguard.domain.value_objects import dust_close_applies
    from capitalguard.infrastructure.db.models import RecommendationStatusEnum
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    assert _stored_open_size(Decimal("0.001")) == Decimal("0.00")
    assert _stored_open_size(Decimal("0.005")) == Decimal("0.01")  # PG tie away from zero

    record.status = RecommendationStatusEnum.ACTIVE
    record.targets = [{"price": "1950", "close_percent": 99.999}]
    record.open_size_percent = Decimal("100")
    db_session.flush()
    actual, _pnl, _data = LifecycleService._stage_recommendation_partial(
        db_session, record, Decimal("99.999"), Decimal("1950"), mode="AUTO")
    assert actual == Decimal("99.999")
    assert record.open_size_percent == Decimal("0.00")
    assert dust_close_applies(record.open_size_percent, record.targets)

    record.targets = [{"price": "1950", "close_percent": 33.33},
                      {"price": "1900", "close_percent": 33.33},
                      {"price": "1850", "close_percent": 33.33}]
    record.open_size_percent = Decimal("100")
    for _ in range(3):
        LifecycleService._stage_recommendation_partial(
            db_session, record, Decimal("33.33"), Decimal("1950"), mode="AUTO")
    assert record.open_size_percent == Decimal("0.01")
    assert not dust_close_applies(record.open_size_percent, record.targets)
    db_session.flush()
    db_session.expire_all()
    reloaded = db_session.get(type(record), record.id)
    assert reloaded.open_size_percent == Decimal("0.01")
    assert reloaded.status == RecommendationStatusEnum.ACTIVE
