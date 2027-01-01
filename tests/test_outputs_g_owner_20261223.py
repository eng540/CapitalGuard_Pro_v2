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
    # Polling the same unresolved facts inside the hour: neither a
    # repeat nor a second alarm.
    result2 = ops.sweep(db_session, now=NOW + timedelta(minutes=10), admin_id=ADMIN,
                        price_stream_age_seconds=1500)
    assert result2["incidents"].get("accumulated") == "known"
    # A distinct fact of the same kind inside the hour: grouped once.
    _row(db_session, operation="REPLY", status="RETRY", age_seconds=400, attempts=2,
         channel=-1002, key="g:distinct-repeat")
    result2 = ops.sweep(db_session, now=NOW + timedelta(minutes=11), admin_id=ADMIN,
                        price_stream_age_seconds=1560)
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


def test_sweep_superseded_window_parallel_channels_no_recount_after_hour(db_session):
    for i in range(500):
        _row(db_session, operation="REPLY", status="FAILED", age_seconds=10000 + i,
             attempts=5, key=f"g:superseded:{i}", payload={})
        db_session.query(PublicationDelivery).filter_by(
            idempotency_key=f"g:superseded:{i}").update({"last_error": "SUPERSEDED_BY_NEWER_EVENT"})
    _row(db_session, operation="REPLY", status="PENDING", age_seconds=121, attempts=0,
         channel=-1001, key="g:stuck-a")
    _row(db_session, operation="REPLY", status="PENDING", age_seconds=121, attempts=0,
         channel=-1002, key="g:stuck-b")
    result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
    assert result["incidents"].get("accumulated") in {"immediate", "grouped"}
    assert result["incidents"].get("stuck") in {"immediate", "grouped"}
    alarms = [a for a in db_session.query(PublicationDelivery)
              .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
              if (a.payload_json or {}).get("ops_first")]
    # Both channels preserved as distinct grouped facts, not dropped.
    grouped_keys = [k for a in alarms for k in (a.payload_json or {}).get("ops_grouped_keys") or []]
    first_keys = [(a.payload_json or {}).get("ops_incident_key") for a in alarms]
    assert len(set(first_keys + grouped_keys)) >= 3
    # Same facts after the hour: no new first alarms, one summary per kind max.
    before = len(alarms)
    ops.sweep(db_session, now=NOW + timedelta(seconds=3601), admin_id=ADMIN)
    after = [a for a in db_session.query(PublicationDelivery)
             .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
             if (a.payload_json or {}).get("ops_first")]
    assert len(after) == before
    summaries = [a for a in db_session.query(PublicationDelivery)
                 .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
                 if (a.payload_json or {}).get("ops_summary")]
    assert len(summaries) <= 2


def test_health_separate_evidence_and_unknown():
    live_loop_stale = ops.health_incidents(
        price_stream_age_seconds=900, price_stream_state="known",
        guard_age_seconds=0, guard_state="running", now=NOW)
    assert [i.kind for i in live_loop_stale] == ["price_stream"]
    cold = ops.health_incidents(
        price_stream_age_seconds=300, price_stream_state="unknown_no_tick",
        guard_age_seconds=0, guard_state="running", now=NOW)
    assert [i.kind for i in cold] == ["price_stream"]
    assert "غير معروفة" in cold[0].headline_ar
    stopped = ops.health_incidents(
        price_stream_age_seconds=900, price_stream_state="known",
        guard_age_seconds=900, guard_state="stopped", now=NOW)
    assert [i.kind for i in stopped] == ["price_stream", "stall_guard"]
    unknown = ops.health_incidents(
        price_stream_age_seconds=300, price_stream_state="unknown",
        guard_age_seconds=300, guard_state="unknown", now=NOW)
    assert all("غير معروفة" in i.headline_ar for i in unknown)


