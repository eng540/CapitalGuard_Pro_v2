"""Creation-acceptance gaps proven live 2026-12-26 11:31 Aden.

Realistic prices: BTCUSDT 49,163.4 shown by the live bot at creation start
2026-12-26 11:22:03 Aden; edit snapshot 49,133.40 at 11:25:18 Aden;
external Finnhub Binance BTC/USDT 49,154.32 at 11:28:11 Aden (acceptance
report creation-acceptance-2026-12-26-1131.md). Entry 49,000 / SL 47,000 /
TP 50,000+51,000 are that live sample's own levels.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace as NS

from capitalguard.infrastructure.market.card_quotes import (
    CardObservedQuote, StreamCardQuotes)
from capitalguard.interfaces.telegram.ui_texts import (
    build_channel_analysis_text, build_channel_face_text,
    build_review_text_with_price, price_source_label_ar)

SNAP_AT = datetime(2026, 12, 26, 8, 25, 18, tzinfo=timezone.utc)  # 11:25:18 Aden


def rec(**over):
    base = dict(
        asset="BTCUSDT", side="LONG", status="PENDING", order_type="LIMIT",
        market="Futures", leverage_x=None, entry=Decimal(49000),
        stop_loss=Decimal(47000),
        targets=NS(values=[NS(price=Decimal(50000), close_percent=50),
                           NS(price=Decimal(51000), close_percent=50)]),
        events=[], open_size_percent=None, exit_price=None, closed_at=None,
        activated_at=None, created_at=None, native_order_kind=None,
        native_acceptance_revision=None, entry_plan_terms=None,
        profit_stop_mode="NONE", profit_stop_active=False,
        profit_stop_price=None, entry_activation_price=None,
        display_ref="AN-000001/R-000001", public_ref=None, valid_until=None,
    )
    base.update(over)
    return NS(**base)


def plan_rec(weights):
    prices = ["49150", "48900", "48600"][:len(weights)]
    return rec(native_order_kind="PLAN", entry=Decimal(prices[0]),
               entry_plan_terms={
                   "legs": [{"kind": "LIMIT", "price": p, "weight": w}
                            for p, w in zip(prices, weights)],
                   "close_interval_ms": None, "close_inclusive": True})


# --- 1) price source + time named -------------------------------------------

def test_source_label_names_binance_venues_and_declares_unknown():
    assert price_source_label_ar("BINANCE_WS", "FUTURES") == "Binance USD-M Futures"
    assert price_source_label_ar("BINANCE_REST", "SPOT") == "Binance Spot"
    assert price_source_label_ar("Binance", "Futures") == "Binance USD-M Futures"
    assert price_source_label_ar(None, "FUTURES") == "المصدر غير مسجل"
    assert price_source_label_ar("SOME_INTERNAL_CODE", "FUTURES") == "المصدر غير مسجل"
    assert price_source_label_ar("BINANCE_WS", None) == "المصدر غير مسجل"


def test_analysis_snapshot_names_source_and_time():
    quote = CardObservedQuote("BTCUSDT", "FUTURES", "BINANCE_WS",
                              Decimal("49133.40"), SNAP_AT)
    text = build_channel_analysis_text(rec(), observed_quote=quote)
    assert "لقطة سعر عند التحرير: <code>49,133.40</code>" in text
    assert "Binance USD-M Futures" in text
    assert "2026-12-26 11:25:18 Aden" in text


def test_analysis_without_snapshot_declares_source_unrecorded():
    text = build_channel_analysis_text(rec())
    assert "Price: Unavailable" in text and "المصدر غير مسجل" in text


def test_creation_start_line_names_price_source_and_time():
    from capitalguard.interfaces.telegram.conversation_handlers import (
        _live_price_line)
    line = _live_price_line(
        {"price": 49163.4, "source": "Binance", "market": "FUTURES",
         "observed_at": "2026-12-26T08:22:03+00:00"}, "Futures")
    assert "49,163.4" in line and "Binance USD-M Futures" in line
    assert "11:22:03" in line and "Aden" in line
    # observed_at is read time (cache up to 10s), declared as such,
    # never presented as a market tick time.
    assert "وقت القراءة" in line and "ليس وقت نبضة السوق" in line
    assert "10 ثوانٍ" in line
    # A bare price with no quote record never invents a source.
    bare = _live_price_line({"price": 49163.4}, "Futures")
    assert "المصدر غير مسجل" in bare
    assert _live_price_line(None, "Futures") == ""


def test_preview_names_source_below_face_not_on_it():
    draft = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
             "order_type": "LIMIT", "entry": Decimal(49000),
             "stop_loss": Decimal(47000),
             "targets": [{"price": Decimal(50000), "close_percent": 50},
                         {"price": Decimal(51000), "close_percent": 50}],
             "notes": "", "leverage_x": None, "valid_until": None,
             "entry_plan_terms": None}
    quote = {"price": 49163.4, "source": "Binance", "market": "FUTURES",
             "observed_at": "2026-12-26T08:24:17+00:00"}
    text = build_review_text_with_price(draft, preview_quote=quote)
    face, _, below = text.rpartition("━━━━━━━━━━━━━━")
    assert "Binance" not in face and "49163" not in face  # face 2k: no current price
    assert "Binance USD-M Futures" in below and "11:24:17" in below
    assert "وقت القراءة" in below and "ليس وقت نبضة السوق" in below


# --- 2) funded / unfunded planned-capital basis ------------------------------

def test_single_entry_basis_declared_without_invented_share():
    text = build_channel_analysis_text(rec())
    assert "دخول مفرد" in text and "حصة الدخول غير مذكورة" in text
    face = build_channel_face_text(rec())
    assert "Single entry" in face and "share not stated" in face


def test_weighted_full_and_partial_planned_basis_declared():
    full = build_channel_analysis_text(plan_rec(["40", "35", "25"]))
    assert "100%" in full and "غير الممول المعلن" in full and "0%" in full in full
    assert "Planned 100%" in build_channel_face_text(plan_rec(["40", "35", "25"]))
    partial = build_channel_analysis_text(plan_rec(["40", "35", "10"]))
    assert "85%" in partial and "غير الممول المعلن" in partial and "15%" in partial in partial
    assert "رأس المال المخطط" in partial


def test_unstated_weights_basis_declared_not_invented():
    text = build_channel_analysis_text(plan_rec([None, "40"]))
    assert "غير مذكورة" in text and "المخطط <code>100%" not in text


def test_editable_preview_declares_partial_weighted_basis():
    # Live gap 2026-12-26 23:47 Aden: the editable preview for a partial
    # weighted plan (40+35+10 near BTCUSDT 49,423.40 Binance USD-M Futures
    # read 23:43:07 Aden) showed leg weights only, never the declared
    # unfunded remainder or the planned-capital basis.
    from capitalguard.interfaces.telegram.text_signal_handler import (
        render_preview_card)
    preview = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
               "order_type": "LIMIT", "entry": Decimal(49250),
               "stop_loss": Decimal(47750),
               "targets": [{"price": Decimal(50400), "close_percent": 50},
                           {"price": Decimal(51700), "close_percent": 50}],
               "entry_terms": [{"price": Decimal(49250), "weight": Decimal(40)},
                               {"price": Decimal(48950), "weight": Decimal(35)},
                               {"price": Decimal(48650), "weight": Decimal(10)}]}
    text = render_preview_card(preview)
    assert "المخطط <code>85%</code>" in text
    assert "غير الممول المعلن <code>15%</code>" in text
    assert "رأس المال المخطط" in text and "بلا تطبيع" in text


def test_editable_preview_basis_full_zone_unstated_and_single():
    from capitalguard.interfaces.telegram.text_signal_handler import (
        render_preview_card)
    base = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
            "order_type": "LIMIT", "entry": Decimal(49250),
            "stop_loss": Decimal(47750),
            "targets": [{"price": Decimal(50400), "close_percent": 100}]}
    full = render_preview_card({**base, "entry_terms": [
        {"price": Decimal(49250), "weight": Decimal(40)},
        {"price": Decimal(48950), "weight": Decimal(35)},
        {"price": Decimal(48650), "weight": Decimal(25)}]})
    assert "المخطط <code>100%</code>" in full
    assert "غير الممول المعلن <code>0%</code>" in full
    zone = render_preview_card({**base, "entry_terms": [
        {"price": Decimal(49250), "price_to": Decimal(48950), "weight": None}]})
    assert "المخطط <code>100%</code>" in zone and "منطقة" in zone
    unstated = render_preview_card({**base, "entry_terms": [
        {"price": Decimal(49250), "weight": None},
        {"price": Decimal(48950), "weight": Decimal(40)}]})
    assert "حصص الدخول غير مذكورة" in unstated
    assert "المخطط <code>100%" not in unstated
    single = render_preview_card(base)
    assert "دخول مفرد" in single and "حصة الدخول غير مذكورة" in single
    # Reviewer HOLD a89b7dda: an explicit non-100 zone weight must never
    # render a contradictory planned 100% / unfunded 0% basis line.
    bad_zone = render_preview_card({**base, "entry_terms": [
        {"price": Decimal(49250), "price_to": Decimal(48950),
         "weight": Decimal(50)}]})
    assert "حصة المنطقة المكتوبة غير صالحة" in bad_zone
    assert "المخطط <code>100%</code>" not in bad_zone
    assert "غير الممول المعلن <code>0%</code>" not in bad_zone


def test_preview_declares_basis_below_face():
    draft = {"asset": "BTCUSDT", "side": "LONG", "market": "Futures",
             "order_type": "LIMIT", "entry": Decimal(49000),
             "stop_loss": Decimal(47000),
             "targets": [{"price": Decimal(50000), "close_percent": 50}],
             "notes": "", "leverage_x": None, "valid_until": None,
             "entry_plan_terms": None}
    text = build_review_text_with_price(draft)
    assert "دخول مفرد" in text and "حصة الدخول غير مذكورة" in text


# --- 3) creation errors in Arabic at the display surface ---------------------

def test_prices_errors_are_arabic():
    from capitalguard.interfaces.telegram import conversation_handlers as ch
    for raw in ("Entry and SL must be positive finite Decimals.",
                "LONG targets must be > Entry.",
                "SHORT targets must be < Entry.",
                "LONG SL must be < Entry.",
                "Targets must be a non-empty list.",
                "Targets close percentages must total at most 100.",
                "Side must be LONG or SHORT.",
                "Entry and SL cannot be equal.",
                "Target 2 price invalid (must be > 0)."):
        shown = ch._safe_prices_error(ValueError(raw))
        assert shown != raw and any("\u0600" <= c <= "\u06ff" for c in shown), raw
    assert ch._safe_prices_error(ValueError("driver exploded")) == ch._GENERIC_PRICES_ERROR


def test_forward_validation_errors_are_arabic():
    from capitalguard.interfaces.telegram import forward_parsing_handler as fh
    for raw in ("Entry and SL must be positive finite Decimals.",
                "LONG targets must be > Entry."):
        shown = fh._forward_error_text(ValueError(raw))
        assert shown != raw and any("\u0600" <= c <= "\u06ff" for c in shown)
    shown = fh._forward_error_text(ValueError("driver exploded"))
    assert any("\u0600" <= c <= "\u06ff" for c in shown)


# --- 4) exhausted delivery alarm names destination and reason ----------------

def test_delivery_alarm_names_destination_operation_attempts_reason(db_session):
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import (
        Channel, PublicationDelivery, User)
    owner = User(telegram_user_id=777001, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    db_session.add(Channel(analyst_id=owner.id, telegram_channel_id=-1005663180771,
                           title="CG Test Lab Channel", is_active=True))
    delivery = PublicationDelivery(
        recommendation_id=None, user_trade_id=None,
        telegram_channel_id=-1005663180771, operation="REPLY", status="FAILED",
        idempotency_key="gaps:exhausted:1", attempts=5,
        last_error="TELEGRAM_FORBIDDEN", payload_json={},
        next_attempt_at=SNAP_AT)
    db_session.add(delivery); db_session.flush()
    svc = PublicationOutboxService.__new__(PublicationOutboxService)
    alarms = svc._enqueue_delivery_alarm(
        db_session, delivery, kind="exhausted",
        reason_ar="",  # no manual reason: derived from the row's last_error
        recipients_override={777001})
    db_session.flush()
    text = alarms[0].payload_json["text"]
    assert "CG Test Lab Channel" in text          # destination named
    assert "إشعار حدث" in text                     # operation named in Arabic
    assert "5" in text                             # attempts named
    assert "رفض تيليغرام" in text                  # reason named
    assert "TELEGRAM_FORBIDDEN" not in text        # internal code stays internal


def test_delivery_alarm_declares_unrecorded_destination_and_reason(db_session):
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import PublicationDelivery
    delivery = PublicationDelivery(
        recommendation_id=None, user_trade_id=None,
        telegram_channel_id=-1009999999999, operation="REPLY", status="FAILED",
        idempotency_key="gaps:exhausted:2", attempts=5,
        last_error=None, payload_json={}, next_attempt_at=SNAP_AT)
    db_session.add(delivery); db_session.flush()
    svc = PublicationOutboxService.__new__(PublicationOutboxService)
    alarms = svc._enqueue_delivery_alarm(
        db_session, delivery, kind="exhausted", reason_ar="",
        recipients_override={777001})
    db_session.flush()
    text = alarms[0].payload_json["text"]
    assert "الوجهة غير مسجلة" in text and "السبب التفصيلي غير مسجل" in text


# --- 5) /ops_status shows the latest stream price ----------------------------

def test_stream_quotes_latest_retains_last_tick_beyond_display_age(monkeypatch):
    from capitalguard.infrastructure.market import card_quotes
    quotes = StreamCardQuotes()
    now = datetime.now(timezone.utc)
    # Drive the module clock (time.time(), the seam observe/get age
    # against) so the retained tick can be aged through the public
    # contract alone, without injecting internal storage.
    clock = [now]
    monkeypatch.setattr(card_quotes, "time",
                        NS(time=lambda: clock[0].timestamp()))
    stamp = int(now.timestamp() * 1000)
    quotes.observe("Futures", {"symbol": "BTCUSDT", "price": "49163.4",
                               "venue_ts": stamp,
                               "replay": False})
    latest = quotes.latest()
    assert latest is not None and latest.symbol == "BTCUSDT"
    assert latest.price == Decimal("49163.4") and latest.source == "BINANCE_WS"
    assert quotes.get("BTCUSDT", "Futures") is not None
    # Age the retained tick past display age: get() refuses it, latest()
    # still proves when the stream last ticked, with the same tick.
    clock[0] = now + timedelta(minutes=9)
    assert quotes.get("BTCUSDT", "Futures") is None
    aged = quotes.latest()
    assert aged is not None and aged.symbol == "BTCUSDT"
    assert aged.price == Decimal("49163.4") and aged.source == "BINANCE_WS"
    assert aged.observed_at == datetime.fromtimestamp(stamp / 1000, timezone.utc)


def test_ops_status_shows_latest_price_source_time_or_declares_absence(db_session):
    from capitalguard.application.services import owner_operations as ops
    now = SNAP_AT + timedelta(minutes=7)
    quote = CardObservedQuote("BTCUSDT", "FUTURES", "BINANCE_WS",
                              Decimal("49133.40"), SNAP_AT)
    text = ops.owner_operations_text(db_session, now=now, latest_quote=quote)
    assert "آخر سعر بث" in text and "BTCUSDT" in text
    assert "49,133.4" in text and "Binance USD-M Futures" in text
    assert "11:25:18" in text
    absent = ops.owner_operations_text(db_session, now=now)
    assert "آخر سعر بث" in absent and "غير متاح" in absent


def test_delivery_alarm_escapes_channel_title_tags(db_session):
    """HTML parse mode: a stored channel title carrying tags is escaped,
    so it can neither break the alarm send nor inject markup."""
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import (
        Channel, PublicationDelivery, User)
    owner = User(telegram_user_id=777002, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    db_session.add(Channel(
        analyst_id=owner.id, telegram_channel_id=-1005663180772,
        title='<b>CG</b> & <a href="https://example.invalid">Lab</a>',
        is_active=True))
    delivery = PublicationDelivery(
        recommendation_id=None, user_trade_id=None,
        telegram_channel_id=-1005663180772, operation="REPLY", status="FAILED",
        idempotency_key="gaps:exhausted:tags", attempts=5,
        last_error="TELEGRAM_SEND_REJECTED", payload_json={},
        next_attempt_at=SNAP_AT)
    db_session.add(delivery); db_session.flush()
    svc = PublicationOutboxService.__new__(PublicationOutboxService)
    alarms = svc._enqueue_delivery_alarm(
        db_session, delivery, kind="exhausted", reason_ar="",
        recipients_override={777002})
    db_session.flush()
    text = alarms[0].payload_json["text"]
    assert "&lt;b&gt;CG&lt;/b&gt; &amp; &lt;a href=" in text
    assert "<b>CG</b>" not in text and '<a href=' not in text
    assert "رفض تيليغرام إرسال الرسالة" in text  # derived from the row code
    assert "TELEGRAM_SEND_REJECTED" not in text


def test_delivery_alarm_unknown_row_code_is_declared_general(db_session):
    """An unknown last_error code renders an explicitly declared general
    reason: no invented detail, no raw internal code, and a caller's
    generic text never overrides the row."""
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import PublicationDelivery
    delivery = PublicationDelivery(
        recommendation_id=None, user_trade_id=None,
        telegram_channel_id=-1009999999998, operation="REPLY", status="FAILED",
        idempotency_key="gaps:exhausted:unknown", attempts=5,
        last_error="SomeTransportError:status=502", payload_json={},
        next_attempt_at=SNAP_AT)
    db_session.add(delivery); db_session.flush()
    svc = PublicationOutboxService.__new__(PublicationOutboxService)
    alarms = svc._enqueue_delivery_alarm(
        db_session, delivery, kind="exhausted",
        reason_ar="سبب عام ثابت من المستدعي",
        recipients_override={777001})
    db_session.flush()
    text = alarms[0].payload_json["text"]
    assert "سبب عام معلن" in text and "غير معروف من سجل التسليم" in text
    assert "SomeTransportError" not in text
    assert "سبب عام ثابت من المستدعي" not in text


def test_stale_update_exhaustion_alarm_derives_reason_from_row(
        db_session, monkeypatch):
    """Real natural path (recover_stale_processing, the ~3105 caller):
    the row's own last_error, set by recovery itself, becomes the alarm
    reason; nothing is passed in manually."""
    from contextlib import contextmanager
    from unittest.mock import MagicMock
    from capitalguard.application.services import (
        publication_outbox_service as outbox_mod)
    from capitalguard.application.services.publication_outbox_service import (
        PublicationOutboxService)
    from capitalguard.infrastructure.db.models import (
        Channel, OrderTypeEnum, PublicationDelivery, Recommendation,
        RecommendationStatusEnum, User)
    from capitalguard.infrastructure.db.repository import (
        RecommendationRepository)
    owner = User(telegram_user_id=777003, user_type="ANALYST", is_active=True)
    db_session.add(owner); db_session.flush()
    db_session.add(Channel(analyst_id=owner.id,
                           telegram_channel_id=-1005663180773,
                           title="CG <i>Lab</i>", is_active=True))
    rec_row = Recommendation(
        analyst_id=owner.id, asset="BTCUSDT", side="LONG",
        entry=Decimal(49000), stop_loss=Decimal(47000),
        targets=[{"price": "50000", "close_percent": 100.0}],
        status=RecommendationStatusEnum.PENDING,
        order_type=OrderTypeEnum.LIMIT, market="Futures")
    db_session.add(rec_row); db_session.flush()
    delivery = PublicationDelivery(
        recommendation_id=rec_row.id, user_trade_id=None,
        telegram_channel_id=-1005663180773, operation="UPDATE",
        status="PROCESSING", idempotency_key="gaps:stale-update:1",
        attempts=8, last_error=None,
        payload_json={"confirmed_failures": 8},
        next_attempt_at=SNAP_AT)
    db_session.add(delivery); db_session.flush()
    stale_at = datetime.now(timezone.utc) - timedelta(seconds=601)
    db_session.query(PublicationDelivery).filter_by(id=delivery.id).update(
        {"updated_at": stale_at})
    db_session.flush()

    @contextmanager
    def scope():
        yield db_session
    monkeypatch.setattr(outbox_mod, "session_scope", scope)
    svc = PublicationOutboxService(RecommendationRepository(), MagicMock())
    assert svc.recover_stale_processing() == 1
    db_session.flush()
    row = db_session.query(PublicationDelivery).filter_by(
        id=delivery.id).one()
    assert row.status == "FAILED" and row.last_error == "STALE_PROCESSING"
    alarms = db_session.query(PublicationDelivery).filter_by(
        operation="DELIVERY_ALERT").all()
    assert alarms, "exhaustion alarm enqueued by the natural path"
    text = alarms[0].payload_json["text"]
    assert "توقفت معالجة التسليم قبل اكتمالها" in text  # from the row code
    assert "STALE_PROCESSING" not in text
    assert "CG &lt;i&gt;Lab&lt;/i&gt;" in text and "<i>Lab</i>" not in text
    assert "تحديث البطاقة" in text and "8" in text
