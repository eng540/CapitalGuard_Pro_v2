"""G acceptance drill: owner-only designed failure injection.

Injected bound-crossing rows alarm through the real sweep/classify/
group/deliver pipeline, labelled as a drill, never due for delivery,
reversible by cleanup or expiry; non-owner is refused explicitly.
"""
import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from capitalguard.application.services import owner_operations as ops
from capitalguard.infrastructure.db.models import PublicationDelivery

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
ADMIN = 424242
RAW = re.compile(r"SYSTEM ALERT|SHA256|PROCESSING|PENDING|RETRY|"
                 r"delivery_id|idempotency|hash|[0-9a-f]{32,}")


def _alarms(db_session):
    # Incident alarms only; the sweep's periodic summary is separate.
    return [a for a in (db_session.query(PublicationDelivery)
                        .filter_by(operation="DELIVERY_ALERT",
                                   telegram_channel_id=ADMIN)
                        .order_by(PublicationDelivery.id).all())
            if (a.payload_json or {}).get("ops_kind")]


def _drill_rows(db_session):
    return [r for r in db_session.query(PublicationDelivery).all()
            if (r.payload_json or {}).get("ops_drill_row")]


def test_accumulated_drill_alarms_immediate_labelled_never_due(db_session):
    result = ops.inject_drill(db_session, "accumulated", now=NOW, admin_id=ADMIN)
    assert result["ok"]
    rows = _drill_rows(db_session)
    assert len(rows) == 1
    # Real bound-crossing row, but never claimable by the outbox worker
    # (due time 30 days out) and bound to no recommendation/channel.
    assert rows[0].next_attempt_at.replace(tzinfo=timezone.utc) > NOW + timedelta(days=29)
    assert rows[0].recommendation_id is None
    assert rows[0].telegram_channel_id == ops.DRILL_CHANNEL_ID
    swept = ops.sweep(db_session, now=NOW, admin_id=ADMIN,
                      price_stream_age_seconds=0, guard_age_seconds=0)
    assert swept["incidents"].get("accumulated") == "immediate"
    assert "stuck" not in swept["incidents"]  # progress recorded
    alarms = _alarms(db_session)
    assert len(alarms) == 1
    text = alarms[0].payload_json["text"]
    assert "تمرين قبول مصمم" in text and "إنذار تشغيلي" in text
    assert "الأثر:" in text and "منذ متى:" in text and "الإجراء:" in text
    assert alarms[0].payload_json["ops_drill"] is True
    assert not RAW.search(text)


def test_stuck_drill_alarms_stuck_and_cleanup_reverses(db_session):
    assert ops.inject_drill(db_session, "stuck", now=NOW, admin_id=ADMIN)["ok"]
    swept = ops.sweep(db_session, now=NOW, admin_id=ADMIN,
                      price_stream_age_seconds=0, guard_age_seconds=0)
    assert swept["incidents"].get("stuck") == "immediate"
    texts = [a.payload_json["text"] for a in _alarms(db_session)]
    assert any("عنصر عالق في أول الطابور" in t and "تمرين قبول" in t
               for t in texts)
    assert all(not RAW.search(t) for t in texts)
    # Cleanup removes the injected row; the alarm record stays.
    result = ops.inject_drill(db_session, "cleanup", now=NOW, admin_id=ADMIN)
    assert result == {"ok": True, "kind": "cleanup", "cleaned": 1}
    assert _drill_rows(db_session) == []
    assert _alarms(db_session)  # record never deleted


def test_price_stream_drill_and_hour_grouping(db_session):
    result = ops.inject_drill(db_session, "price_stream", now=NOW, admin_id=ADMIN)
    assert result["ok"] and result["enqueue"].get("price_stream") == "immediate"
    text = _alarms(db_session)[0].payload_json["text"]
    assert "تعطل بث السعر" in text and "تمرين قبول" in text
    assert "الأثر:" in text and "منذ متى:" in text and "الإجراء:" in text
    assert not RAW.search(text)
    # A distinct accumulated fact inside the hour groups, not re-alarms.
    ops.inject_drill(db_session, "accumulated", now=NOW, admin_id=ADMIN)
    first = ops.sweep(db_session, now=NOW, admin_id=ADMIN,
                      price_stream_age_seconds=0, guard_age_seconds=0)
    assert first["incidents"].get("accumulated") == "immediate"
    ops.inject_drill(db_session, "accumulated",
                     now=NOW + timedelta(minutes=10), admin_id=ADMIN)
    second = ops.sweep(db_session, now=NOW + timedelta(minutes=10),
                       admin_id=ADMIN, price_stream_age_seconds=0,
                       guard_age_seconds=0)
    assert second["incidents"].get("accumulated") == "grouped"
    grouped = ops.grouped_summaries_due(
        db_session, now=NOW + timedelta(hours=2), admin_id=ADMIN)
    assert "accumulated" in grouped
    summaries = [a for a in _alarms(db_session)
                 if (a.payload_json or {}).get("ops_summary")]
    assert summaries and "مجمع" in summaries[0].payload_json["text"]
    assert "تمرين قبول" in summaries[0].payload_json["text"]


def test_expired_drill_row_self_removes_without_alarm(db_session):
    ops.inject_drill(db_session, "accumulated", now=NOW, admin_id=ADMIN)
    later = NOW + timedelta(seconds=ops.DRILL_TTL_SECONDS + 1)
    swept = ops.sweep(db_session, now=later, admin_id=ADMIN,
                      price_stream_age_seconds=0, guard_age_seconds=0)
    assert "accumulated" not in swept["incidents"]
    assert _drill_rows(db_session) == []
    assert _alarms(db_session) == []


