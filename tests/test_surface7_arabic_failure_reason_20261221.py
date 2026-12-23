"""Surface 7 remnant: a failed single-audit card explains itself in Arabic.

``failure_reason``/``error_type`` are internal vocabulary (``SANITY_*``
codes, static provider messages, exception class names). Every known cause
gets its Arabic explanation on the card, an unknown one an honest generic
Arabic line, and neither the raw code/message nor the class name is printed
— once, not beside its own explanation.

Also the committed regression for the public channel refresh of a closed
card through the real refresh handler (not only the presenter/edit): an
unlinked card carries the recorded close details into the edited text,
a linked one stays concise with the details behind «فتح التحليل».
"""
import inspect
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.interfaces.telegram import management_handlers as h
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card

BASE = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95",
        "targets": [{"price": "110", "close_percent": 100}]}


def _card(**replay):
    return build_single_result_card(BASE, replay_result=replay).text


@pytest.mark.parametrize("replay,arabic,raw", [
    # Both SANITY_* codes present in the source, with and without the
    # producer's colon suffix; an unknown SANITY_* code is not interpreted
    # as a price-sanity cause (closed set only) and falls to the generic.
    ({"replay_status": "FAILED", "failure_reason": "SANITY_ENTRY_IMPLAUSIBLE",
      "error_type": "HistoricalSignalValidationError"},
     "سعر الدخول يبعد 10 أضعاف أو أكثر", "SANITY_ENTRY_IMPLAUSIBLE"),
    ({"replay_status": "FAILED",
      "failure_reason": "SANITY_ENTRY_IMPLAUSIBLE: the entry is 10x or more away",
      "error_type": "HistoricalSignalValidationError"},
     "سعر الدخول يبعد 10 أضعاف أو أكثر", "SANITY_ENTRY_IMPLAUSIBLE"),
    ({"replay_status": "FAILED", "failure_reason": "SANITY_TARGET_WRONG_SIDE",
      "error_type": "HistoricalSignalValidationError"},
     "أحد الأهداف في الجهة الخاطئة من سعر الدخول", "SANITY_TARGET_WRONG_SIDE"),
    ({"replay_status": "FAILED", "failure_reason": "SANITY_FUTURE_CHECK",
      "error_type": "HistoricalSignalValidationError"},
     "لم تجتز فحص الصلاحية", "SANITY_FUTURE_CHECK"),
    # Provider failure: static provider message and/or provider class name.
    ({"replay_status": "FAILED",
      "failure_reason": "Historical candle provider is unavailable (HTTP 451)"},
     "تعذر جلب بيانات الشموع التاريخية من المصدر", "Historical candle"),
    ({"replay_status": "FAILED", "error_type": "HistoricalMarketProviderError"},
     "تعذر جلب بيانات الشموع التاريخية من المصدر", "HistoricalMarketProviderError"),
    ({"replay_status": "FAILED", "error_type": "HistoricalProviderThrottled"},
     "تعذر جلب بيانات الشموع التاريخية من المصدر", "HistoricalProviderThrottled"),
    ({"replay_status": "PROVIDER_UNAVAILABLE",
      "failure_reason": "Historical candle symbol is invalid"},
     "تعذر جلب بيانات الشموع التاريخية من المصدر", "Historical candle"),
    # Stored no-evidence reason and the other validation-reason codes.
    ({"replay_status": "FAILED",
      "failure_reason": "Historical candle provider returned no evidence"},
     "لا توجد شموع مكتملة من المنصة", "no evidence"),
    ({"replay_status": "FAILED", "failure_reason": "INVALID_OHLCV_VALUES",
      "error_type": "HistoricalSignalValidationError"},
     "بيانات الشموع التاريخية الواصلة غير صالحة", "INVALID_OHLCV_VALUES"),
    ({"replay_status": "FAILED", "failure_reason": "CANDLE_AFTER_REPLAY_END",
      "error_type": "HistoricalSignalValidationError"},
     "بعد نهاية فترة المحاكاة", "CANDLE_AFTER_REPLAY_END"),
    ({"replay_status": "FAILED", "error_type": "HistoricalSignalValidationError"},
     "لم تجتز فحص الصلاحية", "HistoricalSignalValidationError"),
    # Unknown cause: honest generic Arabic, nothing invented, nothing raw.
    ({"replay_status": "FAILED", "failure_reason": "SOME_FUTURE_CODE_X"},
     "تعذر تشغيل المحاكاة (خطأ داخلي)", "SOME_FUTURE_CODE_X"),
    ({"replay_status": "FAILED", "error_type": "KeyError"},
     "تعذر تشغيل المحاكاة (خطأ داخلي)", "KeyError"),
    ({"replay_status": "REPLAY_FAILED", "error_type": "ValueError"},
     "تعذر تشغيل المحاكاة (خطأ داخلي)", "ValueError"),
])
def test_failed_card_reason_arabic_never_raw(replay, arabic, raw):
    text = _card(**replay)
    assert arabic in text
    assert raw not in text
    for internal in ("SANITY_", "HistoricalMarketProviderError",
                     "HistoricalSignalValidationError", "Historical candle"):
        assert internal not in text


