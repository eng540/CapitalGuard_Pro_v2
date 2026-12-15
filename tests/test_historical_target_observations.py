from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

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


def test_actual_handler_uses_existing_study_receipt_and_provider_without_financial_events(db_session, monkeypatch):
    import asyncio
    from inspect import unwrap
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from sqlalchemy import func, select
    from telegram import Chat, MessageOriginChannel
    from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from capitalguard.infrastructure.db.models import (
        ChannelCatalog, HistoricalForwardReceipt, HistoricalReplayRun, HistoricalSignal, HistoricalSignalEvent,
        HistoricalSignalMaterialization,
    )
    from capitalguard.infrastructure.db.repository import UserRepository
    from capitalguard.interfaces.telegram import historical_forwarding_handler as h

    owner = UserRepository(db_session).find_or_create(telegram_id=913821, first_name="Target study fixture")
    channel = Chat(-100913821, "channel", title="Target study fixture")
    db_session.add(ChannelCatalog(telegram_channel_id=channel.id, channel_code="TARGET-TEST", public_ref="TARGET-TEST", title="Fixture"))
    db_session.flush()
    intake = FrictionlessIngestionService()
    source = intake.discover_source(db_session, telegram_channel_id=channel.id, title="Fixture", username=None, discovered_by_user_id=owner.id)
    batch = intake.start_or_reuse_auto_batch(db_session, source=source, requested_by_user_id=owner.id)
    message = SimpleNamespace(chat_id=owner.telegram_user_id, message_id=31, text=SOURCE, caption=None, date=T0,
                              edit_date=None, reply_to_message=None, photo=None, reply_text=AsyncMock(),
                              forward_origin=MessageOriginChannel(T0, channel, 78))
    update = SimpleNamespace(message=message, effective_chat=SimpleNamespace(type="private"))
    context = SimpleNamespace(user_data={h.AUTO_BATCH_KEY: batch.id})
    h._auto_slots(context)[batch.id] = {"last_ts": h.time.monotonic()}
    async def read(_text):
        return {"status": "error", "error_code": "historical_target_observation", "historical_target_observation": CANDIDATE}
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
    assert receipt is not None and receipt.batch_id == batch.id and receipt.validation_status == "TARGET_STUDY"
    assert receipt.metadata_json["target_observation_terms"] == CANDIDATE
    transport.assert_called_once_with("https://fixture.test", owner.id, ai_only=True, historical_study=True)
    materialize.assert_not_awaited()
    output.assert_awaited_once()

    candles = [bar(0, 105, 106, 104, 105), bar(1, 97, 108, 96, 106)]
    provider = SimpleNamespace(fetch_with_coverage=Mock(return_value=(candles, "fixture", SimpleNamespace(status=SimpleNamespace(value="FULL")))))
    service = HistoricalForwardingService()
    kwargs = dict(batch_id=batch.id, replay_end=T0 + timedelta(minutes=2), provider=provider)
    first = service.auto_progress_canonical_batch(db_session, **kwargs)
    retry = service.auto_progress_canonical_batch(db_session, **kwargs)
    assert first["progressed"] == 0 and first["channel_message_cohort"]["counts"] == {"PERCENT_TARGET": 1}
    report = first["items"][0]["target_study"]
    assert report == retry["items"][0]["target_study"] and provider.fetch_with_coverage.call_count == 1
    assert report["targets"][0]["price"] == "106.7" and report["targets"][0]["status"] == "OBSERVED"
    assert "106.7" in h._target_study_display(report)
    assert batch.metadata_json["auto_progression"]["items"] == []
    for model in (HistoricalSignal, HistoricalSignalMaterialization, HistoricalSignalEvent, HistoricalReplayRun):
        assert db_session.scalar(select(func.count()).select_from(model)) == 0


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
            assert reply.historical_target_observation.model_dump() == CANDIDATE
        else:
            assert reply.error_code == "no_signal" and reply.historical_target_observation is None
    assert fake_post.await_count == 2
    first, second = [c.args[2]["messages"][0]["content"] for c in fake_post.await_args_list]
    assert "historical_target_observation" not in first and "historical_target_observation" in second