def test_drill_requires_admin_and_known_kind(db_session, monkeypatch):
    monkeypatch.setattr(ops, "_admin_id", lambda: None)
    assert ops.inject_drill(db_session, "accumulated", now=NOW) == {
        "ok": False, "reason": "no_admin"}
    assert ops.inject_drill(db_session, "bogus", now=NOW,
                            admin_id=ADMIN) == {"ok": False, "reason": "unknown_kind"}
    assert _drill_rows(db_session) == []


def test_non_owner_command_refused_explicitly(monkeypatch):
    from capitalguard.interfaces.telegram import admin_commands as ac
    monkeypatch.setattr(ac.settings, "TELEGRAM_ADMIN_CHAT_ID", str(ADMIN),
                        raising=False)
    message = SimpleNamespace(reply_html=AsyncMock())
    update = SimpleNamespace(
        message=message,
        effective_chat=SimpleNamespace(id=999, type="private"),
        effective_user=SimpleNamespace(id=999))
    context = SimpleNamespace(args=["accumulated"])
    asyncio.run(ac.ops_drill_cmd(update, context))
    message.reply_html.assert_awaited_once()
    refusal = message.reply_html.await_args.args[0]
    assert "مالك النظام وحده" in refusal


def test_drill_rows_never_enter_delivery_path(db_session, monkeypatch):
    """Live 2026-12-26 leak: the outbox maintenance edit-bound scan
    turned the accumulated drill UPDATE row into a real REPLACE
    delivery to the synthetic destination; it exhausted 5 attempts
    (IntegrityError, no recommendation) and raised an unlabelled
    exhaustion alarm. The worker must leave drill rows untouched:
    no replacement, no send, no delivery alarm, status unchanged."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from capitalguard.application.services import publication_outbox_service as pub
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.repository import RecommendationRepository

    @contextmanager
    def _scope(session):
        yield session

    monkeypatch.setattr(pub, "session_scope", lambda: _scope(db_session))
    notifier = MagicMock()
    notifier.post_to_channel = AsyncMock(return_value=(ops.DRILL_CHANNEL_ID, 1))
    notifier.edit_recommendation_card_by_ids = AsyncMock(return_value=True)
    notifier.delete_channel_message = AsyncMock(return_value=True)
    notifier.send_private_text = AsyncMock(return_value=(ADMIN, 1))
    outbox = PublicationOutboxService(RecommendationRepository(), notifier)

    now = datetime.now(timezone.utc)
    assert ops.inject_drill(db_session, "accumulated", now=now,
                            admin_id=ADMIN)["ok"]
    db_session.commit()
    # The real worker pass: maintenance + due collection + delivery.
    assert asyncio.run(outbox.process_due_once()) == 0
    drill = _drill_rows(db_session)
    assert len(drill) == 1
    assert drill[0].status == "RETRY"  # not EDIT_BOUND_REPLACED
    assert drill[0].attempts == 1
    assert db_session.query(PublicationDelivery).filter_by(
        operation="REPLACE").all() == []
    assert db_session.query(PublicationDelivery).filter(
        PublicationDelivery.telegram_channel_id == ops.DRILL_CHANNEL_ID,
        PublicationDelivery.operation != "UPDATE").all() == []
    notifier.post_to_channel.assert_not_awaited()
    notifier.edit_recommendation_card_by_ids.assert_not_awaited()

    # Same for the stuck drill row (oldest-queue shape): no predecessor
    # delete, no send, and cleanup then removes exactly the drill row.
    assert ops.inject_drill(db_session, "stuck", now=now,
                            admin_id=ADMIN)["ok"]
    db_session.commit()
    assert asyncio.run(outbox.process_due_once()) == 0
    notifier.delete_channel_message.assert_not_awaited()
    result = ops.inject_drill(db_session, "cleanup", now=now, admin_id=ADMIN)
    assert result == {"ok": True, "kind": "cleanup", "cleaned": 1}
    assert _drill_rows(db_session) == []
    # No exhaustion alarm was ever raised about a drill row.
    alarms = db_session.query(PublicationDelivery).filter_by(
        operation="DELIVERY_ALERT").all()
    assert all((a.payload_json or {}).get("alarm_kind") != "exhausted"
               for a in alarms)


def test_cleanup_removes_derived_drill_destination_residue(db_session):
    """A delivery row already derived onto the synthetic drill
    destination (the live REPLACE residue) is drill residue: cleanup
    removes it, while the owner's alarm record stays."""
    residue = PublicationDelivery(
        recommendation_id=None, user_trade_id=None,
        telegram_channel_id=ops.DRILL_CHANNEL_ID, operation="REPLACE",
        status="FAILED", attempts=5, last_error="IntegrityError",
        idempotency_key="recommendation:None:channel:-100999000111:"
                        "operation:REPLACE:event:replace:12",
        payload_json={"priority": 1, "replace_reason": "edit_bound",
                      "confirmed_failures": 5},
        next_attempt_at=NOW, created_at=NOW, updated_at=NOW)
    db_session.add(residue)
    db_session.flush()
    result = ops.inject_drill(db_session, "cleanup", now=NOW, admin_id=ADMIN)
    assert result == {"ok": True, "kind": "cleanup", "cleaned": 1}
    assert db_session.query(PublicationDelivery).filter_by(
        telegram_channel_id=ops.DRILL_CHANNEL_ID).all() == []
