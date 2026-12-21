from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_target_observations import (
    TargetTerm, measure_targets_without_stop, target_price_from_entered_price,
)

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def bar(i, o, hi, lo, close, market="SPOT"):
    return MarketCandle("TESTUSDT", market, T0 + timedelta(minutes=i), D(o), D(hi), D(lo), D(close), D(1), "FIXTURE")


def setup(bars, end):
    cutoff = T0 + timedelta(minutes=end)
    return dict(asset="TESTUSDT", market="SPOT", side="LONG", planned_entry=D(100), decision_time=T0,
                replay_end=cutoff, evidence_as_of=cutoff, interval="1m", coverage="FULL", candles=bars,
                targets=[TargetTerm("PRICE_MOVE_PCT", D(10)), TargetTerm("PRICE", D(130))])


def test_percent_distance_is_from_verified_fill_and_never_leverage_or_close_share():
    pct = TargetTerm("PRICE_MOVE_PCT", D(10))
    assert target_price_from_entered_price(D(97), "LONG", pct) == D("106.7")
    assert target_price_from_entered_price(D(97), "SHORT", pct) == D("87.3")
    for no in (TargetTerm("CLOSE_ALLOC_PCT", D(10)), TargetTerm("RETURN_WITH_LEVERAGE", D(10)), TargetTerm("PRICE_MOVE_PCT", D(100))):
        assert target_price_from_entered_price(D(97), "SHORT", no) is None
    assert target_price_from_entered_price(None, "LONG", pct) is None


def test_gap_open_uses_known_price_and_writes_no_profit_ranking_or_stop_field():
    bars = [bar(0, 105, 106, 104, 105), bar(1, 97, 108, 96, 106)]
    report = measure_targets_without_stop(**setup(bars, 2))
    assert report["entry_price"] == "97" and report["risk"] is None and report["included_in_full_hit"] is False
    assert report["targets"][0]["price"] == "106.7" and report["targets"][0]["status"] == "OBSERVED"
    assert report["targets"][1]["status"] == "NOT_OBSERVED_IN_WINDOW"
    forbidden = {"pnl", "pnl_pct", "rank", "eligible_for_ranking", "stop", "r_multiple", "profit"}
    assert not (forbidden & set(report)) and all(not (forbidden & set(row)) for row in report["targets"])


def test_unknown_same_candle_order_absence_and_later_target_are_distinct():
    first = [bar(0, 105, 106, 104, 105), bar(1, 105, 112, 99, 102)]
    report = measure_targets_without_stop(**setup(first, 2))
    assert report["targets"][0]["status"] == "ORDER_UNVERIFIABLE"
    bars = first + [bar(2, 102, 112, 101, 111)]
    report = measure_targets_without_stop(**setup(bars, 3))
    assert report["targets"][0]["earlier_same_bar_uncertain"] is True
    assert report["targets"][0]["status"] == "OBSERVED"
    assert report["targets"][0]["observed_candle_open"] == bars[-1].open_time.isoformat()


def test_no_terminal_claim_with_gaps_wrong_market_or_unfinalized_bar():
    bars = [bar(0, 105, 106, 104, 105), bar(1, 105, 108, 99, 102), bar(2, 102, 112, 101, 111)]
    report = measure_targets_without_stop(**{**setup(bars, 3), "evidence_as_of": T0 + timedelta(minutes=2, seconds=58)})
    assert report["targets"][0]["status"] == "NOT_OBSERVED_IN_WINDOW"
    assert measure_targets_without_stop(**setup([bars[0], bars[2]], 3))["status"] == "UNVERIFIABLE"
    assert measure_targets_without_stop(**setup(bars[:2]+[bar(2, 102, 112, 101, 111, "FUTURES")], 3))["status"] == "UNVERIFIABLE"
    assert measure_targets_without_stop(**{**setup(bars, 3), "coverage": "PARTIAL_WINDOW"})["status"] == "UNVERIFIABLE"


SOURCE = "#TESTUSDT LONG SPOT\nEntry: 100\nTarget price move: 10%\nTP2: 130"
CANDIDATE = {"asset": "TESTUSDT", "side": "LONG", "market": "SPOT", "entry": "100", "stop_state": "ABSENT",
             "targets": [{"unit": "PRICE_MOVE_PCT", "value": "10"}, {"unit": "PRICE", "value": "130"}]}