def test_provider_unknown_measured_mixed_and_deleted_coexistence(db_session):
    from capitalguard.infrastructure.db.models import HistoricalImportBatch
    def batch(ref, ai_cost):
        db_session.add(HistoricalImportBatch(
            batch_ref=ref, source_kind="test", manifest_hash="x" * 64,
            metadata_json={"ai_cost": ai_cost}))
        db_session.flush()
    batch("g-unknown", {"provider_calls": None, "provider_tokens": None,
                        "provider_cost": None, "provider_cost_currency": None,
                        "provider_usage_unavailable_reason": "PROVIDER_USAGE_NOT_REPORTED"})
    usage = ops.provider_usage_summary(db_session)
    assert usage["provider_calls"] is None and usage["cost"] is None
    assert "لم يبلّغ" in usage["unavailable_reason"]
    db_session.query(HistoricalImportBatch).delete(); db_session.flush()
    batch("g-measured", {"provider_calls": 3, "provider_tokens": 100,
                         "provider_cost": 0.42, "provider_cost_currency": "USD",
                         "provider_usage_unavailable_reason": None})
    usage = ops.provider_usage_summary(db_session)
    assert usage["complete"] and usage["cost"] == 0.42 and usage["currency"] == "USD"
    assert "0.42 USD" in ops.owner_operations_text(db_session, now=NOW)
    batch("g-mixed", {"provider_calls": None, "provider_tokens": None,
                      "provider_cost": None, "provider_cost_currency": None,
                      "provider_usage_unavailable_reason": "PROVIDER_COST_NOT_REPORTED"})
    usage = ops.provider_usage_summary(db_session)
    assert usage["cost"] is None and not usage["complete"]
    assert usage["partial_cost_by_currency"]["USD"]["measured_batches"] == 1
    # Confirmed predecessor deletion is not coexistence; title escaped.
    owner = User(telegram_user_id=333, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-1009,
                           title="قناة & <b>ألف</b>", is_active=True))
    db_session.flush()
    first = _row(db_session, operation="REPLY", status="SENT", channel=-1009, key="g:live1")
    first.recommendation_id = None
    second = _row(db_session, operation="REPLY", status="SENT", channel=-1009, key="g:live2",
                  payload={"previous_live_outcome": "deleted",
                           "previous_live_delivery_id": first.id, "text": "بديل"})
    # recommendation_id FK: use payload-only check via rows helper instead
    rows = ops.channel_projection_rows(db_session)
    assert rows[-1]["coexisting_references"] == 0
    text = ops.owner_operations_text(db_session, now=NOW)
    assert "&amp;" in text and "<b>ألف</b>" not in text


def test_owner_record_pages_complete_escaped_read_only(db_session):
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent
    analyst = User(telegram_user_id=444, user_type="ANALYST", is_active=True)
    db_session.add(analyst); db_session.flush()
    rec = Recommendation(analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=1, stop_loss=1, targets="[]")
    db_session.add(rec); db_session.flush()
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TARGET_HIT",
        event_data={"price": "47000", "note": "a & <b>"},
        event_timestamp=NOW))
    previous = _row(db_session, operation="REPLY", status="SENT", channel=-1001,
                    key="g:deleted-prev", payload={"text": "نص الإشعار المحذوف & كامل"})
    _row(db_session, operation="REPLY", status="SENT", channel=-1001, key="g:deleted-repl",
         payload={"text": "نص البديل", "previous_live_outcome": "deleted",
                  "previous_live_delivery_id": previous.id})
    _row(db_session, operation="REPLY", status="FAILED", channel=-1001, key="g:failed2",
         attempts=5, payload={"text": "نص فاشل"})
    db_session.query(PublicationDelivery).filter_by(idempotency_key="g:failed2").update(
        {"last_error": "TELEGRAM_REFUSED"})
    db_session.flush()
    page1 = ops.owner_record_text(db_session, page=1)
    assert "TARGET_HIT" in page1 and "47000" in page1 and "بتوقيت عدن" in page1
    assert len(page1) <= 3900
    all_pages = page1
    page = 2
    while f"/owner_record {page}" in all_pages or page == 2:
        text = ops.owner_record_text(db_session, page=page)
        all_pages += "\n" + text
        page += 1
        if page > 6:
            break
    assert "نص الإشعار المحذوف &amp; كامل" in all_pages
    assert "TELEGRAM_REFUSED" in all_pages
    assert db_session.query(PublicationDelivery).count() == 3


def test_direct_exhaustion_alarm_not_duplicated_and_wake(db_session):
    row = _row(db_session, operation="REPLY", status="FAILED", age_seconds=900,
               attempts=5, key="g:exhausted-direct", payload={"confirmed_failures": 5})
    _row(db_session, operation="DELIVERY_ALERT", status="PENDING", channel=ADMIN,
         key="g:direct-alarm", payload={"text": "استنفاد", "alarm_for_delivery_id": row.id})
    result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
    assert "exhausted" not in result["incidents"]
    wakes = []
    ops.set_outbox_waker(lambda: wakes.append(True))
    try:
        assert ops.wake_outbox() is True and wakes == [True]
    finally:
        ops.set_outbox_waker(None)


