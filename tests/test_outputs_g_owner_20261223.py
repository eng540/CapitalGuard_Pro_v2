"""Outputs G acceptance: injected bound-crossing failure, stuck oldest
queue item, price-stream outage — immediate Arabic alarm, one-hour
grouping, no fingerprint/raw fields; isolation and non-owner refusal."""
import re
from datetime import datetime, timedelta, timezone

from capitalguard.application.services import owner_operations as ops
from capitalguard.infrastructure.db.models import (
    Channel, PublicationDelivery, User,
)
from capitalguard.interfaces.telegram import private_face as pf

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
ADMIN = 424242
RAW = re.compile(r"SYSTEM ALERT|SHA256|AUTO_TRADE|R5|PROCESSING|PENDING|RETRY|"
                 r"delivery_id|idempotency|hash|[0-9a-f]{32,}")


def _row(db_session, *, operation="REPLY", status="RETRY", age_seconds=0,
         attempts=1, payload=None, channel=-1001, key=None, updated_age=None):
    created = NOW - timedelta(seconds=age_seconds)
    row = PublicationDelivery(
        recommendation_id=None, user_trade_id=None, telegram_channel_id=channel,
        operation=operation, status=status,
        idempotency_key=key or f"g-test:{operation}:{status}:{age_seconds}:{attempts}:{channel}",
        attempts=attempts, payload_json=payload or {},
        next_attempt_at=NOW, created_at=created,
        updated_at=NOW - timedelta(seconds=updated_age if updated_age is not None else age_seconds))
    db_session.add(row); db_session.flush()
    return row


def test_accumulated_bounds_edit_publish_processing_and_exhausted():
    edit = {"operation": "UPDATE", "status": "RETRY", "attempts": 2,
            "created_at": NOW - timedelta(hours=1), "updated_at": NOW,
            "payload_json": {"first_failed_at": (NOW - timedelta(seconds=601)).isoformat()}}
    assert ops.classify_delivery(edit, now=NOW).kind == "accumulated"
    edit["payload_json"] = {"first_failed_at": (NOW - timedelta(seconds=599)).isoformat()}
    assert ops.classify_delivery(edit, now=NOW) is None
    publish = {"operation": "REPLY", "status": "PENDING", "attempts": 1,
               "created_at": NOW - timedelta(seconds=121), "updated_at": NOW, "payload_json": {}}
    assert ops.classify_delivery(publish, now=NOW).kind == "accumulated"
    processing = {"operation": "CREATE", "status": "PROCESSING", "attempts": 1,
                  "created_at": NOW - timedelta(hours=2),
                  "updated_at": NOW - timedelta(seconds=601), "payload_json": {}}
    assert ops.classify_delivery(processing, now=NOW).kind == "accumulated"
    exhausted = {"operation": "REPLY", "status": "FAILED", "attempts": 5,
                 "created_at": NOW - timedelta(minutes=5), "updated_at": NOW,
                 "payload_json": {"confirmed_failures": 5}}
    assert ops.classify_delivery(exhausted, now=NOW).kind == "exhausted"


def test_stuck_oldest_no_progress_retry_after_inside_bound_not_stuck():
    stuck = {"operation": "REPLY", "status": "PENDING", "attempts": 0,
             "created_at": NOW - timedelta(seconds=300),
             "updated_at": NOW - timedelta(seconds=300),
             "next_attempt_at": NOW - timedelta(seconds=300), "payload_json": {}}
    assert ops.classify_queue([stuck], now=NOW).kind == "stuck"
    # Retry-After respected inside the publish bound: not stuck.
    waiting = {**stuck, "attempts": 1, "last_error": "TELEGRAM_RETRY_AFTER",
               "created_at": NOW - timedelta(seconds=60),
               "updated_at": NOW - timedelta(seconds=30),
               "next_attempt_at": NOW + timedelta(seconds=60)}
    assert ops.classify_queue([waiting], now=NOW) is None
    # Progress recorded: accumulated territory, not stuck.
    progressed = {**stuck, "attempts": 2, "updated_at": NOW - timedelta(seconds=10)}
    assert ops.classify_queue([progressed], now=NOW) is None