def test_source_binding_does_not_remove_a_stop_or_verify_ambiguous_percent_or_entry():
    from capitalguard.application.services.historical_target_study_contract import validate_target_study_candidate

    assert validate_target_study_candidate(SOURCE, CANDIDATE) == CANDIDATE
    for text in (SOURCE + "\nSL on 4h close", SOURCE + "\nEntry: 105", SOURCE + "\nLeverage 10x",
                 SOURCE.replace("Target price move:", "TP1:"), SOURCE.replace("Entry: 100", "Entry: 100–110"),
                 SOURCE.replace("LONG", "SHORT"), SOURCE.replace("SPOT", "FUTURES")):
        assert validate_target_study_candidate(text, CANDIDATE) is None


@pytest.mark.parametrize("auto_open", [False, True])
@pytest.mark.parametrize("with_stop", [False, True])
def test_actual_handler_measures_authorized_target_terms_on_existing_or_auto_open_study(db_session, monkeypatch, auto_open, with_stop):
    import asyncio
    from inspect import unwrap
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from sqlalchemy import func, select
    from telegram import Chat, MessageOriginChannel
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from capitalguard.domain.coverage import calculate_historical_coverage
    from capitalguard.infrastructure.db.models import (
        Channel, ChannelCatalog, HistoricalForwardReceipt, HistoricalImportBatch, HistoricalReplayRun, HistoricalSignal, HistoricalSignalEvent,
        HistoricalSignalMaterialization,
    )
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    owner = UserRepository(db_session).find_or_create(telegram_id=913821, first_name="Target study fixture")
    channel = Chat(-100913821, "channel", title="Target study fixture")
    catalog = ChannelCatalog(telegram_channel_id=channel.id, channel_code="TARGET-TEST", public_ref="TARGET-TEST", title="Fixture")
    db_session.add(catalog)
    db_session.flush()
    intake = FrictionlessIngestionService()
    if auto_open:
        db_session.add(Channel(analyst_id=owner.id, channel_catalog_id=catalog.id, telegram_channel_id=channel.id, is_active=True))
        db_session.flush()
        batch = None
    else:
        source = intake.discover_source(db_session, telegram_channel_id=channel.id, title="Fixture", username=None,
                                        discovered_by_user_id=owner.id)
        batch = intake.start_or_reuse_auto_batch(db_session, source=source, requested_by_user_id=owner.id)
    text, candidate = (STOPPED_SOURCE, STOPPED_CANDIDATE) if with_stop else (SOURCE, CANDIDATE)
    message = SimpleNamespace(chat_id=owner.telegram_user_id, message_id=31, text=text, caption=None, date=T0,
                              edit_date=None, reply_to_message=None, photo=None, reply_text=AsyncMock(),
                              forward_origin=MessageOriginChannel(T0, channel, 78))
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={h.AUTO_BATCH_KEY: batch.id} if batch is not None else {})
    if batch is not None:
        h._auto_slots(context)[batch.id] = {"last_ts": h.time.monotonic()}
    async def read(_text):
        return {"status": "error", "error_code": "historical_target_observation", "historical_target_observation": candidate}
    transport = Mock(return_value=read)
    materialize = AsyncMock(side_effect=AssertionError("target-only must never materialize a signal"))
    output = AsyncMock()
    monkeypatch.setenv("AI_SERVICE_URL", "https://fixture.test")
    monkeypatch.setattr(h, "single_truth_live", lambda: False)
    monkeypatch.setattr(h, "make_http_ai_call", transport)
    monkeypatch.setattr(h, "verdict_already_sent", lambda *_: False)
    monkeypatch.setattr(h, "mark_retry_done", lambda *_: None)
    monkeypatch.setattr(h, "queue_telegram_after_commit", lambda *_: False)
    monkeypatch.setattr(h, "_materialize_historical_content", materialize)
    monkeypatch.setattr(h, "_queue_direct_intake_result", output)
    asyncio.run(unwrap(h.direct_historical_forward_handler)(update, context, db_session, owner))
    receipt = db_session.scalar(select(HistoricalForwardReceipt))
    assert receipt is not None and receipt.validation_status == "TARGET_STUDY"
    if auto_open:
        batch = db_session.get(HistoricalImportBatch, receipt.batch_id)
        assert batch.requested_by_user_id == owner.id and batch.metadata_json["discovery_source"] == "PREAUTHORIZED_PRIVATE_STUDY"
        assert batch.metadata_json["source_title"] is None and catalog.title == "Fixture"
    else:
        assert receipt.batch_id == batch.id
    assert receipt.metadata_json["target_observation_terms"] == candidate
    transport.assert_called_once_with("https://fixture.test", owner.id, ai_only=True, historical_study=True, direct_historical_text=True)
    materialize.assert_not_awaited()
    output.assert_awaited_once()

    candles = [bar(0, 105, 106, 104, 105), bar(1, 97, 108, 96, 106), bar(2, 106, 107, 105, 106)]
    end = T0 + timedelta(minutes=2)
    coverage = calculate_historical_coverage(requested_start=T0, requested_end=end, interval=timedelta(minutes=1),
                                             candle_times=[c.open_time for c in candles])
    provider = SimpleNamespace(fetch_with_coverage=Mock(return_value=(candles, "fixture", coverage)))
    service = HistoricalForwardingService()
    kwargs = dict(batch_id=batch.id, replay_end=end, provider=provider)
    first = service.auto_progress_canonical_batch(db_session, **kwargs)
    retry = service.auto_progress_canonical_batch(db_session, **kwargs)
    assert first["progressed"] == int(with_stop) and first["channel_message_cohort"]["counts"] == {"PERCENT_TARGET": 1}
    report = first["items"][0]["target_study"]
    assert report == retry["items"][0]["target_study"] and provider.fetch_with_coverage.call_count == 1
    assert report["targets"][0]["price"] == "106.7" and report["targets"][0]["status"] == "OBSERVED"
    display = h._target_study_display(report)
    assert "106.7" in display
    if with_stop:
        assert "\u206610%\u2069" in display
    assert batch.metadata_json["auto_progression"]["items"] == []
    for model in (HistoricalSignal, HistoricalSignalMaterialization, HistoricalReplayRun):
        assert db_session.scalar(select(func.count()).select_from(model)) == int(with_stop)
    assert db_session.scalar(select(func.count()).select_from(HistoricalSignalEvent)) == (2 if with_stop else 0)