def test_admin_panel_upgrade_summary_bounded_and_failure_named(db_session, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import AnalystUpgradeRequest
    from capitalguard.interfaces.telegram import admin_commands as ac
    for i in range(30):
        db_session.add(AnalystUpgradeRequest(telegram_user_id=1000 + i, status="pending"))
    db_session.flush()
    @contextmanager
    def scope():
        yield db_session
    monkeypatch.setattr(uow, "session_scope", scope)
    monkeypatch.setattr(ac, "_is_admin", lambda chat_id: True)
    monkeypatch.setattr(ac.role_menu, "is_test_menu_update", lambda update: False)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=ADMIN, type="private"),
                             message=SimpleNamespace(reply_html=AsyncMock()))
    asyncio.run(ac.admin_panel_cmd(update, SimpleNamespace()))
    panel = update.message.reply_html.call_args.args[0]
    assert "طلبات ترقية معلقة: 30" in panel and "/upgrade_requests" in panel
    assert panel.count("طلب ترقية من حساب متداول") == 0
    assert len(panel) < 3900
    @contextmanager
    def broken_scope():
        raise RuntimeError("db down")
        yield
    monkeypatch.setattr(uow, "session_scope", broken_scope)
    update.message.reply_html = AsyncMock()
    asyncio.run(ac.admin_panel_cmd(update, SimpleNamespace()))
    panel = update.message.reply_html.call_args.args[0]
    assert "تعذّرت قراءتها" in panel and "ليس إثباتاً لعدم وجودها" in panel


def test_health_episode_stable_unknown_headline_and_absent_age(db_session):
    unknown = ops.health_incidents(
        price_stream_age_seconds=300, price_stream_state="unknown_no_tick",
        price_stream_episode_id="no-tick:123", guard_age_seconds=0,
        guard_state="running", now=NOW)
    rendered = unknown[0].render(now=NOW)
    assert "غير معروفة" in rendered and "تعطل بث السعر" not in rendered
    assert unknown[0].key == "health:price_stream:no-tick:123"
    # Same episode polled at +60s/+3601s with millisecond age drift:
    # known, never grouped repeat, never a second first alarm.
    for offset, age in ((0, 900.001), (60, 960.002), (3601, 4501.003)):
        incidents = ops.health_incidents(
            price_stream_age_seconds=age, price_stream_state="known",
            price_stream_episode_id="tick:42.000000", guard_age_seconds=0,
            guard_state="running", now=NOW + timedelta(seconds=offset))
        result = ops.enqueue_incidents(
            db_session, incidents, now=NOW + timedelta(seconds=offset), admin_id=ADMIN)
        assert result["price_stream"] == ("immediate" if offset == 0 else "known")
    firsts = [a for a in db_session.query(PublicationDelivery)
              .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
              if (a.payload_json or {}).get("ops_first")]
    assert len(firsts) == 1
    assert not ops.grouped_summaries_due(db_session, now=NOW + timedelta(hours=2), admin_id=ADMIN)
    # Wired provider, monitor not started, no ages: named unknown.
    ops.set_health_providers(health=lambda: {
        "price_stream_age_seconds": None, "price_stream_state": "unknown_no_tick",
        "price_stream_episode_id": "no-tick:absent",
        "guard_age_seconds": None, "guard_state": "unknown",
        "guard_episode_id": "guard:not-started"})
    ops._health_wired_at = NOW - timedelta(seconds=300)
    try:
        result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
        # Distinct evidence state (unknown vs proven stale) is not
        # grouped behind the proven first: its own immediate alarm.
        assert result["incidents"].get("price_stream") == "immediate"
        assert result["incidents"].get("stall_guard") == "immediate"
    finally:
        ops._health_provider = None
        ops._health_wired_at = None