def test_sweep_immediate_arabic_alarm_grouping_hour_no_raw(db_session):
    _row(db_session, operation="REPLY", status="RETRY", age_seconds=300, attempts=2)
    result = ops.sweep(db_session, now=NOW, admin_id=ADMIN, price_stream_age_seconds=900)
    assert result["incidents"].get("accumulated") == "immediate"
    assert result["incidents"].get("price_stream") == "immediate"
    alarms = (db_session.query(PublicationDelivery)
              .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all())
    texts = [(a.payload_json or {}).get("text", "") for a in alarms]
    joined = "\n".join(texts)
    assert "إنذار تشغيلي" in joined and "الأثر:" in joined and "منذ متى:" in joined
    assert "الإجراء:" in joined and "بتوقيت عدن" in joined
    assert not RAW.search(joined)
    # Repeat inside the hour: grouped, no second immediate alarm.
    result2 = ops.sweep(db_session, now=NOW + timedelta(minutes=10), admin_id=ADMIN,
                        price_stream_age_seconds=1500)
    assert result2["incidents"].get("accumulated") == "grouped"
    first = next(a for a in alarms if (a.payload_json or {}).get("ops_kind") == "accumulated")
    assert (first.payload_json or {}).get("ops_grouped_count", 0) >= 1
    # After the hour: one grouped summary.
    grouped = ops.grouped_summaries_due(db_session, now=NOW + timedelta(hours=2), admin_id=ADMIN)
    assert "accumulated" in grouped
    summaries = [a for a in db_session.query(PublicationDelivery)
                 .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
                 if (a.payload_json or {}).get("ops_summary")]
    assert summaries and "مجمع" in summaries[0].payload_json["text"]
    assert not RAW.search(summaries[0].payload_json["text"])


def test_periodic_summary_scheduled_once_per_interval(db_session):
    assert ops.maybe_enqueue_periodic_summary(db_session, now=NOW, admin_id=ADMIN) is True
    assert ops.maybe_enqueue_periodic_summary(
        db_session, now=NOW + timedelta(hours=1), admin_id=ADMIN) is False
    rows = [a for a in db_session.query(PublicationDelivery)
            .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
            if (a.payload_json or {}).get("ops_periodic_summary")]
    assert len(rows) == 1 and "ملخص تشغيلي دوري" in rows[0].payload_json["text"]


def test_channel_projection_coexistence_provider_and_isolation(db_session):
    owner_a = User(telegram_user_id=111, user_type="ANALYST", is_active=True)
    owner_b = User(telegram_user_id=222, user_type="ANALYST", is_active=True)
    db_session.add_all([owner_a, owner_b]); db_session.flush()
    db_session.add_all([
        Channel(analyst_id=owner_a.id, telegram_channel_id=-1001, title="قناة ألف", is_active=True),
        Channel(analyst_id=owner_b.id, telegram_channel_id=-1002, title="قناة باء", is_active=True)])
    db_session.flush()
    _row(db_session, operation="REPLY", status="SENT", channel=-1001, key="g:a1")
    _row(db_session, operation="REPLY", status="FAILED", channel=-1002, key="g:b1", attempts=5)
    text_a = ops.analyst_delivery_text(db_session, analyst_id=owner_a.id)
    assert "قناة ألف" in text_a and "قناة باء" not in text_a
    assert "صفقات متابع" not in text_a and "تصحيحك" in text_a
    owner_text = ops.owner_operations_text(db_session, now=NOW)
    assert "قناة ألف" in owner_text and "قناة باء" in owner_text  # one failure hides no other
    assert "إحالات متعايشة" in owner_text and "قياس المزود" in owner_text
    assert not RAW.search(owner_text)


def test_non_owner_refusal_and_backup_line_no_fingerprint():
    refusal = pf.admin_only_refusal()
    assert "مالك النظام وحده" in refusal and "الخطوة" in refusal
    line = pf.backup_line(NOW)
    assert "النسخة الاحتياطية" in line and not RAW.search(line)


def test_owner_record_read_only_full_context(db_session):
    _row(db_session, operation="POST_EDIT_ALERT", status="SENT", channel=ADMIN,
         key="g:tamper", payload={"text": "عبث: قبل كذا بعد كذا"})
    _row(db_session, operation="REPLY", status="FAILED", channel=-1001, key="g:failed",
         attempts=5, payload={"text": "نص إشعار محذوف محفوظ"})
    text = ops.owner_record_text(db_session)
    assert "السجل الداخلي الكامل" in text and "عبث: قبل كذا" in text
    assert "نص إشعار محذوف محفوظ" in text and "لا يُحذف" in text
    # Viewing deleted nothing.
    assert db_session.query(PublicationDelivery).count() == 2