def test_failed_sanity_card_explains_once_without_the_code():
    text = _card(replay_status="FAILED", failure_reason="SANITY_ENTRY_IMPLAUSIBLE",
                 error_type="HistoricalSignalValidationError")
    assert "SANITY_ENTRY_IMPLAUSIBLE" not in text
    assert text.count("سعر الدخول يبعد 10 أضعاف أو أكثر") == 1
    assert "السبب: لم تُشغَّل المحاكاة" in text


def test_measurement_unavailable_branch_reason_arabic_not_raw():
    # Provider cause already stated by the unavailable card: not repeated,
    # and the raw provider message never appears.
    provider = _card(replay_status="FAILED", measurement_unavailable="PROVIDER_ERROR",
                     failure_reason="Historical candle provider is unavailable (HTTP 451)",
                     error_type="HistoricalMarketProviderError")
    assert "تعذر جلب بيانات السوق من المزود" in provider
    assert "Historical candle" not in provider and "HTTP 451" not in provider
    assert "السبب:" not in provider
    # A sanity cause is not stated by that card, so it is named once, Arabic.
    sanity = _card(replay_status="FAILED", measurement_unavailable="PARTIAL_COVERAGE",
                   failure_reason="SANITY_TARGET_WRONG_SIDE",
                   error_type="HistoricalSignalValidationError")
    assert "السبب: لم تُشغَّل المحاكاة: أحد الأهداف في الجهة الخاطئة" in sanity
    assert "SANITY_TARGET_WRONG_SIDE" not in sanity
    assert sanity.count("أحد الأهداف في الجهة الخاطئة") == 1


async def _run_public_refresh(monkeypatch, source_result, **rec_overrides):
    """Drive the real public-refresh handler on one closed channel card.

    ``source_result`` is what the scalar-source lookup returns: ``None``
    for an unlinked card, or a bound delivery for a linked one.
    """
    from capitalguard.infrastructure.notify.telegram import TelegramNotifier

    rec = NS(
        id=7, asset=NS(value="BTCUSDT"), side=NS(value="LONG"), market="Futures",
        live_price=None, entry=Decimal("100"), stop_loss=Decimal("95"),
        targets=NS(values=[{"price": "110", "close_percent": 100}]),
        status="CLOSED",
        events=[NS(event_type="SL_HIT", event_data={}, event_timestamp=None)],
        notes="", source_type="ANALYST_RECOMMENDATION", public_ref=None,
        display_ref=None, native_order_kind=None, entry_plan_terms=None,
        open_size_percent=Decimal("0"), leverage_x=None,
        exit_price=Decimal("95"))
    for key, value in rec_overrides.items():
        setattr(rec, key, value)
    lifecycle = NS(repo=NS(get=lambda session, key: rec, _to_entity=lambda row: row))
    monkeypatch.setattr(h, "get_service", lambda *_args: lifecycle)
    lookups = []

    def source(_session, **scope):
        lookups.append(scope)
        return source_result

    monkeypatch.setattr(h, "resolve_scalar_source", source)
    notifier = TelegramNotifier.__new__(TelegramNotifier)
    notifier.card_quote_reader = None
    notifier.native_spot_card_quote_reader = None
    bot = NS(username="FixtureBot", edit_message_text=AsyncMock())
    ctx = NS(bot_data={"services": {"notifier": notifier}}, bot=bot)
    query = NS(data="rec:refresh:7",
               message=NS(chat_id=-101, message_id=87), answer=AsyncMock())
    update = NS(callback_query=query, effective_chat=NS(type="channel"))
    await inspect.unwrap(h.on_public_refresh_callback)(
        update, ctx, None, db_user=NS(is_active=True))
    return lookups, bot, query


@pytest.mark.asyncio
async def test_public_refresh_closed_unlinked_card_carries_recorded_close(monkeypatch):
    """The real public-refresh handler edits a closed, unlinked channel card
    with its recorded close reason/exit/return (no analysis link bound)."""
    lookups, bot, query = await _run_public_refresh(monkeypatch, None)

    assert lookups == [{"rec_id": 7, "channel_id": -101, "message_id": 87}]
    kwargs = bot.edit_message_text.await_args.kwargs
    assert (kwargs["chat_id"], kwargs["message_id"]) == (-101, 87)
    text = kwargs["text"]
    assert "🏁 Closed" in text and "│ 🏁 <b>Result: -5.00%</b>" in text
    assert "Last Exit" not in text and "الأساس:" not in text
    assert query.answer.await_args.args[0] == "✅ تم تحديث البطاقة"