def test_provider_partial_cost_never_cross_currency_unconfirmed_ordered(db_session):
    from capitalguard.infrastructure.db.models import HistoricalImportBatch
    for ref, cost, currency in (("g-usd", 0.42, "USD"), ("g-eur", 0.58, "EUR")):
        db_session.add(HistoricalImportBatch(
            batch_ref=ref, source_kind="test", manifest_hash="x" * 64,
            metadata_json={"ai_cost": {"provider_calls": 1, "provider_tokens": 10,
                                       "provider_cost": cost,
                                       "provider_cost_currency": currency,
                                       "provider_usage_unavailable_reason": None}}))
    db_session.add(HistoricalImportBatch(
        batch_ref="g-none", source_kind="test", manifest_hash="x" * 64,
        metadata_json={"ai_cost": {"provider_calls": None, "provider_tokens": None,
                                   "provider_cost": None, "provider_cost_currency": None,
                                   "provider_usage_unavailable_reason": "PROVIDER_USAGE_NOT_REPORTED"}}))
    db_session.flush()
    usage = ops.provider_usage_summary(db_session)
    assert usage["cost"] is None
    assert usage["partial_cost_by_currency"]["USD"]["sum"] == 0.42
    assert usage["partial_cost_by_currency"]["EUR"]["sum"] == 0.58
    text = ops.owner_operations_text(db_session, now=NOW)
    assert "0.42 USD" in text and "0.58 EUR" in text and "1.0" not in text
    # Terminal unconfirmed: not retryable, no resend advice.
    row = _row(db_session, operation="CREATE", status="FAILED", age_seconds=900,
               attempts=1, key="g:unconfirmed", payload={})
    db_session.query(PublicationDelivery).filter_by(idempotency_key="g:unconfirmed").update(
        {"last_error": "CREATE_SEND_UNCONFIRMED"})
    db_session.flush()
    incident = ops.classify_delivery(
        {"id": row.id, "operation": "CREATE", "status": "FAILED", "attempts": 1,
         "created_at": NOW - timedelta(seconds=900), "updated_at": NOW,
         "payload_json": {}, "last_error": "CREATE_SEND_UNCONFIRMED"}, now=NOW)
    assert incident.kind == "unconfirmed"
    assert "لا تعيد الإرسال" in incident.render(now=NOW)
    # Ordered Spot notices intentionally coexist: not live-reference clash.
    owner = User(telegram_user_id=555, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-1010,
                           title="قناة & مرتبة", is_active=True))
    db_session.flush()
    for i in (1, 2):
        _row(db_session, operation="REPLY", status="SENT", channel=-1010,
             key=f"g:ordered{i}", payload={"ordered_spot_notice": True})
    rows = ops.channel_projection_rows(db_session)
    assert rows[-1]["coexisting_references"] == 0
    analyst_text = ops.analyst_delivery_text(db_session, analyst_id=owner.id)
    assert "&amp;" in analyst_text and "قناة & مرتبة" not in analyst_text


def test_ops_paging_and_missing_predecessor_text(db_session):
    owner = User(telegram_user_id=666, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    for i in range(125):
        db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-2000 - i,
                               title=f"قناة {i}", is_active=True))
    db_session.flush()
    page1 = ops.owner_operations_text(db_session, now=NOW, page=1)
    assert len(page1) < 4096 and "/ops_status 2" in page1
    last = ops.owner_operations_text(db_session, now=NOW, page=7)
    assert "قناة 124" in last and len(last) < 4096
    _row(db_session, operation="REPLY", status="SENT", channel=-2000, key="g:orphan-repl",
         payload={"text": "بديل", "previous_live_outcome": "deleted",
                  "previous_live_delivery_id": 999999})
    record = ops.owner_record_text(db_session, page=1)
    assert "نص السلف المحفوظ مفقود" in record