def test_existing_ai_api_carries_partial_terms_only_for_the_opted_in_historical_text_request(monkeypatch):
    import asyncio
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "ai_service"))
    from main import ParseRequest, parse_trade_text
    from services import llm_parser

    carrier = {"historical_target_observation": CANDIDATE}
    route = SimpleNamespace(protocol="openai", model="fixture", extra_body={}, timeout=3, api_url="https://fixture.test",
                            headers=lambda: {}, provider="fixture", route_name="fixture")
    router = SimpleNamespace(routes_for=lambda _: [route], record_success=lambda _: None)
    monkeypatch.setattr(llm_parser, "get_provider_router", lambda: router)
    monkeypatch.setattr(llm_parser, "router_enabled", lambda: True)
    monkeypatch.setattr(llm_parser, "extract_text_response", lambda _: json.dumps(carrier))
    fake_post = AsyncMock(return_value=(True, {}, 200, None, None, {}))
    monkeypatch.setattr(llm_parser, "_post_with_retries", fake_post)
    for enabled in (False, True):
        reply = asyncio.run(parse_trade_text(ParseRequest(user_id=1, text=SOURCE, ai_only=True, historical_study=enabled)))
        assert reply.status == "error" and reply.data is None
        if enabled:
            assert reply.error_code == "historical_target_observation"
            assert reply.historical_target_observation.model_dump(exclude_none=True) == CANDIDATE
        else:
            assert reply.error_code == "no_signal_suspect" and reply.historical_target_observation is None  # plan text refused by every route is suspect, not plain no-signal
    assert fake_post.await_count == 2
    first, second = [c.args[2]["messages"][0]["content"] for c in fake_post.await_args_list]
    assert "historical_target_observation" not in first and "historical_target_observation" in second


STOPPED_SOURCE = "#TESTUSDT LONG SPOT\nEntry: 100\nStop: 90\nTarget price move: 10%"
STOPPED_CANDIDATE = {**CANDIDATE, "stop_state": "STATED", "stop_loss": "90", "targets": [CANDIDATE["targets"][0]]}


def test_strict_stopped_relative_basis_refuses_conditional_or_before_fill_stop():
    from capitalguard.application.services.historical_target_observations import prove_stopped_relative_basis
    from capitalguard.application.services.historical_target_study_contract import validate_target_study_candidate

    assert validate_target_study_candidate(STOPPED_SOURCE, STOPPED_CANDIDATE) == STOPPED_CANDIDATE
    assert validate_target_study_candidate(STOPPED_SOURCE.replace("Stop: 90", "Stop: 90 on 4h close"), STOPPED_CANDIDATE) is None
    bars = [bar(0, 105, 106, 104, 105), bar(1, 97, 105, 96, 105), bar(2, 105, 108, 103, 107)]
    base = dict(terms=STOPPED_CANDIDATE, decision_time=T0, evidence_as_of=T0 + timedelta(minutes=3),
                replay_end=T0 + timedelta(minutes=3), interval="1m", coverage="FULL")
    proof = prove_stopped_relative_basis(candles=bars, **base)
    assert proof["entry_price"] == "97" and proof["effective_target"] == "106.7" and proof["distance_pct"] == "10"
    assert prove_stopped_relative_basis(candles=[bars[0], bar(1, 105, 108, 89, 104), bars[2]], **base) is None
    assert prove_stopped_relative_basis(candles=[bars[0], bar(1, 105, 112, 99, 104), bars[2]], **base) is None


