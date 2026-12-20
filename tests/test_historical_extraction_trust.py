from datetime import timedelta

import pytest

from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.interfaces.telegram import historical_forwarding_handler as handler
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
from tests.test_historical_forwarding_auto_progression import FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch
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
@pytest.mark.parametrize("case", ["exact", "missing_stop", "bad_total", "no_market", "mismatched_share"])
async def test_closed_historical_source_card_and_gate(db_session, monkeypatch, case):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES")
    text = TEXT
    stop = "46789.4835"
    if case == "missing_stop":
        text = text.replace("وقف الخسارة: 46,789.4835\n", "")
        stop = None
    if case == "bad_total":
        text = text.replace("الحصة: 20%", "الحصة: 10%")
    if case == "no_market":
        text = text.replace(" · العقود الآجلة", "")
    reply = {"status": "success", "data": {"asset": "BTCUSDT", "side": "SHORT", "entry": "46568",
        "stop_loss": stop, "targets": [{"price": p, "close_percent": n} for p, n in zip(
            ("46464.7842", "46418.2263", "46371.6684"),
            (50 if case == "mismatched_share" else 30, 30 if case == "mismatched_share" else 50, 10 if case == "bad_total" else 20))]}}
    decision, unread = await route.route_text_ai_first_verified(route.NO_LOCAL, text,
        AsyncMock(return_value=reply), retain_missing_stop=True)
    decision, contract = gate_ai_decision(decision, text, route.NO_LOCAL)
    record = live_record(decision, text, route.NO_LOCAL, None, contract)
    record["unread_numbers"] = unread
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    reading = handler._json_safe_reading(decision.data)
    receipt.metadata_json = {**receipt.metadata_json, "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    provider = FakeProvider()
    outcome = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=1, provider=provider)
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
    else:
        assert "46789.4835" in card and "حقول ناقصة: سعر الوقف" not in card
    if case == "bad_total":
        assert "مجموع الحصص المكتوبة 90%" in card and provider.calls == 0
    elif case == "mismatched_share":
        assert "تعذّر ربط كل حصة" in card and provider.calls == 0
    elif case != "missing_stop":
        assert projection["status"] == "SUCCESS", projection
        assert projection["canonical"]["market"] == "FUTURES"
        assert not handler._semantic_review_block(item) and provider.calls > 0
        assert "حقول تحتاج تصحيحًا" not in card
        assert all(x in card for x in ("الهدف 1 TP1", "الهدف 2 TP2", "الهدف 3 TP3", "46464.7842", "46418.2263", "46371.6684", "30%", "50%", "20%"))
    assert "وقت النشر: 2026-12-20 11:28:01 (توقيت عدن)" in card
    assert "AUTO_PROGRESS_BLOCKED" not in card and "SEMANTIC_REVIEW_REQUIRED" not in card
    assert "بيع SHORT · العقود الآجلة Futures" in card
    assert "وقف الخسارة Stop Loss:" in card
    assert "الدخول Entry:" in card
    assert ("افتراضي، غير مذكور" in card) == (case == "no_market")
    if case in {"missing_stop", "bad_total", "mismatched_share"}:
        assert card.count("لا محاكاة بعد:") == 1
        assert card.count("مجموع الحصص المكتوبة") == (1 if case == "bad_total" else 0)
        assert "القيم قُرئت آلياً" not in card