def test_grouped_unknown_summary_anchor_blocked_size_paging(db_session):
    # Two distinct unknown episodes grouped: summary stays unknown.
    for offset, episode in ((0, "no-tick:1"), (60, "no-tick:2")):
        incidents = ops.health_incidents(
            price_stream_age_seconds=300 + offset, price_stream_state="unknown_no_tick",
            price_stream_episode_id=episode, guard_age_seconds=0,
            guard_state="running", now=NOW + timedelta(seconds=offset))
        ops.enqueue_incidents(db_session, incidents,
                              now=NOW + timedelta(seconds=offset), admin_id=ADMIN)
    grouped = ops.grouped_summaries_due(db_session, now=NOW + timedelta(hours=2), admin_id=ADMIN)
    assert grouped == ["price_stream"]
    summary = next(a for a in db_session.query(PublicationDelivery)
                   .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()
                   if (a.payload_json or {}).get("ops_summary"))
    assert "غير معروفة" in summary.payload_json["text"]
    assert "تعطل بث السعر" not in summary.payload_json["text"]
    # Anchor-blocked terminal: named, no generic resend advice.
    incident = ops.classify_delivery(
        {"id": 99, "operation": "REPLY", "status": "FAILED", "attempts": 1,
         "created_at": NOW - timedelta(seconds=900), "updated_at": NOW,
         "payload_json": {}, "last_error": "LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED"}, now=NOW)
    assert incident.kind == "anchor_blocked"
    rendered = incident.render(now=NOW)
    assert "مرساة" in rendered and "أعد الإرسال من مسار الحالة" not in rendered
    # Size-aware paging with long titles + worst-case indicators.
    owner = User(telegram_user_id=777, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    for i in range(40):
        db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-3000 - i,
                               title=("قناة طويلة & " * 12) + str(i), is_active=True))
    db_session.flush()
    for i in range(40):
        _row(db_session, operation="REPLY", status="PENDING", channel=-3000 - i,
             key=f"g:long-pending:{i}", age_seconds=10, attempts=1)
        _row(db_session, operation="REPLY", status="FAILED", channel=-3000 - i,
             key=f"g:long-failed:{i}", age_seconds=10, attempts=5,
             payload={"confirmed_failures": 5})
    db_session.flush()
    page = 1
    seen = ""
    while True:
        text = ops.owner_operations_text(db_session, now=NOW, page=page)
        assert len(text) < 4096
        seen += text
        if f"/ops_status {page + 1}" not in text:
            break
        page += 1
        assert page < 20
    assert page > 1
    assert len(ops.periodic_summary_text(db_session, now=NOW)) < 4096
    analyst_page = ops.analyst_delivery_text(db_session, analyst_id=owner.id, page=1)
    assert len(analyst_page) < 4096 and "&amp;" in analyst_page


def test_terminal_transition_after_accumulated_alarms_once(db_session):
    row = _row(db_session, operation="REPLY", status="RETRY", age_seconds=900,
               attempts=2, key="g:transition", payload={})
    result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
    assert result["incidents"].get("accumulated") == "immediate"
    row.status = "FAILED"
    row.last_error = "LIVE_LIFECYCLE_REPLY_ANCHOR_BLOCKED"
    db_session.flush()
    result = ops.sweep(db_session, now=NOW + timedelta(seconds=60), admin_id=ADMIN)
    assert result["incidents"].get("anchor_blocked") in {"immediate", "grouped"}
    result = ops.sweep(db_session, now=NOW + timedelta(seconds=120), admin_id=ADMIN)
    assert result["incidents"].get("anchor_blocked") == "known"
    texts = [(a.payload_json or {}).get("text", "") for a in
             db_session.query(PublicationDelivery)
             .filter_by(operation="DELIVERY_ALERT", telegram_channel_id=ADMIN).all()]
    assert any("مرساة إشعار مفقودة" in t for t in texts)


def test_analyst_delivery_pages_shared_model(db_session):
    owner = User(telegram_user_id=888, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    for i in range(37):
        db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-4000 - i,
                               title=f"قناة {i}", is_active=True))
    db_session.flush()
    for i in range(37):
        _row(db_session, operation="REPLY", status="PENDING", channel=-4000 - i,
             key=f"g:shared-pending:{i}", age_seconds=10, attempts=1)
        _row(db_session, operation="REPLY", status="FAILED", channel=-4000 - i,
             key=f"g:shared-failed:{i}", age_seconds=10, attempts=5,
             payload={"confirmed_failures": 5})
    db_session.flush()
    pages = ops.analyst_delivery_pages(db_session, analyst_id=owner.id)
    assert pages >= 2
    last = ops.analyst_delivery_text(db_session, analyst_id=owner.id, page=pages)
    assert "قناة 36" in last and len(last) < 4096