def test_existing_owned_provider_and_strict_g5_g6_materialize_only_bound_stopped_percent(db_session):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from sqlalchemy import select
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
    from capitalguard.domain.coverage import calculate_historical_coverage
    from capitalguard.infrastructure.db.models import HistoricalSignal, HistoricalSignalEvent, HistoricalSignalMaterialization
    from capitalguard.infrastructure.db.repository import UserRepository

    owner = UserRepository(db_session).find_or_create(telegram_id=913822, first_name="Relative fixture")
    intake = FrictionlessIngestionService()
    source = intake.discover_source(db_session, telegram_channel_id=-100913822, title="Relative fixture", username=None, discovered_by_user_id=owner.id)
    batch = intake.start_or_reuse_auto_batch(db_session, source=source, requested_by_user_id=owner.id)
    message = ForwardedMessageInput(receiver_chat_id=owner.telegram_user_id, receiver_message_id=33, forwarding_user_id=owner.id,
                                     source_chat_id=source.telegram_channel_id, source_message_id=79, source_origin_type="CHANNEL",
                                     source_message_timestamp=T0, raw_text=STOPPED_SOURCE)
    receipt = intake.stage_direct_message(db_session, batch_id=batch.id, message=message)
    receipt.validation_status = "TARGET_STUDY"
    receipt.metadata_json = dict(receipt.metadata_json or {}, target_observation_terms=STOPPED_CANDIDATE,
                                 channel_message_classification={"kind": "PERCENT_TARGET"})
    candles = [bar(0, 105, 106, 104, 105), bar(1, 97, 105, 96, 105), bar(2, 105, 107, 103, 106),
               bar(3, 106, 107, 104, 106)]
    end = T0 + timedelta(minutes=3)
    coverage = calculate_historical_coverage(requested_start=T0, requested_end=end, interval=timedelta(minutes=1),
                                             candle_times=[c.open_time for c in candles])
    provider = SimpleNamespace(fetch_with_coverage=Mock(return_value=(candles, "fixture", coverage)))
    service = HistoricalForwardingService()
    kwargs = dict(batch_id=batch.id, replay_end=end, provider=provider)
    first = service.auto_progress_canonical_batch(db_session, **kwargs)
    report = first["items"][0]["target_study"]
    assert report["mode"] == "RELATIVE_WITH_STOP" and report["status"] == "MEASURED", report
    assert report["stop_price"] == "90" and report["entry_price"] == "97" and report["targets"][0]["price"] == "106.7"
    signal = db_session.scalar(select(HistoricalSignal))
    assert signal.stop_loss == D(90) and signal.entry == D(100)
    assert signal.targets[0]["relative_basis"]["distance_pct"] == "10"
    materialized = db_session.scalar(select(HistoricalSignalMaterialization))
    assert materialized.provenance_json["relative_target_basis"]["entry_price"] == "97"
    events = db_session.scalars(select(HistoricalSignalEvent).order_by(HistoricalSignalEvent.id)).all()
    assert [(e.event_type, e.price) for e in events] == [("ACTIVATED", D(97)), ("TP1", D("106.7"))]
    assert service.auto_progress_canonical_batch(db_session, **kwargs)["items"][0]["target_study"] == report
    assert provider.fetch_with_coverage.call_count == 1


