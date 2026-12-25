from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_historical_forwarding_auto_progression import FakeProvider, HistoricalForwardingService, _auto_batch
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from unittest.mock import AsyncMock

from capitalguard.application.services import historical_ai_routing as route
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record


TEXT = """BTCUSDT · بيع · العقود الآجلة
توصية مغلقة
سعر الدخول: 46,568.00
وقف الخسارة: 46,789.4835
الأهداف
الهدف 1: 46,464.7842 · الحصة: 30%
الهدف 2: 46,418.2263 · الحصة: 50%
الهدف 3: 46,371.6684 · الحصة: 20%"""


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["exact", "missing_stop", "bad_total", "no_market", "mismatched_share", "wrong_side"])
async def test_closed_historical_source_card_and_gate(db_session, monkeypatch, case):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES")
    text = TEXT
    stop = "46789.4835"
    if case == "missing_stop":
        text = text.replace("وقف الخسارة: 46,789.4835\n", "")
        stop = None
    if case == "wrong_side":
        text = text.replace("46,789.4835", "46,500.00")
        stop = "46500"
    if case == "bad_total":
        text = text.replace("الحصة: 20%", "الحصة: 10%")
    if case == "no_market":
        text = text.replace(" · العقود الآجلة", "")
    reply = {"status": "success", "data": {"asset": "BTCUSDT", "side": "SHORT", "entry": "46568",
        "stop_loss": stop, "market": None if case == "no_market" else "FUTURES", "targets": [{"price": p, "close_percent": n} for p, n in zip(
            ("46464.7842", "46418.2263", "46371.6684"),
            (50 if case == "mismatched_share" else 30, 30 if case == "mismatched_share" else 50, 10 if case == "bad_total" else 20))]}}
    decision, unread = await route.route_text_ai_first_verified(route.NO_LOCAL, text,
        AsyncMock(return_value=reply), retain_missing_stop=True)
    decision, contract = gate_ai_decision(decision, text, route.NO_LOCAL)
    record = live_record(decision, text, route.NO_LOCAL, None, contract)
    record["unread_numbers"] = unread
    source_time = datetime(2026, 12, 20, 8, 28, 1, tzinfo=timezone.utc)
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text, source_time=source_time)
    reading = handler._json_safe_reading(decision.data)
    receipt.metadata_json = {**receipt.metadata_json, "intake_mode": "DIRECT_AUTO", "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    service = HistoricalSemanticMaterializationService()
    def unexpected_local_parser(*args, **kwargs):
        raise AssertionError("Local candidate extraction ran alongside the selected AI reading")
    monkeypatch.setattr(service.candidate_service, "extract", unexpected_local_parser)
    projection = service.materialize_revision(db_session, revision_id=revision.id, default_market="FUTURES")
    assert projection["reading_source"] == "ai" and projection["field_evidence"] == {}
    # Synthetic complete coverage for a short: entry, then a different target on each candle. No live/provider claim.
    candles = [MarketCandle(asset="BTCUSDT", market="Futures",
        open_time=source_time.replace(second=0) + timedelta(minutes=i),
        open=Decimal(o), high=Decimal(h), low=Decimal(l), close=Decimal(c), volume=1, data_source="ACCEPTANCE_FIXTURE")
        for i, (o, h, l, c) in enumerate((("46580","46590","46540","46560"), ("46560","46580","46550","46568"),
                                         ("46568","46570","46460","46485"), ("46485","46499","46410","46430"),
                                         ("46430","46441","46350","46365"), ("46365","46380","46351","46360")), 0)]
    provider = FakeProvider(candles)
    outcome = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=source_time.replace(second=0) + timedelta(minutes=6), limit=1, provider=provider)
    item = outcome["items"][0]
    candidate = handler._mark_market_assumption(handler._card_data_with_reading(
        {}, projection.get("canonical"), reading, projection.get("status")), projection)
    card = build_single_result_card(candidate, temporal_route="HISTORICAL_CANDIDATE",
        source_timestamp="2026-12-20T08:28:01Z",
        substatus=projection.get("status"), provenance=projection, replay_result=item,
        needs_review=handler._semantic_review_block(item)).text.translate(dict.fromkeys(map(ord, "\u2066\u2069")))
    if case == "missing_stop":
        assert "حقول ناقصة: سعر الوقف" in card and provider.calls == 0
        assert "لا محاكاة بعد: استكمل الحقول الناقصة أعلاه" in card
    elif case != "wrong_side":
        assert "46789.4835" in card and "حقول ناقصة: سعر الوقف" not in card
    if case == "bad_total":
        # Shares summing to 90% are not carried as observed: the price path
        # still runs (softened barriers), official money is blocked with the
        # equal split only as a separate scenario outside the denominator,
        # and the correction line names the unbound shares.
        assert provider.calls > 0 and item["replay_status"] == "COMPLETED", item
        assert "تعذّر ربط كل حصة مكتوبة بالهدف المقابل لها في القراءة" in card
        assert "لا نتيجة: توزيع الإغلاق غير مذكور في المصدر" in card
        assert "سيناريو منفصل بتوزيع متساوٍ افتراضي" in card
        assert item["measurement"]["result_contract"]["denominator"] == 0
    elif case == "mismatched_share":
        # Local interpreters abolished (2026-12-22 19:52): no local re-reading
        # rebinds the shares; the deterministic binding gate flags the swap,
        # so the price path runs and the shares as read are shown, but
        # official money is blocked outside the denominator until a
        # documented human correction.
        assert provider.calls > 0 and item["replay_status"] == "COMPLETED", item
        assert all(x in card for x in ("50.0%", "30.0%", "20.0%"))
        contract = item["measurement"]["result_contract"]
        assert contract["denominator"] == 0 and contract["value"] is None, contract
    elif case == "wrong_side":
        assert "وقف الخسارة يجب أن يكون أعلى من الدخول في توصية بيع" in card and provider.calls == 0
    elif case != "missing_stop":
        assert projection["status"] == "SUCCESS", projection
        assert projection["canonical"]["market"] == "FUTURES"
        assert not handler._semantic_review_block(item) and provider.calls > 0
        assert item["replay_status"] == "COMPLETED", item
        assert item["lifecycle_status"] == "CLOSED_TARGETS", item
        contract = item["measurement"]["result_contract"]
        assert contract["availability"] == "MEASURED" and contract["market"] == "FUTURES", contract
        assert Decimal(str(contract["value"])) == Decimal("0.31") and contract["complete"] is True, contract
        assert contract["basis"] and contract["denominator"] == 1, contract
        assert "المقام: توصية واحدة بنتيجة مقاسة" in card
        assert "حقول تحتاج تصحيحًا" not in card
        assert all(x in card for x in ("الهدف 1 TP1", "الهدف 2 TP2", "الهدف 3 TP3", "46464.7842", "46418.2263", "46371.6684", "30%", "50%", "20%"))
    # F face: source stamp in one named zone (Asia/Aden), no UTC mix.
    assert "2026-12-20 11:28 بتوقيت عدن" in card and "UTC" not in card
    assert "AUTO_PROGRESS_BLOCKED" not in card and "SEMANTIC_REVIEW_REQUIRED" not in card
    if case == "no_market":
        # F: assumed market never stands in identity; declared below instead.
        assert "بيع SHORT · العقود الآجلة Futures" not in card
        assert "سوق المحاكاة: العقود الآجلة Futures" in card and "غير مذكور في المصدر" in card
    else:
        assert "بيع SHORT · العقود الآجلة Futures" in card
    assert "وقف الخسارة Stop Loss:" in card
    assert "الدخول Entry:" in card
    assert "افتراضي، غير مذكور" not in card
    if case in {"missing_stop", "wrong_side"}:
        assert card.count("لا محاكاة بعد:") == 1
        assert "القيم قُرئت آلياً" not in card
    if case in {"bad_total", "mismatched_share"}:
        assert "لا محاكاة بعد:" not in card
        assert card.count("مجموع الحصص المكتوبة") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["SINGLE_TRUTH", "manual_batch"])
async def test_absent_stop_stays_absent_through_single_truth_and_batch(db_session, reader):
    from capitalguard.application.services.historical_single_truth import projection_from_record, route_text_single_truth
    from tests.test_historical_handler_single_truth_20261201 import GOOD_REPLY, TEXT as ENGLISH_SAMPLE
    text = ENGLISH_SAMPLE.replace(" stop 90", "")
    batch, receipt, _, projection = _auto_batch(db_session, raw_text=text)
    if reader == "SINGLE_TRUTH":
        ai = AsyncMock(return_value={**GOOD_REPLY, "stop_loss": {"value": None, "evidence": ""}})
        decision, record = await route_text_single_truth(text, ai)
        assert decision.data.get("stop_loss") is None and record["needs_review"]
        receipt.metadata_json = {**receipt.metadata_json, "ai_routing": record}
        projection = projection_from_record(record, {}, None)
    assert projection["canonical"].get("stop_loss") is None and "stop_loss" in projection["missing_fields"]
    provider = FakeProvider()
    outcome = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=receipt.source_message_timestamp + timedelta(minutes=10), limit=1, provider=provider)
    assert provider.calls == 0 and outcome["review_required"] == 1