def test_fatal_router_exit_drains_heartbeat():
    import asyncio, threading, time
    from capitalguard.application.services.alert_service import AlertService
    svc = object.__new__(AlertService)
    svc._symbol_workers = {}
    svc._price_cache_task = None
    svc._index_sync_task = None
    svc._stopping = False
    svc._started_mono = time.monotonic()
    holder = {}
    def runner():
        loop = asyncio.new_event_loop()
        svc._bg_loop = loop
        asyncio.set_event_loop(loop)
        async def heartbeat():
            while True:
                svc._loop_heartbeat_mono = time.monotonic()
                await asyncio.sleep(0.01)
        async def boom():
            raise RuntimeError("router died")
        svc._heartbeat_task = loop.create_task(heartbeat())
        holder["heartbeat"] = svc._heartbeat_task
        router = loop.create_task(boom())
        router.add_done_callback(svc._on_critical_task_done)
        loop.run_forever()
        holder["loop"] = loop
    thread = threading.Thread(target=runner, daemon=True)
    svc._bg_thread = thread
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert holder["heartbeat"].done() and holder["heartbeat"].cancelled()
    assert svc.monitoring_health()["guard_state"] == "stopped"


def test_idle_price_stream_no_symbols_is_not_an_incident(db_session):
    # Proven idle (current index, zero triggers): silence is expected,
    # never an owner alarm — even with a stale/absent tick age.
    assert ops.health_incidents(
        price_stream_age_seconds=900, price_stream_state="idle_no_symbols",
        guard_age_seconds=0, guard_state="running", now=NOW) == []
    ops.set_health_providers(health=lambda: {
        "price_stream_age_seconds": None,
        "price_stream_state": "idle_no_symbols",
        "price_stream_episode_id": "idle:7",
        "guard_age_seconds": 0, "guard_state": "running",
        "guard_episode_id": "guard:running:1"})
    ops._health_wired_at = NOW - timedelta(seconds=900)
    try:
        result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
        assert "price_stream" not in result["incidents"]
    finally:
        ops.set_health_providers(health=lambda: None)


def test_monitoring_health_idle_requires_current_empty_index():
    import threading, time
    from capitalguard.application.services.alert_service import AlertService
    svc = object.__new__(AlertService)
    svc._diag_lock = threading.Lock()
    svc._started_mono = time.monotonic() - 900
    svc._last_tick_at = None
    svc._stopping = False
    svc._bg_thread = None
    svc._loop_heartbeat_mono = time.monotonic()
    svc.active_triggers = {}
    svc._index_generation = 3
    svc._index_built_at = time.monotonic()
    svc._index_failed_read_ticket = 0
    svc._index_applied_read_ticket = 0
    svc._index_read_ticket = 0
    svc._rebuild_missed = False
    svc._rebuild_pending = 0
    health = svc.monitoring_health()
    assert health["price_stream_state"] == "idle_no_symbols"
    assert health["price_stream_age_seconds"] is None
    # A trigger needing prices: no first tick stays unknown + alarmed.
    svc.active_triggers = {"BTCUSDT:Futures": [{"id": 1}]}
    health = svc.monitoring_health()
    assert health["price_stream_state"] == "unknown_no_tick"
    # Stale index coverage never reads idle, even when empty.
    svc.active_triggers = {}
    svc._index_built_at = time.monotonic() - 100000
    health = svc.monitoring_health()
    assert health["price_stream_state"] == "unknown_no_tick"