@pytest.mark.asyncio
async def test_public_refresh_closed_linked_card_stays_concise(monkeypatch):
    """The same handler on a closed card WITH a bound analysis delivery:
    the recorded close details stay behind «فتح التحليل» and do not enter
    the edited channel text; the card is concise (analysis button only)."""
    lookups, bot, query = await _run_public_refresh(
        monkeypatch, NS(delivery_id=55))

    assert lookups == [{"rec_id": 7, "channel_id": -101, "message_id": 87}]
    kwargs = bot.edit_message_text.await_args.kwargs
    assert (kwargs["chat_id"], kwargs["message_id"]) == (-101, 87)
    text = kwargs["text"]
    assert "│ 🏁 <b>Result: -5.00%</b>" in text
    for detail in ("سبب الإغلاق", "آخر سعر خروج", "الأساس:"):
        assert detail not in text, detail
    buttons = [b for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert [b.text for b in buttons] == ["👁️ متابعة التوصية", "🛡️ سجل التوصية"]
    assert buttons[1].url == "https://t.me/FixtureBot?start=analysis_post_55"
    assert query.answer.await_args.args[0] == (
        "تم تحديث بطاقة التوصية. افتح التحليل للاطّلاع على التفاصيل.")


# --- v4 callback branches: missing close reason/return, closed pre-entry ---

@pytest.mark.asyncio
async def test_public_refresh_closed_without_close_reason_or_return(monkeypatch):
    """Real handler, closed unlinked card whose record holds no terminal
    event and no exit price: no close reason, exit, or return is invented
    on the edited text; the card still updates and answers honestly."""
    lookups, bot, query = await _run_public_refresh(
        monkeypatch, None, events=[], exit_price=None)

    assert lookups == [{"rec_id": 7, "channel_id": -101, "message_id": 87}]
    text = bot.edit_message_text.await_args.kwargs["text"]
    for invented in ("سبب الإغلاق", "آخر سعر خروج", "عائد سعري", "الأساس:",
                     "أُغلق المتبقي بالوقف", "-5.00%"):
        assert invented not in text, invented
    assert query.answer.await_args.args[0] == "✅ تم تحديث البطاقة"


@pytest.mark.asyncio
async def test_public_refresh_closed_before_entry_no_market_result(monkeypatch):
    """Real handler, pre-entry termination (cancelled while pending, no
    activation/final close/exit): the edited card says cancelled before
    activation and carries no close reason, exit, or return."""
    lookups, bot, query = await _run_public_refresh(
        monkeypatch, None,
        events=[NS(event_type="PENDING_CANCELLED", event_data={},
                   event_timestamp=None)],
        exit_price=None)

    assert lookups == [{"rec_id": 7, "channel_id": -101, "message_id": 87}]
    text = bot.edit_message_text.await_args.kwargs["text"]
    assert "🚫 Cancelled before entry" in text and "No entry · No result" in text
    for invented in ("سبب الإغلاق", "آخر سعر خروج", "عائد سعري", "الأساس:"):
        assert invented not in text, invented
    assert query.answer.await_args.args[0] == "✅ تم تحديث البطاقة"


# --- v4 blocker 5: producer reason reaches the card through the consumer ---

def _seed_ai_reading(db_session, batch_receipt_revision, text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures"):
    """Attach the AI reading that is the record (local interpreters abolished
    2026-12-22 19:52): without it the projection is INCOMPLETE and the item
    correctly stays REVIEW_REQUIRED before any replay."""
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_semantic_materialization_service import (
        HistoricalSemanticMaterializationService)
    _batch, receipt, revision = batch_receipt_revision
    reading = {"side": "LONG", "asset": "BTCUSDT", "entry": "100", "stop_loss": "90",
               "market": "FUTURES",
               "targets": [{"price": "110", "pct_observed": True, "close_percent": 100.0}]}
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": reading,
              "raw_text_sha256": raw_text_sha256(text),
              "contract": {"fields": {k: {"status": "EXTRACTED", "value": reading.get(k)}
                                      for k in ("side", "asset", "entry", "stop_loss")},
                           "missing": [], "conflicting": []},
              "gate": {"applied": False, "unverified": []}}
    receipt.metadata_json = {**(receipt.metadata_json or {}),
                             "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id, default_market="FUTURES")
    assert projection["status"] == "SUCCESS", projection


@pytest.mark.parametrize("candles,code,arabic", [
    # A candle after replay_end: producer sets CANDLE_AFTER_REPLAY_END.
    ("after_end", "CANDLE_AFTER_REPLAY_END", "بعد نهاية فترة المحاكاة"),
    # Negative volume (zero volume is a real no-trade minute and accepted):
    # producer sets INVALID_OHLCV_VALUES; the Arabic label must say exactly
    # what the producer proves — non-positive prices, or missing/negative
    # volume — never "non-positive volume".
    ("negative_volume", "INVALID_OHLCV_VALUES",
     "أسعار غير موجبة أو حجم مفقود أو سالب"),
])
def test_replay_validation_reason_reaches_card_via_forwarding_consumer(
        db_session, candles, code, arabic):
    """Real producer/consumer path, no direct card injection of the code:
    auto_progress_canonical_batch -> replay_g6 -> replay_candles raises with
    exc.reason -> the forwarding consumer passes the known code in the item
    -> the card names that specific Arabic cause, not the generic line and
    never the raw code or exception text."""
    from datetime import timedelta

    from capitalguard.application.services.historical_forwarding_service import (
        HistoricalForwardingService)
    from capitalguard.application.services.historical_market_replay_service import (
        MarketCandle)
    from tests.test_historical_forwarding_auto_progression import (
        FakeProvider, SOURCE_TIME, _auto_batch, _candles)

    batch, receipt, revision, _ = _auto_batch(
        db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _seed_ai_reading(db_session, (batch, receipt, revision))
    if candles == "after_end":
        bad = _candles() + [MarketCandle(
            asset="BTCUSDT", market="Futures",
            open_time=SOURCE_TIME + timedelta(minutes=30),
            open=100, high=101, low=99, close=100, volume=1,
            data_source="FAKE")]
    else:
        bad = [MarketCandle(
            asset="BTCUSDT", market="Futures", open_time=SOURCE_TIME,
            open=100, high=101, low=99, close=100, volume=-1,
            data_source="FAKE")]
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
        provider=FakeProvider(bad))
    item = result["items"][0]
    assert item["status"] == "REPLAY_FAILED"
    assert item["failure_reason"] == code
    text = build_single_result_card(BASE, replay_result=item).text
    assert arabic in text
    assert "لم تجتز فحص الصلاحية" not in text  # not the generic line
    assert code not in text
    assert "Market candle is after" not in text
    assert "OHLCV candle values" not in text
    assert "حجم غير موجب" not in text and "حجم غير موجبة" not in text


def test_zero_volume_candle_is_not_invalid_ohlcv(db_session):
    """The producer accepts volume 0 (a real no-trade minute): the same real
    path must not fail it as INVALID_OHLCV_VALUES — the corrected label and
    the producer agree."""
    from datetime import timedelta

    from capitalguard.application.services.historical_forwarding_service import (
        HistoricalForwardingService)
    from capitalguard.application.services.historical_market_replay_service import (
        MarketCandle)
    from tests.test_historical_forwarding_auto_progression import (
        FakeProvider, SOURCE_TIME, _auto_batch)

    batch, receipt, revision, _ = _auto_batch(
        db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    _seed_ai_reading(db_session, (batch, receipt, revision))
    candles = [MarketCandle(
        asset="BTCUSDT", market="Futures",
        open_time=SOURCE_TIME + timedelta(minutes=5 * i),
        open=100, high=111, low=99, close=100, volume=0,
        data_source="FAKE") for i in range(3)]
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id,
        replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
        provider=FakeProvider(candles))
    item = result["items"][0]
    assert item.get("failure_reason") != "INVALID_OHLCV_VALUES"
    assert item["status"] == "REPLAYED"


def test_known_failure_reason_closed_set_only():
    """Reviewer probe on v4: an unknown SANITY_* prefix must not leak.

    Only the closed ``HistoricalValidationReason`` set passes; an unknown
    reason value, or an unknown SANITY_* leading the exception text, stays
    None so the card shows its honest generic line.
    """
    from capitalguard.application.services.historical_forwarding_service import (
        _known_failure_reason)
    from capitalguard.application.services.historical_signal_service import (
        HistoricalSignalValidationError, HistoricalValidationReason)

    # Known causes pass, by enum and by stored value.
    for reason in HistoricalValidationReason:
        exc = HistoricalSignalValidationError("x", reason=reason)
        assert _known_failure_reason(exc) == reason.value
    # Unknown reason with a SANITY_* text prefix: no leak.
    exc = HistoricalSignalValidationError(
        "SANITY_FUTURE_CHECK: unknown", reason="NOT_IN_ENUM")
    assert _known_failure_reason(exc) is None
    # The unknown value itself carrying the prefix: no leak.
    exc = HistoricalSignalValidationError(
        "SANITY_FUTURE_CHECK: unknown", reason="SANITY_FUTURE_CHECK")
    assert _known_failure_reason(exc) is None
    # No reason at all, SANITY_* text only: no leak (producer always sets
    # the enum for the two known SANITY causes).
    exc = HistoricalSignalValidationError("SANITY_ENTRY_IMPLAUSIBLE: x")
    assert _known_failure_reason(exc) is None
