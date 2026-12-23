"""Outputs E acceptance (Core): layered record matrix, alerts centre by
user meaning with a real read action, analyst drafts/publications, and
the channel record button keeping its working bot fallback."""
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
    PublicationDelivery, RecommendationEvent, UserTrade,
)
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.keyboards import public_channel_keyboard
from tests.test_publication_outbox import _recommendation

AT = datetime(2026, 12, 23, 10, tzinfo=timezone.utc)
ANALYST_TG, TRADER_TG, OTHER_TG, ADMIN_TG = 820001, 820002, 820003, 820004


@pytest.fixture
def people(db_session):
    repo = UserRepository(db_session)
    return {
        "analyst": repo.find_or_create(telegram_id=ANALYST_TG, is_active=True, user_type=UserType.ANALYST),
        "trader": repo.find_or_create(telegram_id=TRADER_TG, is_active=True, user_type=UserType.TRADER),
        "other": repo.find_or_create(telegram_id=OTHER_TG, is_active=True, user_type=UserType.TRADER),
        "admin": repo.find_or_create(telegram_id=ADMIN_TG, is_active=True, user_type=UserType.TRADER),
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
        recommendation_id=rec.id, telegram_channel_id=-100123, operation="CREATE",
        status="SENT", idempotency_key="e:create", created_at=AT, sent_at=AT,
        payload_json={"text": "card"}))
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


def test_follower_link_holder_layer_events_before_after_deleted_notices_costs(db_session, record):
    out = read_recommendation_record(db_session, "REC-E-FIXTURE")
    assert out["layer"] == "follower"
    assert [row["id"] for row in out["layers_available"]] == ["follower"]
    assert out["timezone"] == "Asia/Aden" and "عدن" in out["timezone_label_ar"]
    body = out["record"]
    assert body["asset"] == "ETHUSDT" and body["side"] == "SHORT" and body["market"] == "Futures"
    assert body["entry"] == "2000" and body["stop_loss"] == "2050"
    assert body["targets"] == [{"n": 1, "label": "TP1", "price": "1950", "share": "25%"},
                               {"n": 2, "label": "TP2", "price": "1900", "share": "25%"}]
    # Shares below 100 stay as declared; nothing is normalised up.
    assert body["margin_risk"]["label"] == "Margin risk at Stop (theoretical)"
    assert body["margin_risk"]["value_pct"] == "+12.50%"
    edit = [e for e in body["events"] if e["is_edit"]]
    assert edit and edit[0]["before_after"] == [
        {"field_ar": "Stop Loss", "before": "2050", "after": "2020"}]
    assert "DO_NOT_LEAK" not in json.dumps(out, ensure_ascii=False)
    assert body["deleted_channel_notices"][0]["text"] == "✅ TP1 تحقّق الهدف الأول"
    assert "قبل الرسوم" in body["costs_label_ar"]


@pytest.mark.parametrize("layer,actor_key,is_admin,allowed", [
    ("follower", None, False, True), ("trader", None, False, False),
    ("analyst", None, False, False), ("admin", None, False, False),
    ("follower", "trader", False, True), ("trader", "trader", False, True),
    ("analyst", "trader", False, False), ("admin", "trader", False, False),
    ("trader", "other", False, True), ("analyst", "other", False, False),
    ("analyst", "analyst", False, True), ("trader", "analyst", False, False),
    ("admin", "analyst", False, False), ("admin", "admin", True, True),
    ("follower", "admin", True, True),
])
def test_requester_layer_matrix(db_session, people, record, layer, actor_key, is_admin, allowed):
    actor = people[actor_key] if actor_key else None
    if not allowed:
        with pytest.raises(RecordLayerRefused) as refused:
            read_recommendation_record(db_session, "REC-E-FIXTURE", layer=layer,
                                       actor=actor, is_admin=is_admin)
        assert "ليست لحسابك" in refused.value.message_ar
        assert not hasattr(refused.value, "record")
        return
    out = read_recommendation_record(db_session, "REC-E-FIXTURE", layer=layer,
                                     actor=actor, is_admin=is_admin)
    assert out["layer"] == layer
    assert layer in [row["id"] for row in out["layers_available"]]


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
    assert read_recommendation_record(db_session, "REC-NOPE") is None
    record.is_shadow = True
    db_session.flush()
    assert read_recommendation_record(db_session, "REC-E-FIXTURE") is None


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


def test_channel_record_button_web_when_ready_bot_fallback_otherwise(monkeypatch):
    from capitalguard.interfaces.telegram import keyboards
    monkeypatch.setattr(keyboards.settings, "TELEGRAM_WEB_APP_URL", "https://web.example")
    keyboard = public_channel_keyboard(7, "cg_bot", record_ref="REC-E-FIXTURE")
    buttons = [b for row in keyboard.inline_keyboard for b in row]
    record_buttons = [b for b in buttons if "سجل التوصية" in b.text]
    assert record_buttons and record_buttons[0].url == "https://web.example/record/REC-E-FIXTURE"
    monkeypatch.setattr(keyboards.settings, "TELEGRAM_WEB_APP_URL", "")
    fallback = public_channel_keyboard(7, "cg_bot", record_ref="REC-E-FIXTURE")
    urls = [b.url or "" for row in fallback.inline_keyboard for b in row]
    assert any("start=analysis_" in url for url in urls)


def test_target_shares_below_100_publish_with_declared_remainder():
    from capitalguard.domain.value_objects import close_percent_total_is_valid
    assert close_percent_total_is_valid(
        [{"price": "1950", "close_percent": 25}, {"price": "1900", "close_percent": 25}])
    assert close_percent_total_is_valid([{"price": "1950", "close_percent": 100}])
    assert not close_percent_total_is_valid(
        [{"price": "1950", "close_percent": 60}, {"price": "1900", "close_percent": 60}])