@pytest.mark.parametrize("timeout", [False, True])
def test_all_target_finalize_commits_or_rolls_back_actual_replay_after_last_record(tmp_path, monkeypatch, timeout):
    import asyncio
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from sqlalchemy import create_engine, event, func, select
    from sqlalchemy.orm import scoped_session, sessionmaker
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.application.services.historical_forwarding_service import ForwardedMessageInput, HistoricalForwardingService
    from capitalguard.domain.coverage import calculate_historical_coverage
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import (
        HistoricalForwardReceipt, HistoricalImportBatch, HistoricalReplayRun, HistoricalSignal,
        HistoricalSignalEvent, HistoricalSignalMaterialization,
    )
    from capitalguard.infrastructure.db.models.base import Base
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    engine = create_engine(f"sqlite:///{tmp_path / 'finalize.db'}")
    # Ensure an actual outer transaction exists before any internal savepoint.
    @event.listens_for(engine, "connect")
    def _explicit_transactions(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        monkeypatch.setattr(uow, "SessionScoped", scoped_session(sessions))
        with sessions.begin() as session:
            owner = UserRepository(session).find_or_create(telegram_id=913823, first_name="Finalize fixture")
            intake = FrictionlessIngestionService()
            source = intake.discover_source(session, telegram_channel_id=-100913823, title="Fixture", username=None,
                                            discovered_by_user_id=owner.id)
            batch = intake.start_or_reuse_auto_batch(session, source=source, requested_by_user_id=owner.id)
            message = ForwardedMessageInput(receiver_chat_id=owner.telegram_user_id, receiver_message_id=35,
                                            forwarding_user_id=owner.id, source_chat_id=source.telegram_channel_id,
                                            source_message_id=81, source_origin_type="CHANNEL", source_message_timestamp=T0,
                                            raw_text=STOPPED_SOURCE)
            receipt = intake.stage_direct_message(session, batch_id=batch.id, message=message)
            receipt.validation_status = "TARGET_STUDY"
            receipt.metadata_json = dict(receipt.metadata_json or {}, target_observation_terms=STOPPED_CANDIDATE,
                                         channel_message_classification={"kind": "PERCENT_TARGET"})
            batch_id, receipt_id = batch.id, receipt.id
            initial_metadata = dict(batch.metadata_json or {})
        candles = [bar(0, 105, 106, 104, 105), bar(1, 97, 105, 96, 105), bar(2, 105, 107, 103, 106), bar(3, 106, 107, 104, 106)]
        end = T0 + timedelta(minutes=3)
        coverage = calculate_historical_coverage(requested_start=T0, requested_end=end, interval=timedelta(minutes=1),
                                                 candle_times=[c.open_time for c in candles])
        provider = SimpleNamespace(fetch_with_coverage=Mock(return_value=(candles, "fixture", coverage)))
        progress = HistoricalForwardingService.auto_progress_canonical_batch
        worker_session = []

        def progress_with_fixture(self, session, **kw):
            worker_session.append(session)
            return progress(self, session, replay_end=end, provider=provider, **kw)

        displayed = threading.Event()
        continue_worker = threading.Event()
        display = h._target_study_display

        def display_after_writes(report):
            assert report["targets"][0]["status"] == "OBSERVED"
            session = worker_session[0]
            assert session.scalar(select(func.count()).select_from(HistoricalSignalEvent)) == 2
            assert session.get(HistoricalImportBatch, batch_id).metadata_json["auto_batch_finalized"] is True
            displayed.set()
            if timeout:
                assert continue_worker.wait(5), "test did not release the finalizer after its timeout"
            return display(report)

        async def edit(_bot, **kw):
            if timeout:
                assert displayed.is_set()  # deadline must expire after flush, not during startup
                continue_worker.set()
            return True

        outbound = AsyncMock(side_effect=edit)
        monkeypatch.setattr(HistoricalForwardingService, "auto_progress_canonical_batch", progress_with_fixture)
        monkeypatch.setattr(h, "_target_study_display", display_after_writes)
        monkeypatch.setattr(h, "_safe_edit_historical_message", outbound)
        monkeypatch.setattr(h, "FINALIZE_TIMEOUT_SECONDS", 1.2 if timeout else 5)
        context = SimpleNamespace(job=SimpleNamespace(data={"batch_id": batch_id, "chat_id": 2}), user_data={},
                                  application=SimpleNamespace(bot_data={"auto_slots": {batch_id: {"progress": 93}}}),
                                  bot=SimpleNamespace(send_message=AsyncMock(side_effect=AssertionError("duplicate reply"))))
        asyncio.run(h._finalize_auto_batch_job(context))  # waits for thread shutdown after the timeout reply
        assert displayed.is_set()
        provider.fetch_with_coverage.assert_called_once()
        outbound.assert_awaited_once()
        text = outbound.await_args.kwargs["text"]
        assert ("أكثر من الحد المسموح" in text) == timeout
        assert ("106.7" in text) != timeout
        with sessions() as session:
            persisted_metadata = session.get(HistoricalImportBatch, batch_id).metadata_json
            if timeout:
                assert persisted_metadata == initial_metadata
            else:
                assert persisted_metadata["auto_batch_finalized"] is True
            assert session.get(HistoricalForwardReceipt, receipt_id).source_message_id == 81
            for model in (HistoricalSignal, HistoricalSignalMaterialization, HistoricalReplayRun, HistoricalSignalEvent):
                expected = 0 if timeout else (2 if model is HistoricalSignalEvent else 1)
                assert session.scalar(select(func.count()).select_from(model)) == expected
    finally:
        engine.dispose()
