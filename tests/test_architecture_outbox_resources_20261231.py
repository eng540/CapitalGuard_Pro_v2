"""Architecture final phase: transactional outbox reconciliation + lanes.

Blueprint 3.5/3.6 and section-9 decision: an uncertain Telegram send is
never auto-resent before channel reconciliation; if reconciliation is
impossible it is settled manually with owner notice, and it never blocks
the recorded financial effect.  Financial-effect non-duplication is
absolute; exactly-once external delivery is not claimed.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.application.services.outbox_reconciliation import (
    ReconciliationEvidence,
    ReconciliationOutcome,
    is_uncertain,
    manual_settle,
    reconcile_delivery,
    uncertain_deliveries,
)
from capitalguard.application.services.publication_outbox_service import (
    PublicationOutboxService,
)
from capitalguard.application.services.resource_priority import (
    Lane,
    ResourceGovernor,
)
from capitalguard.infrastructure.db.models import (
    OrderTypeEnum,
    PublicationDelivery,
    PublicationDeliveryOperation,
    PublicationDeliveryStatus,
    PublishedMessage,
    Recommendation,
    RecommendationEvent,
    RecommendationStatusEnum,
    User,
)
from capitalguard.infrastructure.db.repository import RecommendationRepository

NOW = datetime.now(timezone.utc) - timedelta(seconds=3600)


@contextmanager
def _scope(session):
    yield session


def _recommendation(session, analyst_id=1):
    rec = Recommendation(
        analyst_id=analyst_id, asset="ETHUSDT", side="LONG", entry=Decimal("2000"),
        stop_loss=Decimal("1950"),
        targets=[{"price": "2100", "close_percent": 100.0}],
        status=RecommendationStatusEnum.ACTIVE,
        order_type=OrderTypeEnum.LIMIT, market="Futures", is_shadow=False,
    )
    session.add(rec)
    session.flush()
    return rec


def _crashed_after_send(session, monkeypatch):
    """Send accepted by Telegram, process died before recording it."""
    # Sealing an unconfirmed send enqueues the analyst/owner alarm
    # (DELIVERY_ALERT) beside the sealed row.  Name the analyst and
    # pin the admin recipient off, so that second row is a declared
    # expectation of this fixture -- never a function of whatever
    # user/settings state an earlier test left in the shared DB
    # (CI run 53085715884: a recipient existed, the alarm row landed,
    # and an unscoped .one() below raised MultipleResultsFound in
    # all six tests using this helper).
    analyst = User(telegram_user_id=9876543210)
    session.add(analyst)
    session.flush()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service"
        ".settings.TELEGRAM_ADMIN_CHAT_ID", None)
    rec = _recommendation(session, analyst_id=analyst.id)
    session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="TARGET_HIT",
        event_data={"result_percent": 5.0}))
    notifier = MagicMock()
    notifier.bot_username = "TestBot"
    notifier.post_to_channel = AsyncMock(return_value=(-1001, 777))
    service = PublicationOutboxService(RecommendationRepository(), notifier)
    service.processing_lease_seconds = 0
    row = service.enqueue_create_deliveries(session, rec.id, [-1001])[0]
    # Claim committed, attempt stamped, Telegram accepted, then crash:
    # no telegram_accepted marker and no SENT record ever landed.
    row.status = PublicationDeliveryStatus.PROCESSING.value
    row.attempts = 1
    row.payload_json = {**(row.payload_json or {}),
                        "send_attempt_started_at": NOW.isoformat(),
                        "send_attempt_number": 1}
    session.commit()
    session.query(PublicationDelivery).filter_by(id=row.id).update(
        {PublicationDelivery.updated_at: NOW - timedelta(seconds=3600)},
        synchronize_session=False)
    session.commit()
    monkeypatch.setattr(
        "capitalguard.application.services.publication_outbox_service.session_scope",
        lambda: _scope(session))
    assert service.recover_stale_processing() == 1
    session.expire_all()
    sealed = session.query(PublicationDelivery).filter_by(id=row.id).one()
    # Exactly the declared rows for this recommendation: the sealed
    # CREATE and its one unconfirmed-send alarm to the analyst.
    alarms = session.query(PublicationDelivery).filter_by(
        recommendation_id=rec.id,
        operation=PublicationDeliveryOperation.DELIVERY_ALERT.value).all()
    assert len(alarms) == 1
    assert alarms[0].telegram_channel_id == analyst.telegram_user_id
    assert alarms[0].status == PublicationDeliveryStatus.PENDING.value
    assert alarms[0].payload_json["alarm_for_delivery_id"] == row.id
    return rec, service, notifier, sealed


@pytest.mark.asyncio
async def test_crash_after_send_before_record_seals_and_never_resends(
        db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert is_uncertain(row)
    assert row.status == PublicationDeliveryStatus.FAILED.value
    result = await service._deliver_one(
        row.id, RecommendationRepository()._to_entity(rec),
        allow_failed_retry=True)
    assert result["bucket"] == "failed"
    notifier.post_to_channel.assert_not_called()
    # The financial effect stands exactly once; delivery uncertainty
    # neither rolls it back nor duplicates it.
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 1
    assert [d["delivery_id"] for d in uncertain_deliveries(db_session)
            if d["recommendation_id"] == rec.id] == [row.id]


def test_reconciliation_found_records_sent_without_resend(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.FOUND, message_id=777,
        searched_from=NOW - timedelta(minutes=5),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    db_session.commit()
    assert outcome == "sent_recorded"
    assert row.status == PublicationDeliveryStatus.SENT.value
    assert row.telegram_message_id == 777
    assert db_session.query(PublishedMessage).filter_by(
        recommendation_id=rec.id).one().telegram_message_id == 777
    notifier.post_to_channel.assert_not_called()
    assert [d for d in uncertain_deliveries(db_session)
            if d["recommendation_id"] == rec.id] == []


@pytest.mark.asyncio
async def test_reconciliation_proven_absent_allows_exactly_one_resend(
        db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.ABSENT,
        searched_from=NOW - timedelta(minutes=5),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    db_session.commit()
    assert outcome == "resend_allowed"
    assert row.status == PublicationDeliveryStatus.PENDING.value
    result = await service._deliver_one(
        row.id, RecommendationRepository()._to_entity(rec))
    assert result["bucket"] == "success"
    notifier.post_to_channel.assert_called_once()
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 1


def test_absent_with_partial_window_stays_sealed(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    outcome = reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.ABSENT,
        searched_from=NOW + timedelta(minutes=1),
        searched_until=NOW + timedelta(minutes=5),
        source="channel_history"), now=NOW)
    assert outcome == "inconclusive"
    assert is_uncertain(row)
    notifier.post_to_channel.assert_not_called()


def test_inconclusive_then_manual_settlement_only(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert reconcile_delivery(db_session, row, ReconciliationEvidence(
        outcome=ReconciliationOutcome.INCONCLUSIVE,
        source="no_channel_reader"), now=NOW) == "inconclusive"
    assert is_uncertain(row)
    assert manual_settle(db_session, row, decision="resend",
                         actor="owner", now=NOW) == "resend_allowed"
    assert row.status == PublicationDeliveryStatus.PENDING.value
    assert row.payload_json["manual_settlement"]["actor"] == "owner"
    notifier.post_to_channel.assert_not_called()


def test_manual_abandon_and_confirmed_sent(db_session, monkeypatch):
    rec, service, notifier, row = _crashed_after_send(db_session, monkeypatch)
    assert manual_settle(db_session, row, decision="abandon",
                         actor="owner", now=NOW) == "abandoned"
    assert not is_uncertain(row)
    assert row.status == PublicationDeliveryStatus.FAILED.value


def test_event_and_outbox_row_one_transaction(db_session):
    rec = _recommendation(db_session)
    db_session.commit()
    service = PublicationOutboxService(RecommendationRepository(), MagicMock())
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="STOP_HIT", event_data={}))
    service.enqueue_create_deliveries(db_session, rec.id, [-1001])
    db_session.rollback()
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 0
    assert db_session.query(PublicationDelivery).filter_by(
        recommendation_id=rec.id).count() == 0
    db_session.add(RecommendationEvent(
        recommendation_id=rec.id, event_type="STOP_HIT", event_data={}))
    service.enqueue_create_deliveries(db_session, rec.id, [-1001])
    db_session.commit()
    assert db_session.query(RecommendationEvent).filter_by(
        recommendation_id=rec.id).count() == 1
    assert db_session.query(PublicationDelivery).filter_by(
        recommendation_id=rec.id).count() == 1


def test_resource_lanes_priorities_and_live_degradation():
    governor = ResourceGovernor()
    assert governor.priority(Lane.LIVE) < governor.priority(Lane.RECOVERY)
    assert governor.priority(Lane.RECOVERY) < governor.priority(Lane.SIMULATION)
    assert governor.priority(Lane.SIMULATION) < governor.priority(Lane.AUDIT)
    # Live is never refused; recovery is capped at two concurrent lanes.
    assert governor.admit(Lane.LIVE)
    assert governor.admit(Lane.RECOVERY)
    assert governor.admit(Lane.RECOVERY)
    assert not governor.admit(Lane.RECOVERY)
    governor.release(Lane.RECOVERY)
    governor.release(Lane.RECOVERY)
    assert governor.admit(Lane.SIMULATION)
    governor.release(Lane.SIMULATION)
    # Live degradation pauses simulation/audit, never live or recovery.
    governor.set_live_degraded(True, reason="alert_degraded_symbols")
    assert governor.admit(Lane.LIVE)
    assert governor.admit(Lane.RECOVERY)
    governor.release(Lane.RECOVERY)
    assert not governor.admit(Lane.SIMULATION)
    assert not governor.admit(Lane.AUDIT)
    snapshot = governor.snapshot()
    assert snapshot["live_degraded"] is True
    assert snapshot["lanes"]["simulation"]["refused"] >= 1
    governor.set_live_degraded(False)
    assert governor.admit(Lane.AUDIT)


@pytest.mark.asyncio
async def test_lane_context_releases_on_crash():
    governor = ResourceGovernor()
    with pytest.raises(RuntimeError):
        async with governor.lane(Lane.SIMULATION):
            raise RuntimeError("crash")
    assert governor.admit(Lane.SIMULATION)


@pytest.mark.asyncio
async def test_queued_lane_cap_binds_fifo_and_cancellation():
    governor = ResourceGovernor()
    entered = []
    release = asyncio.Event()

    async def holder(name):
        async with governor.queued_lane(Lane.AUDIT):
            entered.append(name)
            await release.wait()

    tasks = [asyncio.create_task(holder(i)) for i in range(5)]
    await asyncio.sleep(0.15)
    # Cap 3 binds: exactly three inside, two queued FIFO.
    assert entered == [0, 1, 2]
    assert governor.snapshot()["lanes"]["audit"]["queued"] == 2
    # Immediate admission cannot jump the queue.
    assert not governor.admit(Lane.AUDIT)
    tasks[3].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[3]
    release.set()
    await asyncio.gather(tasks[0], tasks[1], tasks[2], tasks[4])
    assert entered == [0, 1, 2, 4]
    assert governor.snapshot()["lanes"]["audit"]["active"] == 0


@pytest.mark.asyncio
async def test_queued_lane_waits_out_live_degradation_and_times_out_named():
    governor = ResourceGovernor()
    governor.set_live_degraded(True, reason="alert_spot_degraded_symbols")
    with pytest.raises(Exception) as refused:
        async with governor.queued_lane(Lane.AUDIT, timeout=0.05):
            pass
    assert refused.value.reason == "live_degraded"

    async def later_clear():
        await asyncio.sleep(0.1)
        governor.set_live_degraded(False)

    task = asyncio.create_task(later_clear())
    async with governor.queued_lane(Lane.AUDIT, timeout=2.0):
        assert governor.snapshot()["lanes"]["audit"]["active"] == 1
    await task


@pytest.mark.asyncio
async def test_recovery_lane_actually_serializes_backfill_fetches(monkeypatch):
    """Venue clients fetching recovery pages: cap two, third queues."""
    from capitalguard.infrastructure.market.aggtrades_budget import (
        configure_aggtrades_budget)
    from capitalguard.infrastructure.market.ws_client import BinanceWSClient
    from capitalguard.infrastructure.resource_priority import governor

    configure_aggtrades_budget("FUTURES", calls_per_minute=600_000,
                               burst_calls=10_000)
    governor.set_live_degraded(False)
    assert governor.snapshot()["lanes"]["recovery"]["active"] == 0
    concurrent = {"now": 0, "max": 0}
    gate = asyncio.Event()

    async def rest(symbol, from_id, limit):
        concurrent["now"] += 1
        concurrent["max"] = max(concurrent["max"], concurrent["now"])
        await gate.wait()
        concurrent["now"] -= 1
        return []

    clients = [BinanceWSClient(rest_get=rest) for _ in range(3)]
    tasks = [asyncio.create_task(
        c.fetch_agg_trades_from("BTCUSDT", 1, 1000)) for c in clients]
    await asyncio.sleep(0.15)
    assert concurrent["max"] == 2
    assert governor.snapshot()["lanes"]["recovery"]["queued"] == 1
    # A bounded caller refuses instead of parking behind the lane.
    from capitalguard.infrastructure.market.aggtrades_budget import (
        AggTradesBudgetWaitRefused)
    with pytest.raises(AggTradesBudgetWaitRefused):
        await clients[0].fetch_agg_trades_from(
            "ETHUSDT", 1, 1000, max_wait=0.03)
    gate.set()
    assert await asyncio.gather(*tasks) == [[], [], []]


def _audit_sessions(tmp_path):
    from contextlib import contextmanager as _cm

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from capitalguard.infrastructure.db.models import Base, User
    engine = create_engine(f"sqlite:///{tmp_path / 'audit-lane.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @_cm
    def sessions():
        with factory.begin() as session:
            yield session

    with sessions() as session:
        session.add(User(id=1, telegram_user_id=111))
    return sessions


@pytest.mark.asyncio
async def test_audit_lane_binds_reader_concurrency_across_workers(
        tmp_path, monkeypatch):
    """Governor cap 2 with 3 audit workers: never 3 readers at once."""
    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot, PublicPostSnapshot)
    from capitalguard.application.services.channel_audit_scope import (
        PublicChannelSource)

    sessions = _audit_sessions(tmp_path)
    lane_governor = ResourceGovernor(caps={Lane.AUDIT: 2})
    monkeypatch.setattr(audit, "_resource_governor", lane_governor)
    source = PublicChannelSource.from_input("https://t.me/arabic_test")
    raw = "شراء BTCUSDT SPOT\nدخول: 100\nوقف: 90\nهدف: 110"
    with sessions() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=source).id

    def snapshot(src, *, on_progress, limits=None):
        return PublicChannelSnapshot(src, datetime.now(timezone.utc), tuple(
            PublicPostSnapshot(20 - i, datetime(2024, 4, 3, 12, tzinfo=timezone.utc),
                               raw.replace("100", str(100 + i)), False, False)
            for i in range(4)), 1, True)

    concurrent = {"now": 0, "max": 0}

    async def extractor(_text, _actor):
        concurrent["now"] += 1
        concurrent["max"] = max(concurrent["now"], concurrent["max"])
        await asyncio.sleep(0.05)
        concurrent["now"] -= 1
        return None, None

    await audit.execute_public_audit(
        key, sessions=sessions, read_source=snapshot, extractor=extractor)
    assert concurrent["max"] == 2
    assert lane_governor.snapshot()["lanes"]["audit"]["active"] == 0


@pytest.mark.asyncio
async def test_audit_does_not_start_while_live_degraded(tmp_path, monkeypatch):
    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot)
    from capitalguard.application.services.channel_audit_scope import (
        PublicChannelSource)

    sessions = _audit_sessions(tmp_path)
    lane_governor = ResourceGovernor()
    lane_governor.set_live_degraded(True, reason="alert_degraded_symbols")
    monkeypatch.setattr(audit, "_resource_governor", lane_governor)
    source = PublicChannelSource.from_input("https://t.me/arabic_test")
    with sessions() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=source).id
    read_calls = []

    def snapshot(src, *, on_progress, limits=None):
        read_calls.append(1)
        return PublicChannelSnapshot(
            src, datetime.now(timezone.utc), (), 0, False, None)

    task = asyncio.create_task(audit.execute_public_audit(
        key, sessions=sessions, read_source=snapshot,
        extractor=AsyncMock(return_value=(None, None))))
    await asyncio.sleep(0.25)
    assert read_calls == []  # paused before any source read or attempt
    lane_governor.set_live_degraded(False)
    await asyncio.wait_for(task, timeout=5)
    assert read_calls == [1]


def test_ready_publishes_spot_degradation_and_blindness_to_governor(monkeypatch):
    """Spot-only degradation/blindness pause deferrable lanes too."""
    from capitalguard.infrastructure.resource_priority import governor
    from capitalguard.interfaces.api import main as api_main
    from capitalguard.interfaces.api.main import app

    alert = MagicMock()
    alert.is_running.return_value = True
    alert.last_tick_age_seconds.return_value = 1.0
    alert.symbol_tick_ages.return_value = {
        "BTCUSDT:Futures": 1.0, "ETHUSDT:Spot": 1.0}
    alert.degraded_symbols.return_value = ["ETHUSDT:Spot"]
    alert.scalar_spot_trigger_count.return_value = 1
    alert.other_spot_trigger_count.return_value = 0
    alert.scalar_spot_reconciliation_held_count.return_value = 0
    alert.other_spot_cutover_held_count.return_value = 0
    alert.active_triggers = {}
    for attr, value in {
            "ready": True, "ptb_app": MagicMock(),
            "services": {"alert_service": alert},
            "runtime_status": "ready", "degraded_tasks": set()}.items():
        monkeypatch.setattr(app.state, attr, value, raising=False)
    monkeypatch.setenv("ALERT_SPOT_FEED_ENABLED", "1")
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN", [None])
    monkeypatch.setattr(api_main, "_BLIND_FIRST_SEEN_SPOT", [None])
    governor.set_live_degraded(False)
    try:
        _ready, detail = api_main._readiness_detail()
        # Futures view stays clean (Spot split out) yet the governor
        # must see the live path as degraded.
        assert detail["checks"]["alert_degraded_symbols"] == 0
        assert detail["checks"]["alert_spot_degraded_symbols"] == 1
        assert governor.live_degraded is True
        assert governor.snapshot()["degraded_reason"] == (
            "alert_spot_degraded_symbols")
        # Spot blindness alone, no degraded symbol.
        alert.degraded_symbols.return_value = []
        alert.symbol_tick_ages.return_value = {"BTCUSDT:Futures": 1.0}
        alert.active_trigger_count.return_value = 1
        monkeypatch.setattr(
            api_main, "_BOOT_MONO", api_main.time.monotonic() - 1000)
        api_main._BLIND_FIRST_SEEN_SPOT[0] = (
            api_main.time.monotonic() - 120)
        _ready, detail = api_main._readiness_detail()
        assert detail["checks"]["alert_spot_feed_blind"] is True
        assert governor.live_degraded is True
        assert governor.snapshot()["degraded_reason"] == (
            "alert_spot_feed_blind")
    finally:
        governor.set_live_degraded(False)


def test_processing_budget_excludes_lane_waiting_union_not_sum():
    """Overlapping lane waits pause the deadline once, never summed."""
    from capitalguard.application.services.channel_audit_service import (
        _AuditProcessingBudget)

    start = datetime(2026, 12, 31, tzinfo=timezone.utc)
    clock = [start]
    budget = _AuditProcessingBudget(
        timedelta(seconds=10), now_fn=lambda: clock[0])
    budget.wait_begin()
    budget.wait_begin()
    clock[0] += timedelta(seconds=5)
    budget.wait_end()
    clock[0] += timedelta(seconds=5)
    # Ten seconds waited by two workers: deadline moved ten, not twenty.
    assert budget.deadline() == start + timedelta(seconds=20)
    assert not budget.expired()
    budget.wait_end()
    budget.active_begin()
    clock[0] += timedelta(seconds=10)
    assert budget.expired()
    # Every lane wait stands outside the budget even while a reader
    # and a settlement of the same job are active in parallel: the
    # union of waits moves the deadline regardless of activity.
    clock[0] = start
    busy = _AuditProcessingBudget(
        timedelta(seconds=10), now_fn=lambda: clock[0])
    busy.active_begin()   # a reader in flight
    busy.active_begin()   # a settlement in flight
    busy.wait_begin()
    busy.wait_begin()
    clock[0] += timedelta(seconds=30)
    assert busy.deadline() == start + timedelta(seconds=40)
    assert not busy.expired()
    busy.wait_end()
    clock[0] += timedelta(seconds=5)
    assert busy.deadline() == start + timedelta(seconds=45)
    busy.wait_end()
    busy.active_end()
    busy.active_end()
    clock[0] += timedelta(seconds=10)
    assert busy.expired()


@pytest.mark.asyncio
async def test_acquire_queued_callbacks_and_cancellation_grants_nothing():
    governor = ResourceGovernor()
    governor.set_live_degraded(True, reason="alert_degraded_symbols")
    events = []
    task = asyncio.create_task(governor.acquire_queued(
        Lane.AUDIT,
        on_wait_begin=lambda: events.append("begin"),
        on_wait_end=lambda: events.append("end")))
    await asyncio.sleep(0.1)
    assert events == ["begin"]
    assert governor.snapshot()["lanes"]["audit"]["queued"] == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["begin", "end"]
    snapshot = governor.snapshot()["lanes"]["audit"]
    assert snapshot["active"] == 0 and snapshot["queued"] == 0
    governor.set_live_degraded(False)
    waited = await governor.acquire_queued(Lane.AUDIT)
    assert waited < 0.1
    assert governor.snapshot()["lanes"]["audit"]["active"] == 1
    governor.release(Lane.AUDIT)


@pytest.mark.asyncio
async def test_audit_lane_waiting_stands_outside_processing_budget(
        tmp_path, monkeypatch):
    """Degradation during reader queueing settles nothing by budget."""
    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot, PublicPostSnapshot)
    from capitalguard.application.services.channel_audit_scope import (
        PublicChannelSource)
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt

    sessions = _audit_sessions(tmp_path)
    lane_governor = ResourceGovernor()
    monkeypatch.setattr(audit, "_resource_governor", lane_governor)
    monkeypatch.setattr(audit, "_JOB_TIME_BUDGET", timedelta(seconds=0.3))
    source = PublicChannelSource.from_input("https://t.me/arabic_test")
    raw = "شراء BTCUSDT SPOT\nدخول: 100\nوقف: 90\nهدف: 110"
    with sessions() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=source).id

    def snapshot(src, *, on_progress, limits=None):
        # Live degradation begins after acceptance, during source
        # reading: reader workers must queue outside the budget.
        lane_governor.set_live_degraded(
            True, reason="alert_degraded_symbols")
        return PublicChannelSnapshot(src, datetime.now(timezone.utc), (
            PublicPostSnapshot(
                20, datetime(2024, 4, 3, 12, tzinfo=timezone.utc),
                raw, False, False),), 1, True)

    extractor = AsyncMock(return_value=(None, None))
    task = asyncio.create_task(audit.execute_public_audit(
        key, sessions=sessions, read_source=snapshot, extractor=extractor))
    # Wait well past the whole processing budget while degraded.
    await asyncio.sleep(0.8)
    assert not task.done()
    extractor.assert_not_called()
    lane_governor.set_live_degraded(False)
    await asyncio.wait_for(task, timeout=5)
    extractor.assert_called_once()
    with sessions() as session:
        receipt = session.query(HistoricalForwardReceipt).one()
        item = receipt.metadata_json["channel_audit_item"]
    assert item["reason"] != "AUDIT_TIME_BUDGET"
    assert lane_governor.snapshot()["lanes"]["audit"]["active"] == 0


@pytest.mark.asyncio
async def test_audit_start_race_degradation_during_entry_blocks_source_read(
        tmp_path, monkeypatch):
    """A degradation flip during entry must not let read_source start."""
    from contextlib import contextmanager as _cm

    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot)
    from capitalguard.application.services.channel_audit_scope import (
        PublicChannelSource)

    base_sessions = _audit_sessions(tmp_path)
    lane_governor = ResourceGovernor()
    monkeypatch.setattr(audit, "_resource_governor", lane_governor)
    source = PublicChannelSource.from_input("https://t.me/arabic_test")
    with base_sessions() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=source).id
    armed = {"on": True, "flipped": False}

    @_cm
    def sessions():
        if armed["on"] and not armed["flipped"]:
            # The flip lands inside _enter, after the first grant:
            # acceptance is revalidated before the source read.
            armed["flipped"] = True
            lane_governor.set_live_degraded(
                True, reason="alert_degraded_symbols")
        with base_sessions() as session:
            yield session

    read_calls = []

    def snapshot(src, *, on_progress, limits=None):
        read_calls.append(1)
        return PublicChannelSnapshot(
            src, datetime.now(timezone.utc), (), 0, False, None)

    task = asyncio.create_task(audit.execute_public_audit(
        key, sessions=sessions, read_source=snapshot,
        extractor=AsyncMock(return_value=(None, None))))
    await asyncio.sleep(0.4)
    assert armed["flipped"] is True
    assert read_calls == []  # source reading never started degraded
    assert not task.done()
    lane_governor.set_live_degraded(False)
    await asyncio.wait_for(task, timeout=5)
    assert read_calls == [1]
    assert lane_governor.snapshot()["lanes"]["audit"]["active"] == 0


@pytest.mark.asyncio
async def test_start_token_flip_between_grant_and_worker_start_defers():
    """The start claim, not the grant, decides a healthy start."""
    governor = ResourceGovernor()
    token = await governor.acquire_queued_start(Lane.AUDIT)
    assert token.grant_generation == governor.degradation_generation
    # Flip lands after the grant / last check, before the worker
    # claims its start: the start is deferred, never begun degraded.
    governor.set_live_degraded(True, reason="alert_degraded_symbols")
    assert governor.begin_start(token) is False
    assert token.begun is False
    governor.release_start(token)
    governor.release_start(token)  # exactly once
    assert governor.snapshot()["lanes"]["audit"]["active"] == 0
    governor.set_live_degraded(False)
    token = governor.try_acquire_start(Lane.SIMULATION)
    assert token is not None
    assert governor.begin_start(token) is True
    assert token.begun_generation == governor.degradation_generation
    assert governor.begin_start(token) is False  # begins at most once
    governor.release_start(token)
    assert governor.snapshot()["lanes"]["simulation"]["active"] == 0


@pytest.mark.asyncio
async def test_audit_source_flip_at_worker_start_never_reads_degraded(
        tmp_path, monkeypatch):
    """Flip between the last check and the reading thread's start."""
    from capitalguard.application.services import channel_audit_service as audit
    from capitalguard.application.services.channel_audit_public_reader import (
        PublicChannelSnapshot)
    from capitalguard.application.services.channel_audit_scope import (
        PublicChannelSource)

    sessions = _audit_sessions(tmp_path)
    lane_governor = ResourceGovernor()
    monkeypatch.setattr(audit, "_resource_governor", lane_governor)
    source = PublicChannelSource.from_input("https://t.me/arabic_test")
    with sessions() as session:
        key = audit.reserve_public_audit(session, actor_id=1, source=source).id
    real_begin = lane_governor.begin_start
    flipped = {"done": False}

    def begin_start(token):
        if not flipped["done"]:
            # The flip lands in the gap the old check-then-read path
            # could not see: after entry and every check, at the
            # reading worker's own start claim.
            flipped["done"] = True
            lane_governor.set_live_degraded(
                True, reason="alert_degraded_symbols")
        return real_begin(token)

    monkeypatch.setattr(lane_governor, "begin_start", begin_start)
    read_calls = []

    def snapshot(src, *, on_progress, limits=None):
        read_calls.append(lane_governor.live_degraded)
        return PublicChannelSnapshot(
            src, datetime.now(timezone.utc), (), 0, False, None)

    task = asyncio.create_task(audit.execute_public_audit(
        key, sessions=sessions, read_source=snapshot,
        extractor=AsyncMock(return_value=(None, None))))
    await asyncio.sleep(0.4)
    assert flipped["done"] is True
    assert read_calls == []  # never started while degraded
    assert not task.done()
    lane_governor.set_live_degraded(False)
    await asyncio.wait_for(task, timeout=5)
    assert read_calls == [False]  # read once, started healthy
    assert lane_governor.snapshot()["lanes"]["audit"]["active"] == 0


def test_q9_deferred_cycle_is_visible_and_never_claims_finished(
        monkeypatch, caplog):
    """Q9 while live is degraded: deferred counts, no silent cycle."""
    import logging

    from capitalguard.infrastructure.resource_priority import governor
    from capitalguard.interfaces.telegram import (
        simulation_completion_sweeper as sweep)

    calls = []
    monkeypatch.setattr(sweep, "_run_cycle", lambda: calls.append(1) or [])
    governor.set_live_degraded(True, reason="alert_degraded_symbols")
    try:
        with caplog.at_level(logging.INFO, logger=sweep.cycle_log.name):
            asyncio.run(sweep.simulation_completion_sweep_callback(None))
    finally:
        governor.set_live_degraded(False)
    assert calls == []
    assert caplog.messages == [
        "q9 cycle deferred: reason=live_degraded attempted=0 closed=0 "
        "new_events=0 failed=0"]
    assert governor.snapshot()["lanes"]["simulation"]["active"] == 0