def test_idle_never_classified_while_index_work_is_unapplied():
    # Concurrency through the REAL call path: a post-commit rebuild is
    # asynchronous, so inside the 720s coverage window the empty
    # snapshot may predate a committed trigger.  schedule_rebuild_index
    # itself (not hand-flipped flags) must make idle fail closed to
    # unknown — both when it cannot schedule (missed) and while the
    # scheduled rebuild is still unapplied — and idle returns only
    # once that work settles on a current, empty index.
    import asyncio, threading, time
    from unittest.mock import MagicMock
    from capitalguard.application.services.alert_service import AlertService
    svc = object.__new__(AlertService)
    svc._diag_lock = threading.Lock()
    svc._started_mono = time.monotonic() - 900
    svc._last_tick_at = None
    svc._stopping = False
    svc._bg_thread = None
    svc._bg_loop = None
    svc._loop_heartbeat_mono = time.monotonic()
    svc.active_triggers = {}
    svc._index_generation = 3
    svc._index_built_at = time.monotonic()
    svc._index_failed_read_ticket = 0
    svc._index_applied_read_ticket = 0
    svc._index_read_ticket = 0
    svc._rebuild_missed = False
    svc._rebuild_pending = 0
    svc._patch_seq = 0
    svc._inflight_reads = []
    svc._recent_patches = {}
    svc._triggers_lock = None
    svc._sync_lock = threading.Lock()
    svc._stop_edits = {}
    svc._trigger_loaded = {}
    svc._index_counts = {"symbols": 0, "recommendation": 0, "user_trade": 0}
    svc.streamer = None
    svc._trailing_restore_active = set()
    svc.strategy_engine = MagicMock()
    assert svc.monitoring_health()["price_stream_state"] == "idle_no_symbols"

    # Missed rebuild via the real entry point: no background loop, so
    # scheduling fails, the miss is remembered, and idle fails closed
    # until the runner honours the miss and the rebuild applies.
    svc._read_trigger_index = lambda: {}
    assert svc.schedule_rebuild_index() is False
    assert svc._rebuild_missed is True and svc._rebuild_pending == 0
    assert svc.monitoring_health()["price_stream_state"] == "unknown_no_tick"
    asyncio.run(svc._rebuild_if_missed())
    assert svc._rebuild_missed is False and svc._rebuild_pending == 0
    assert svc.monitoring_health()["price_stream_state"] == "idle_no_symbols"

    # Scheduled rebuild via the real entry point on a real loop: block
    # the DB read mid-rebuild.  From the moment schedule_rebuild_index
    # returns until the rebuild applies, the empty snapshot must not
    # read idle (pending counter first, then the unapplied read
    # ticket); once applied (still empty) idle is proven again.
    entered, release = threading.Event(), threading.Event()

    def blocked_read():
        entered.set()
        assert release.wait(timeout=10)
        return {}

    svc._read_trigger_index = blocked_read
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    svc._bg_loop = loop
    try:
        assert svc.schedule_rebuild_index() is True
        assert svc._rebuild_pending == 1
        assert svc.monitoring_health()["price_stream_state"] == "unknown_no_tick"
        assert entered.wait(timeout=10)
        assert svc._index_read_ticket > svc._index_applied_read_ticket
        assert svc.monitoring_health()["price_stream_state"] == "unknown_no_tick"
        release.set()
        deadline = time.monotonic() + 10
        while svc._rebuild_pending and time.monotonic() < deadline:
            time.sleep(0.01)
        assert svc._rebuild_pending == 0
        assert svc._index_read_ticket == svc._index_applied_read_ticket
        assert svc.monitoring_health()["price_stream_state"] == "idle_no_symbols"
    finally:
        release.set()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=10)
        loop.close()


def test_superseded_by_newer_event_is_settled_not_retryable_or_accumulated(db_session):
    # Regression 2027-01-01: the outbox writer stamps
    # SUPERSEDED_BY_NEWER_EVENT; owner classification knew only the bare
    # "SUPERSEDED" spelling, so every replaced notice counted as a
    # retryable failure and alarmed as accumulated projection backlog.
    from capitalguard.infrastructure.db.models import Channel
    db_session.add(Channel(analyst_id=1, telegram_channel_id=-1001,
                           title="قناة", is_active=True))
    db_session.flush()
    for i in range(3):
        _row(db_session, operation="REPLY", status="FAILED", age_seconds=10000,
             attempts=0, channel=-1001, key=f"g:superseded-real:{i}")
        db_session.query(PublicationDelivery).filter_by(
            idempotency_key=f"g:superseded-real:{i}").update(
            {"last_error": "SUPERSEDED_BY_NEWER_EVENT"})
    _row(db_session, operation="CREATE", status="FAILED", age_seconds=10000,
         attempts=0, channel=-1001, key="g:shadow")
    db_session.query(PublicationDelivery).filter_by(
        idempotency_key="g:shadow").update({"last_error": "SHADOW_NOT_ACTIVATED"})
    db_session.flush()
    rows = ops.channel_projection_rows(db_session)
    assert rows[0]["failed_retryable"] == 0
    assert rows[0]["failed"] == 1  # shadow verdict is terminal, named once
    result = ops.sweep(db_session, now=NOW, admin_id=ADMIN)
    assert "accumulated" not in result["incidents"]
    # Nothing deleted, nothing re-sent: all four records stand.
    assert db_session.query(PublicationDelivery).filter(
        PublicationDelivery.operation != "DELIVERY_ALERT").count() == 4
