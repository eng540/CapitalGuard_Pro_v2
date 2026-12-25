"""C summary contract tests (owner 153857997 / evaluation item 4 of 153273711).

Fixtures mirror the actual producer shapes: a Recommendation-like record carries a status enum,
events with (event_type, event_data, event_timestamp), a targets container with .values, and
Price-like value objects; a legacy closed record carries stored pnl_percentage/pnl_basis. Per-record
results flow through the real result_card_service.recommendation_recorded_result.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from capitalguard.application.services.summary_contract import (
    BUCKET_ACTIVE, BUCKET_CANCELLED, BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, BUCKET_CLOSED_TARGETS,
    BUCKET_EXPIRED_BEFORE_ENTRY, BUCKET_OTHER, BUCKET_PENDING,
    classify_record, summarize_records,
)
from capitalguard.domain.entities import RecommendationStatus

_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _ev(etype, minute=1, data=None):
    return NS(event_type=etype, event_data=data or {}, event_timestamp=_T0 + timedelta(minutes=minute), id=minute)


def _targets(n=2):
    return NS(values=[NS(price=NS(value=100 + i), close_percent=100 // n) for i in range(1, n + 1)])


def _rec(status, events=(), targets=2, pnl=None, basis=None):
    return NS(
        status=NS(value=status),
        events=list(events),
        targets=_targets(targets) if targets else NS(values=[]),
        entry=NS(value=100),
        exit_price=NS(value=105) if pnl is not None else None,
        side=NS(value="LONG"),
        pnl_percentage=pnl,
        pnl_basis=basis,
    )


def test_classification_covers_every_lifecycle_state():
    assert classify_record(_rec("PENDING")) == BUCKET_PENDING
    assert classify_record(_rec("ACTIVE", [_ev("ACTIVATED", 1)])) == BUCKET_ACTIVE
    assert classify_record(_rec("CANCELLED")) == BUCKET_CANCELLED
    assert classify_record(_rec("CLOSED", [_ev("FINAL_CLOSE", 2)])) == BUCKET_EXPIRED_BEFORE_ENTRY
    stop = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 3)], pnl="-5.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(stop) == BUCKET_CLOSED_STOP
    full = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("TP1_HIT", 2), _ev("TP2_HIT", 3), _ev("FINAL_CLOSE", 4)],
                pnl="8.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(full) == BUCKET_CLOSED_TARGETS
    partial_close = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("TP1_HIT", 2), _ev("FINAL_CLOSE", 4)],
                         pnl="3.0", basis="LEGACY_LAST_EXIT")
    assert classify_record(partial_close) == BUCKET_CLOSED_MANUAL  # never labeled a stop close (owner 156349460)
    no_terminal = _rec("CLOSED", [_ev("ACTIVATED", 1)])
    assert classify_record(no_terminal) == BUCKET_OTHER  # named, never hidden
    weird = _rec("SOME_FUTURE_STATE")
    assert classify_record(weird) == BUCKET_OTHER


def test_reconciliation_declares_unaccounted_instead_of_balancing_silently():
    recs = [_rec("PENDING"), _rec("ACTIVE", [_ev("ACTIVATED")])]
    contract = summarize_records(recs, scope={"kind": "channel", "id": 7}, received=5,
                                 intake={"duplicate": 1, "extraction_failed": 1})
    assert contract["inputs"]["accounted"] == 4
    assert contract["inputs"]["unaccounted"] == 1
    assert contract["inputs"]["reconciled"] is False
    balanced = summarize_records(recs, scope={"kind": "channel", "id": 7}, received=4,
                                 intake={"duplicate": 1, "extraction_failed": 1})
    assert balanced["inputs"]["reconciled"] is True
    assert balanced["inputs"]["breakdown"]["duplicate"] == 1
    assert balanced["inputs"]["breakdown"]["extraction_failed"] == 1


def test_outcome_counts_and_breakeven_is_not_a_loss():
    win = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="5.00", basis="LEGACY_LAST_EXIT")
    loss = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="-3.00", basis="LEGACY_LAST_EXIT")
    tie = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="0.00", basis="LEGACY_LAST_EXIT")
    contract = summarize_records([win, loss, tie], scope={"kind": "analyst", "id": 1}, min_sample=1)
    m = contract["outcome"]["measurable"]
    assert (m["count"], m["win"], m["loss"], m["breakeven"]) == (3, 1, 1, 1)
    assert m["win_rate_pct"] == round(100.0 / 3, 2)


def test_ratios_gated_below_the_settled_minimum_sample():
    recs = [_rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="1.0", basis="LEGACY_LAST_EXIT")
            for _ in range(9)]
    contract = summarize_records(recs, scope={"kind": "channel", "id": 3})  # default min 10
    assert contract["eligibility"]["ratios_shown"] is False
    assert contract["eligibility"]["reason"] == "SAMPLE_BELOW_MINIMUM"
    assert contract["outcome"]["measurable"]["win_rate_pct"] is None
    recs.append(_rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="-1.0", basis="LEGACY_LAST_EXIT"))
    contract = summarize_records(recs, scope={"kind": "channel", "id": 3})
    assert contract["eligibility"]["ratios_shown"] is True
    assert contract["outcome"]["measurable"]["win_rate_pct"] == 90.0


def test_target_hits_reported_separately_with_unjudgeable():
    recs = [
        _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("TP1_HIT", 2), _ev("FINAL_CLOSE", 3)], targets=2,
             pnl="2.0", basis="LEGACY_LAST_EXIT"),
        _rec("ACTIVE", [_ev("ACTIVATED", 1)], targets=0),  # no target data: unjudgeable
    ]
    contract = summarize_records(recs, scope={"kind": "batch", "id": 11}, min_sample=1)
    th = contract["outcome"]["target_hits"]
    assert (th["hit"], th["of"], th["unjudgeable"]) == (1, 2, 1)
    assert contract["outcome"]["measurable"]["win_rate_pct"] == 100.0  # only the measurable closed


def test_r_block_is_never_a_partial_total():
    mixed = [
        _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="1.0", basis="LEGACY_LAST_EXIT"),
        _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl=None, basis="EXITS_INCOMPLETE"),
    ]
    contract = summarize_records(mixed, scope={"kind": "channel", "id": 9}, min_sample=1)
    assert contract["r_multiple"] == {"availability": "NOT_ELIGIBLE", "reason": "INCOMPLETE_RESULTS"}
    assert contract["outcome"]["not_measurable"] == {"EXITS_INCOMPLETE": 1}
    clean = [mixed[0]]
    contract = summarize_records(clean, scope={"kind": "channel", "id": 9}, min_sample=1)
    assert contract["r_multiple"]["availability"] == "NOT_ELIGIBLE"  # no stored risk series in v1
    assert contract["r_multiple"]["reason"] == "RISK_SERIES_NOT_STORED"


def test_active_partial_flag_and_unparsable_value_is_named():
    partial_active = _rec("ACTIVE", [_ev("ACTIVATED", 1), _ev("PARTIAL", 2, {"lifecycle_close_percent": "50", "price": "101"})])
    bad_value = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="not-a-number", basis="LEGACY_LAST_EXIT")
    contract = summarize_records([partial_active, bad_value], scope={"kind": "batch", "id": 5}, min_sample=1)
    assert contract["active_partial"] == 1
    assert contract["outcome"]["not_measurable"] == {"UNPARSABLE_VALUE": 1}
    assert contract["inputs"]["reconciled"] is True


def _engine_measure(side, entry, stop, targets, events):
    """A real Phase A engine measurement: the same producer the batch pipeline attaches."""
    from decimal import Decimal

    from capitalguard.application.services.replay_measurement import Levels, measure

    levels = Levels(
        side, Decimal(str(entry)), Decimal(str(stop)),
        tuple(Decimal(str(p)) for p, _ in targets),
        tuple(Decimal(str(pct)) / 100 for _, pct in targets) if targets else None,  # pipeline shares are 0-1 fractions
    )
    evs = [{"type": etype, "timestamp": "2026-12-01T12:00:00+00:00", "price": price}
           for etype, price in events]
    return measure(levels, evs)


def test_measurements_classify_and_count_with_a_contract():
    from capitalguard.application.services.summary_contract import (
        BUCKET_EXPIRED_BEFORE_ENTRY, BUCKET_OTHER, summarize_measurements, classify_measurement,
    )
    assert classify_measurement({"status": "NOT_ENTERED", "targets": [], "timeline": []}) == BUCKET_EXPIRED_BEFORE_ENTRY
    assert classify_measurement({"status": "SOME_FUTURE"}) == BUCKET_OTHER
    closed_targets = _engine_measure("LONG", 100, 90, (("110", 100),),
                                     (("ACTIVATED", "100"), ("TP1", "110")))
    closed_stop = _engine_measure("LONG", 100, 90, (("110", 100),),
                                  (("ACTIVATED", "100"), ("SL_HIT", "89")))
    not_entered = _engine_measure("LONG", 100, 90, (("110", 100),), (("CANCELLED", "100"),))
    open_partial = _engine_measure("LONG", 100, 90, (("110", 50), ("120", 50)),
                                   (("ACTIVATED", "100"), ("TP1", "110")))
    no_entry_stop = {"status": "CLOSED_STOP", "targets": [], "timeline": [{"type": "SL_HIT"}],
                     "result_contract": {"availability": "SHARES_INVALID", "value": None}}
    items = [closed_targets, closed_stop, not_entered, open_partial, no_entry_stop]
    contract = summarize_measurements(items, scope={"kind": "batch", "id": 21},
                                      intake={"duplicate": 2, "extraction_failed": 1}, min_sample=1)
    b = contract["inputs"]["breakdown"]
    # a stop marker with no preceding entry proves nothing: the close is manual, named as such
    assert (b["closed_targets"], b["closed_stop"], b["closed_manual"], b["expired_before_entry"], b["active"]) == (1, 1, 1, 1, 1)
    assert (b["duplicate"], b["extraction_failed"]) == (2, 1)
    assert contract["inputs"]["reconciled"] is True
    m = contract["outcome"]["measurable"]
    assert (m["count"], m["win"], m["loss"]) == (2, 1, 1)
    th = contract["outcome"]["target_hits"]
    assert th["unit"] == "TARGETS_OF_ACTIVATED_RECORDS" and th["basis"] == "ACTIVATED_RECORDS"
    assert (th["hit"], th["of"], th["unjudgeable"]) == (2, 4, 0)  # activation-evidence basis, partial open included
    assert contract["active_partial"] == 1
    assert contract["outcome"]["not_measurable"] == {"SHARES_INVALID": 1}
    assert contract["r_multiple"]["availability"] == "NOT_ELIGIBLE"
    assert contract["r_multiple"]["reason"] == "INCOMPLETE_RESULTS"


def test_replay_stop_requires_recorded_stop_evidence():
    from capitalguard.application.services.summary_contract import (
        BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, classify_measurement,
    )
    no_evidence = {"status": "CLOSED_STOP", "targets": [], "timeline": []}
    assert classify_measurement(no_evidence) == BUCKET_CLOSED_MANUAL  # a status label is not proof
    stop_before_entry = {"status": "CLOSED_STOP", "targets": [],
                         "timeline": [{"type": "SL_HIT"}, {"type": "ACTIVATED"}]}
    assert classify_measurement(stop_before_entry) == BUCKET_CLOSED_MANUAL  # the stop must FOLLOW the entry
    stop_after_entry = {"status": "CLOSED_STOP", "targets": [],
                        "timeline": [{"type": "ENTRY"}, {"type": "SL"}]}
    assert classify_measurement(stop_after_entry) == BUCKET_CLOSED_STOP


def test_partial_and_incomplete_outcomes_are_named_exclusions_not_measured():
    from capitalguard.application.services.summary_contract import summarize_measurements
    complete = {"status": "CLOSED_STOP", "pnl_pct": "-2.50", "realized_pct": "100",
                "targets": [], "timeline": [{"type": "SL_HIT"}]}
    partial = {"status": "CLOSED_STOP", "pnl_pct": "1.0", "realized_pct": "50",
               "note": "REALIZED_PART_ONLY", "targets": [], "timeline": [{"type": "SL_HIT"}]}
    contract = summarize_measurements([complete, partial], scope={"kind": "batch", "id": 22}, min_sample=1)
    m = contract["outcome"]["measurable"]
    assert (m["count"], m["loss"]) == (1, 1)  # only the complete finite outcome counts
    assert contract["outcome"]["not_measurable"] == {"PARTIAL_REALIZED_ONLY": 1}


def _contract(**over):
    base = {
        "contract": "summary_c_v1",
        "scope": {"kind": "batch", "id": 1},
        "inputs": {"received": 8, "accounted": 7, "reconciled": False, "unaccounted": 1,
                   "breakdown": {"closed_targets": 2, "closed_stop": 1, "closed_manual": 1,
                                 "pending": 1, "active": 1, "duplicate": 1}},
        "active_partial": 1,
        "outcome": {"measurable": {"count": 3, "win": 2, "loss": 1, "breakeven": 0,
                                   "closed_records": 4, "win_rate_pct": None,
                                   "sum_price_return_pct": None},
                    "not_measurable": {"EXITS_INCOMPLETE": 1},
                    "target_hits": {"hit": 3, "of": 6, "unjudgeable": 1, "basis": "ACTIVATED_RECORDS"}},
        "eligibility": {"min_sample": 10, "gate": "DECLARED_DENOMINATOR", "measurable_count": 3,
                        "ratios_shown": False, "reason": "SAMPLE_BELOW_MINIMUM"},
        "r_multiple": {"availability": "NOT_ELIGIBLE", "reason": "INCOMPLETE_RESULTS"},
    }
    base.update(over)
    return base


def test_batch_summary_renders_c_ledger_with_declared_denominators():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    view = build_batch_summary({"total_records": 8}, contract=_contract())
    text = view.text
    assert "نتيجة الدفعة ومصير مدخلاتها" in text
    assert "المدخلات المستلمة: 8" in text
    assert "أُغلقت بالأهداف 2" in text and "إغلاق يدوي/آخر 1" in text and "نشطة 1" in text
    assert "مدخلات لم تُحسم" in text  # unreconciled inputs are surfaced
    assert "مغلقة مقاسة: 3 من 4 مغلقة (رابحة 2 · خاسرة 1)" in text  # F face
    assert "متعادلة 0" not in text  # F: zero class suppressed, never a zero-as-result
    assert "لا تُعرض نسبة فوز" in text  # gated: no bare ratio
    assert "الأهداف المحققة: 3 من 6 (الأساس: السجلات المفعّلة فقط) · غير قابلة للحكم: 1" in text
    assert "نشطة محققة جزئياً: 1" in text
    assert "R الإجمالي: غير مؤهل" in text
    assert "مخارج غير مكتملة: 1" in text  # Arabic name, never the raw reason code


def test_batch_summary_shows_gated_ratio_when_eligible():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    contract = _contract()
    contract["outcome"]["measurable"]["win_rate_pct"] = 66.67
    contract["eligibility"] = {"min_sample": 10, "gate": "MONITORED_CHANNEL_MIN",
                               "measurable_count": 12, "ratios_shown": True, "reason": None}
    contract["inputs"]["reconciled"] = True
    contract["inputs"]["unaccounted"] = 0
    view = build_batch_summary({"total_records": 8}, contract=contract)
    assert "نسبة الفوز: 66.67% من 3 مغلقة مقاسة" in view.text
    assert "مدخلات لم تُحسم" not in view.text


def test_batch_summary_without_contract_keeps_intake_counters_only():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    view = build_batch_summary({"total_records": 5, "accepted_records": 3})
    assert "نتيجة الدفعة ومصير مدخلاتها" not in view.text
    assert "مكتملة القراءة: 3" in view.text  # F face wording
    assert "مكتملة الاستخراج" not in view.text


def _orm_rec(analyst_id, status=RecommendationStatus.CLOSED, exit_price=110, entry=100):
    from decimal import Decimal

    from capitalguard.domain.entities import ExitStrategy, OrderType
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent

    rec = Recommendation(
        analyst_id=analyst_id,
        asset="BTCUSDT",
        side="LONG",
        entry=Decimal(str(entry)),
        stop_loss=Decimal("90"),
        targets=[{"price": "120", "close_percent": 100}],
        status=status,
        order_type=OrderType.MARKET,
        exit_strategy=ExitStrategy.CLOSE_AT_FINAL_TP,
        exit_price=Decimal(str(exit_price)) if exit_price is not None else None,
        is_shadow=False,
    )
    # Producer-shaped lifecycle: an activated record carries ACTIVATED; a stopped close carries SL_HIT.
    rec.events = [RecommendationEvent(event_type="ACTIVATED", event_data={})]
    if status == RecommendationStatus.CLOSED:
        rec.events.append(RecommendationEvent(event_type="SL_HIT", event_data={"price": str(exit_price)}))
    return rec


def test_summarize_analyst_from_real_rows(db_session):
    from capitalguard.application.services.summary_contract import summarize_analyst

    db_session.add(_orm_rec(777))
    db_session.add(_orm_rec(777, exit_price=95))
    db_session.add(_orm_rec(777, status=RecommendationStatus.ACTIVE, exit_price=None))
    db_session.flush()

    contract = summarize_analyst(db_session, 777)
    assert contract["scope"]["kind"] == "analyst"
    assert contract["eligibility"]["gate"] == "DECLARED_DENOMINATOR"
    assert contract["eligibility"]["ratios_shown"] is True  # analyst ratio shows with its denominator
    b = contract["inputs"]["breakdown"]
    assert (b["closed_stop"], b["active"]) == (2, 1)
    assert contract["inputs"]["reconciled"] is True
    m = contract["outcome"]["measurable"]
    assert (m["count"], m["win"], m["loss"]) == (2, 1, 1)


def test_summarize_channel_enforces_the_settled_gate(db_session):
    from capitalguard.application.services.summary_contract import summarize_channel
    from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef

    catalog = ChannelCatalog(telegram_channel_id=-100999, title="Watched", channel_code="CH-T1")
    db_session.add(catalog)
    db_session.flush()
    rec = _orm_rec(778)
    db_session.add(rec)
    db_session.flush()
    db_session.add(RecommendationChannelRef(recommendation_id=rec.id, channel_catalog_id=catalog.id, channel_sequence=1))
    db_session.flush()

    contract = summarize_channel(db_session, catalog.id)
    assert contract["scope"]["kind"] == "channel"
    assert contract["eligibility"]["gate"] == "MONITORED_CHANNEL_MIN"
    assert contract["eligibility"]["min_sample"] == 10
    assert contract["eligibility"]["ratios_shown"] is False  # 1 measurable < settled 10
    assert contract["outcome"]["measurable"]["win_rate_pct"] is None
    assert contract["outcome"]["measurable"]["count"] == 1
    assert contract["inputs"]["reconciled"] is True


def test_batch_summary_ledger_shows_intake_buckets_and_sums_to_received():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    contract = _contract()
    contract["inputs"]["breakdown"]["extraction_failed"] = 1
    contract["inputs"]["breakdown"]["incomplete"] = 0
    contract["inputs"]["reconciled"] = True
    contract["inputs"]["unaccounted"] = 0
    contract["inputs"]["accounted"] = 8
    view = build_batch_summary({"total_records": 8}, contract=contract)
    text = view.text
    assert "مكررة (سبق تسجيلها) 1" in text
    assert "فشل الاستخراج 1" in text
    ledger = text.split("نتيجة الدفعة", 1)[1]
    assert "تحتاج استكمالًا" not in ledger  # zero buckets are not printed in the C ledger
    # the displayed buckets sum to the displayed received count when reconciled
    import re as _re
    shown = dict((k, v) for k, v in contract["inputs"]["breakdown"].items() if v)
    assert sum(shown.values()) == contract["inputs"]["received"]
    for key, label in [("duplicate", "مكررة (سبق تسجيلها)"), ("extraction_failed", "فشل الاستخراج"),
                       ("closed_targets", "أُغلقت بالأهداف"), ("closed_stop", "أُغلقت بالوقف"),
                       ("closed_manual", "إغلاق يدوي/آخر"), ("pending", "تنتظر نتيجة"), ("active", "نشطة")]:
        if shown.get(key):
            assert f"{label} {shown[key]}" in text
    assert "مدخلات لم تُحسم" not in text


def test_batch_summary_contract_failure_renders_a_named_absence():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    view = build_batch_summary({"total_records": 5, "accepted_records": 3},
                               contract={"contract": "summary_c_v1", "unavailable": True})
    text = view.text
    assert "سجل نتيجة الدفعة غير متاح حاليًا" in text
    assert "مكتملة القراءة: 3" in text  # F face wording; intake counters remain
    assert "المدخلات المستلمة" not in text


def test_channel_scope_declares_every_applied_filter(db_session):
    from capitalguard.application.services.summary_contract import summarize_channel
    from capitalguard.infrastructure.db.models import ChannelCatalog

    catalog = ChannelCatalog(telegram_channel_id=-100998, title="W2", channel_code="CH-T2")
    db_session.add(catalog)
    db_session.flush()
    contract = summarize_channel(db_session, catalog.id, analyst_id=42, asset="BTCUSDT",
                                 market="Futures", window_days=30)
    scope = contract["scope"]
    assert scope["kind"] == "channel" and scope["id"] == catalog.id
    assert scope["analyst_id"] == 42
    assert scope["asset"] == "BTCUSDT" and scope["market"] == "Futures" and scope["window_days"] == 30


def test_measurable_basis_mix_counts_legacy_and_weighted_rows():
    legacy = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl="5.0", basis="LEGACY_LAST_EXIT")
    weighted = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("PARTIAL", 2, {"lifecycle_close_percent": "100", "price": "110"}),
                               _ev("FINAL_CLOSE", 3, {"mode": "X"})], targets=1)
    contract = summarize_records([legacy, weighted], scope={"kind": "analyst", "id": 3}, min_sample=1)
    mix = contract["outcome"]["measurable"]["basis_mix"]
    assert mix.get("LEGACY_LAST_EXIT") == 1
    assert mix.get("WEIGHTED_EXITS") == 1
    assert contract["outcome"]["measurable"]["count"] == 2


def test_batch_summary_displays_basis_mix_with_the_measurable_line():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    contract = _contract()
    contract["outcome"]["measurable"]["basis_mix"] = {"WEIGHTED_EXITS": 2, "LEGACY_LAST_EXIT": 1}
    view = build_batch_summary({"total_records": 8}, contract=contract)
    assert "أساس المقاسة:" in view.text
    assert "سجل قديم بآخر خروج 1" in view.text and "مخارج موزونة الحجم 2" in view.text


def test_channel_scope_declares_normalized_filters_and_cutoff_from_uncleaned_inputs(db_session, monkeypatch):
    """Owner: the scope must declare the applied values, not the raw inputs - spaces, letter case,
    and a zero/negative window are normalized once and echoed with the effective cutoff."""
    from datetime import datetime, timezone

    from capitalguard.application.services.summary_contract import summarize_channel
    from capitalguard.infrastructure.db.models import ChannelCatalog

    catalog = ChannelCatalog(telegram_channel_id=-100997, title="W3", channel_code="CH-T3")
    db_session.add(catalog)
    db_session.flush()

    fixed_now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    # Replacing stdlib datetime.datetime would poison the shared SQLite bind processor.
    monkeypatch.setattr("capitalguard.application.services.summary_contract._utc_now", lambda: fixed_now)
    contract = summarize_channel(db_session, catalog.id, asset=" btcusdt ", market=" Futures ", window_days=-5)
    scope = contract["scope"]
    assert scope["asset"] == "BTCUSDT"  # the applied filter, not the raw " btcusdt "
    assert scope["market"] == "Futures"
    assert scope["window_days"] == -5  # requested value declared...
    assert scope["window_days_applied"] == 1  # ...separately from the clamped applied window
    assert scope["created_from"] == (fixed_now - timedelta(days=1)).isoformat()


def _make_batch(db_session, statuses):
    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
    from capitalguard.infrastructure.db.models.historical_signal import HistoricalImportBatch

    batch = HistoricalImportBatch(batch_ref=f"CTEST-{len(statuses)}-{id(statuses)}", source_kind="TELEGRAM_FORWARD",
                                  manifest_hash="0" * 64, total_records=len(statuses))
    db_session.add(batch)
    db_session.flush()
    for n, status in enumerate(statuses):
        db_session.add(HistoricalForwardReceipt(
            batch_id=batch.id, receiver_chat_id=-1001, receiver_message_id=9000 + n,
            source_origin_type="CHANNEL_POST", content_hash=f"{n:064d}", validation_status=status))
    db_session.flush()
    return batch, list(batch.receipts) if hasattr(batch, "receipts") else None


def _batch_receipts(db_session, batch):
    from sqlalchemy import select

    from capitalguard.infrastructure.db.models.historical_forwarding import HistoricalForwardReceipt
    return list(db_session.execute(
        select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.batch_id == batch.id)
        .order_by(HistoricalForwardReceipt.id)
    ).scalars().all())


def test_batch_summary_names_unavailable_and_pending_items(db_session):
    """The real finalizer's item shapes: a pending item and an item whose measurement is
    unavailable are each named, never dropped or counted as failures - and a recovered ingested
    row with no progression item is explicitly unavailable."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED", "INGESTED", "INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    measured = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    unavailable = {"receipt_id": receipts[1].id, "status": "FINAL"}  # finished, no measurement attached
    pending = {"receipt_id": receipts[2].id, "status": "REPLAY_PENDING"}
    contract = summarize_batch(db_session, batch.id,
                               items=[{"receipt_id": receipts[0].id, "status": "FINAL", "measurement": measured},
                                      unavailable, pending])
    b = contract["inputs"]["breakdown"]
    assert b["pending"] == 1
    assert b["closed_targets"] == 1
    assert b["unavailable"] == 1  # finished yet nothing to show: named, not silent
    assert contract["inputs"]["received"] == 3 and contract["inputs"]["reconciled"] is True


def test_batch_summary_consumes_canonical_measurements_with_real_receipts(db_session):
    """Real stored receipts + real engine measurements through summarize_batch: intake buckets
    come from the receipts, outcomes from the attached canonical Phase A measurements, and a
    duplicate receipt's progression item never counts it a second time."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED", "INGESTED", "DUPLICATE", "REJECTED_UNPARSEABLE"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    m2 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("SL_HIT", "89")))
    duplicate_item = {"receipt_id": receipts[2].id, "status": "ALREADY_REGISTERED", "duplicate": True,
                      "previous_receipt_id": receipts[0].id}
    items = [{"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},
             {"receipt_id": receipts[1].id, "status": "FINAL", "measurement": m2},
             duplicate_item]
    c1 = summarize_batch(db_session, batch.id, items=items, min_sample=10)
    c2 = summarize_batch(db_session, batch.id, items=items, min_sample=10)
    assert c1 == c2
    contract = c1
    b = contract["inputs"]["breakdown"]
    # the duplicate enters the duplicate bucket ONCE; its progression item adds nothing
    assert (b["closed_targets"], b["closed_stop"], b["duplicate"], b["extraction_failed"]) == (1, 1, 1, 1)
    assert (b["active"], b["pending"]) == (0, 0)
    assert contract["inputs"]["received"] == 4 and contract["inputs"]["reconciled"] is True
    m = contract["outcome"]["measurable"]
    assert (m["count"], m["win"], m["loss"], m["win_rate_pct"]) == (2, 1, 1, 50.0)
    th = contract["outcome"]["target_hits"]
    assert (th["hit"], th["of"], th["unjudgeable"]) == (1, 2, 0)
    assert th["basis"] == "ACTIVATED_RECORDS" and th["unit"] == "TARGETS_OF_ACTIVATED_RECORDS"
    # batch gate is the declared denominator: the ratio shows with its denominator, whatever the sample
    assert contract["eligibility"]["ratios_shown"] is True
    assert contract["eligibility"]["gate"] == "DECLARED_DENOMINATOR"


def test_batch_summary_names_recovered_rows_without_items_unavailable(db_session):
    """An ingested receipt that the progression never produced an item for is explicitly
    unavailable - recovered rows lacking a measurement are named, never dropped."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED", "INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    contract = summarize_batch(db_session, batch.id,
                               items=[{"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1}])
    b = contract["inputs"]["breakdown"]
    assert b["closed_targets"] == 1 and b["unavailable"] == 1
    assert contract["inputs"]["received"] == 2 and contract["inputs"]["reconciled"] is True


def test_legacy_derivation_rejects_unknown_side_and_malformed_values():
    """Strict validated inputs: an unknown side or a malformed exit must never become a
    measured zero - the exclusion is named INVALID_DERIVATION_INPUT."""
    from capitalguard.application.services.summary_contract import summarize_records
    unknown_side = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl=None)
    unknown_side.side = "SIDEWAYS"
    unknown_side.exit_price = "95"
    unknown_side.entry = "100"
    contract = summarize_records([unknown_side], scope={"kind": "analyst", "id": 9}, min_sample=1)
    assert contract["outcome"]["measurable"]["count"] == 0
    assert contract["outcome"]["not_measurable"].get("INVALID_DERIVATION_INPUT") == 1


def test_nonfinite_active_share_is_never_partial():
    from capitalguard.application.services.summary_contract import summarize_measurements
    active = {"status": "OPEN", "realized_pct": "Infinity", "targets": [],
              "timeline": [{"type": "ENTRY"}]}
    contract = summarize_measurements([active], scope={"kind": "batch", "id": 23}, min_sample=1)
    assert contract["active_partial"] == 0  # nonfinite shares are screened before comparison


def test_summarize_analyst_excludes_native_paper_rows(db_session):
    """Reviewer: the analyst summary must keep the discovery scope's native-paper exclusion."""
    from capitalguard.application.services.summary_contract import summarize_analyst
    real = _orm_rec(781)
    paper = _orm_rec(781, exit_price=95)
    paper.native_acceptance_revision = "spot-paper-v1:abc123"
    db_session.add_all([real, paper])
    db_session.flush()
    contract = summarize_analyst(db_session, 781)
    assert contract["inputs"]["received"] == 1  # the paper row is outside the measured population
    assert contract["outcome"]["measurable"]["count"] == 1


def test_unavailable_native_result_keeps_its_canonical_reason():
    """Blocker (370d3745, owner-confirmed): a record whose native result is unavailable with no
    derivation allowed must not raise and must keep its canonical reason - and a malformed record
    right before it must never leak its flag into that reason."""
    from capitalguard.application.services.summary_contract import summarize_records
    incomplete = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("PARTIAL", 2, {"lifecycle_close_percent": "50", "price": "110"}),
                                 _ev("FINAL_CLOSE", 3, {"mode": "X"})], pnl=None)
    contract = summarize_records([incomplete], scope={"kind": "analyst", "id": 11}, min_sample=1)
    assert contract["outcome"]["measurable"]["count"] == 0
    assert contract["outcome"]["not_measurable"].get("EXITS_INCOMPLETE") == 1  # canonical reason, not a crash

    malformed = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("SL_HIT", 2)], pnl=None)
    malformed.side = "SIDEWAYS"
    malformed.exit_price = "95"
    malformed.entry = "100"
    incomplete2 = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("PARTIAL", 2, {"lifecycle_close_percent": "50", "price": "110"}),
                                  _ev("FINAL_CLOSE", 3, {"mode": "X"})], pnl=None)
    contract2 = summarize_records([malformed, incomplete2], scope={"kind": "analyst", "id": 11}, min_sample=1)
    nm = contract2["outcome"]["not_measurable"]
    assert nm.get("INVALID_DERIVATION_INPUT") == 1  # the malformed record, named
    assert nm.get("EXITS_INCOMPLETE") == 1  # the next record keeps its own canonical reason


def test_analyst_scope_declares_requested_applied_window_and_cutoff(db_session, monkeypatch):
    """Unified scope declaration: analyst scope declares requested window, applied window and
    the effective cutoff, exactly like the channel scope."""
    from datetime import datetime, timezone

    from capitalguard.application.services.summary_contract import summarize_analyst
    db_session.add(_orm_rec(783))
    db_session.flush()
    fixed_now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    # Replacing stdlib datetime.datetime would poison the shared SQLite bind processor.
    monkeypatch.setattr("capitalguard.application.services.summary_contract._utc_now", lambda: fixed_now)
    contract = summarize_analyst(db_session, 783, window_days=-3)
    scope = contract["scope"]
    assert scope["window_days"] == -3
    assert scope["window_days_applied"] == 1
    assert scope["created_from"] == (fixed_now - timedelta(days=1)).isoformat()


def test_batch_enforces_one_outcome_per_receipt(db_session):
    """Unmatched, repeated and non-ingested progression items never count."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED", "STAGED", "DUPLICATE"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    items = [
        {"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},
        {"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},   # repeated: never twice
        {"receipt_id": receipts[1].id, "status": "FINAL", "measurement": m1},   # STAGED: intake bucket only
        {"receipt_id": 999999, "status": "FINAL", "measurement": m1},           # not this batch's receipt
    ]
    contract = summarize_batch(db_session, batch.id, items=items)
    b = contract["inputs"]["breakdown"]
    assert b["closed_targets"] == 1  # the one ingested receipt, once
    assert b["duplicate"] == 1 and b["incomplete"] == 1
    assert contract["inputs"]["received"] == 3 and contract["inputs"]["reconciled"] is True
    assert contract["outcome"]["measurable"]["count"] == 1


def test_batch_duplicate_item_for_ingested_receipt_enters_the_duplicate_bucket(db_session):
    """Edge (owner): an item flagged duplicate for an INGESTED receipt lands in the duplicate
    bucket - that receipt's one bucket - never skipped into no bucket at all."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    items = [{"receipt_id": receipts[0].id, "status": "ALREADY_REGISTERED", "duplicate": True,
              "previous_receipt_id": 42}]
    contract = summarize_batch(db_session, batch.id, items=items)
    b = contract["inputs"]["breakdown"]
    assert b["duplicate"] == 1
    assert contract["inputs"]["received"] == 1 and contract["inputs"]["accounted"] == 1
    assert contract["inputs"]["reconciled"] is True


def test_replay_evidence_uses_one_authoritative_stream():
    """The engine timeline is the authoritative ordered stream; a raw events list never
    reorders it, and recorded activation qualifies targets even when the outcome is unknown."""
    from capitalguard.application.services.summary_contract import (
        BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL, classify_measurement, summarize_measurements,
    )
    timeline_stop = {"status": "CLOSED_STOP", "targets": [],
                     "timeline": [{"type": "ENTRY"}, {"type": "SL"}],
                     "events": [{"type": "SL_HIT"}, {"type": "ACTIVATED"}]}  # contradictory raw list
    assert classify_measurement(timeline_stop) == BUCKET_CLOSED_STOP  # timeline order wins
    timeline_manual = {"status": "CLOSED_STOP", "targets": [],
                       "timeline": [{"type": "SL_HIT"}, {"type": "ACTIVATED"}],
                       "events": [{"type": "ACTIVATED"}, {"type": "SL_HIT"}]}
    assert classify_measurement(timeline_manual) == BUCKET_CLOSED_MANUAL
    unknown_with_activation = {"status": "SOME_FUTURE", "targets": [{"hit": True}],
                               "timeline": [{"type": "ENTRY"}]}
    contract = summarize_measurements([unknown_with_activation], scope={"kind": "batch", "id": 24}, min_sample=1)
    th = contract["outcome"]["target_hits"]
    assert (th["hit"], th["of"]) == (1, 1)  # activation evidence qualifies exposure, outcome unknown or not


def test_summarize_channel_excludes_native_paper_rows(db_session):
    """Unified scope rules: the channel summary applies the same native-paper exclusion."""
    from capitalguard.application.services.summary_contract import summarize_channel
    from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef
    catalog = ChannelCatalog(telegram_channel_id=-100996, title="W4", channel_code="CH-T4")
    db_session.add(catalog)
    db_session.flush()
    real = _orm_rec(782)
    paper = _orm_rec(782, exit_price=95)
    paper.native_acceptance_revision = "spot-paper-v1:def456"
    db_session.add_all([real, paper])
    db_session.flush()
    for seq, rec in enumerate((real, paper), start=1):
        db_session.add(RecommendationChannelRef(recommendation_id=rec.id, channel_catalog_id=catalog.id, channel_sequence=seq))
    db_session.flush()
    contract = summarize_channel(db_session, catalog.id)
    assert contract["inputs"]["received"] == 1
    assert contract["outcome"]["measurable"]["count"] == 1


def test_batch_staged_receipt_with_duplicate_marker_enters_one_bucket(db_session):
    """Owner's red case: a duplicate=True item for a STAGED receipt stays in its intake bucket
    alone - intake precedence runs before the duplicate marker, sum equals received."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED", "STAGED"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    items = [
        {"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},
        {"receipt_id": receipts[1].id, "status": "ALREADY_REGISTERED", "duplicate": True},
    ]
    contract = summarize_batch(db_session, batch.id, items=items)
    b = contract["inputs"]["breakdown"]
    assert b["incomplete"] == 1 and b["duplicate"] == 0  # one bucket: the intake one
    assert b["closed_targets"] == 1
    assert contract["inputs"]["received"] == 2 and contract["inputs"]["accounted"] == 2
    assert contract["inputs"]["reconciled"] is True


def test_batch_numeric_string_identity_enters_no_bucket(db_session):
    """Owner's binding rule: the valid identity is int alone - a numeric STRING matching a real
    receipt is a malformed identity and its item enters no bucket, whatever it matches."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    items = [{"receipt_id": str(receipts[0].id), "status": "FINAL", "measurement": m1},
             {"receipt_id": f" {receipts[0].id} ", "status": "FINAL", "measurement": m1}]
    contract = summarize_batch(db_session, batch.id, items=items)
    b = contract["inputs"]["breakdown"]
    assert b["closed_targets"] == 0  # no bucket for a string identity, even an exact match
    assert b["unavailable"] == 1  # the receipt itself is named unavailable, ledger reconciles
    assert contract["inputs"]["received"] == 1 and contract["inputs"]["accounted"] == 1
    assert contract["inputs"]["reconciled"] is True


def test_batch_items_without_valid_identity_enter_no_bucket(db_session):
    """Owner's red case: missing, textual, fractional and boolean identities never count,
    whatever the item's form."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    items = [
        {"status": "FINAL", "measurement": m1},                                     # no identity
        {"receipt_id": "not-a-number", "status": "FINAL", "measurement": m1},       # text
        {"receipt_id": 1.9, "status": "FINAL", "measurement": m1},                  # fraction
        {"receipt_id": True, "status": "FINAL", "measurement": m1},                 # bool (int(True)==1!)
        {"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},       # the real one
    ]
    contract = summarize_batch(db_session, batch.id, items=items)
    b = contract["inputs"]["breakdown"]
    assert b["closed_targets"] == 1  # only the real receipt's item
    assert contract["inputs"]["received"] == 1 and contract["inputs"]["accounted"] == 1
    assert contract["inputs"]["reconciled"] is True


def test_stored_unknown_outcome_close_with_activation_contributes_target_exposure():
    """Parity with replay: a stored record whose close outcome is unknown still exposes its
    targets when activation evidence is recorded."""
    from capitalguard.application.services.summary_contract import summarize_records
    unknown_close = _rec("CLOSED", [_ev("ACTIVATED", 1), _ev("PARTIAL", 2, {"lifecycle_close_percent": "50", "price": "110"})], pnl=None)
    contract = summarize_records([unknown_close], scope={"kind": "analyst", "id": 12}, min_sample=1)
    th = contract["outcome"]["target_hits"]
    assert th["of"] >= 1  # activated, outcome unknown: targets still at risk, like replay


def test_raw_events_fallback_orders_by_timestamps_not_supplied_order():
    from capitalguard.application.services.summary_contract import BUCKET_CLOSED_STOP, BUCKET_CLOSED_MANUAL, classify_measurement
    stop_first_supplied = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                           "events": [{"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"},
                                      {"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"}]}
    # timestamps prove the stop followed the entry: the fallback sorts chronologically
    assert classify_measurement(stop_first_supplied) == BUCKET_CLOSED_STOP
    stop_actually_first = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                           "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:05:00+00:00"},
                                      {"type": "SL_HIT", "timestamp": "2026-12-01T12:00:00+00:00"}]}
    assert classify_measurement(stop_actually_first) == BUCKET_CLOSED_MANUAL


def test_batch_oversized_identity_string_is_ignored_never_breaks_the_ledger(db_session):
    """Reviewer: a malformed or oversized identity string must ignore the item, never make the
    whole ledger unavailable (int() raises above the conversion limit)."""
    from capitalguard.application.services.summary_contract import summarize_batch
    batch, _ = _make_batch(db_session, ["INGESTED"])
    receipts = _batch_receipts(db_session, batch)
    m1 = _engine_measure("LONG", 100, 90, (("110", 100),), (("ACTIVATED", "100"), ("TP1", "110")))
    items = [
        {"receipt_id": "9" * 5000, "status": "FINAL", "measurement": m1},  # oversized digit string
        {"receipt_id": receipts[0].id, "status": "FINAL", "measurement": m1},
    ]
    contract = summarize_batch(db_session, batch.id, items=items)  # must not raise
    b = contract["inputs"]["breakdown"]
    assert b["closed_targets"] == 1
    assert contract["inputs"]["received"] == 1 and contract["inputs"]["reconciled"] is True


def test_fallback_stop_claim_withheld_when_order_is_unproven():
    """Reviewer: missing or tied times cannot establish a post-entry stop - the claim is
    withheld (closed_manual), canonical engine evidence untouched."""
    from capitalguard.application.services.summary_contract import BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, classify_measurement
    missing_times = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                     "events": [{"type": "ACTIVATED"}, {"type": "SL_HIT"}]}
    assert classify_measurement(missing_times) == BUCKET_CLOSED_MANUAL  # no timestamps: unproven
    tied_times = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                  "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                             {"type": "SL_HIT", "timestamp": "2026-12-01T12:00:00+00:00"}]}
    assert classify_measurement(tied_times) == BUCKET_CLOSED_MANUAL  # a tie proves nothing
    mixed_times = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                   "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                              {"type": "SL_HIT"}]}
    assert classify_measurement(mixed_times) == BUCKET_CLOSED_MANUAL  # one side untimed: unproven
    mixed_tz = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00"},  # naive
                           {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"}]}  # aware
    # mixed naive/aware timestamps must never crash; naive is normalized, order proven here
    assert classify_measurement(mixed_tz) == BUCKET_CLOSED_STOP
    untimed_stop_timed_activation = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                                     "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                                                {"type": "SL_HIT"}]}
    assert classify_measurement(untimed_stop_timed_activation) == BUCKET_CLOSED_MANUAL  # no invented order
    proven = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
              "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                         {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"}]}
    assert classify_measurement(proven) == BUCKET_CLOSED_STOP  # distinct proven order stands


def test_fallback_multiple_markers_require_all_readable_and_unambiguous_terminal_order():
    """Reviewer blocker: with several relevant markers, an unreadable one is never dropped to
    let another pair fake a stop, and a later/tied activation makes the order unproven."""
    from capitalguard.application.services.summary_contract import BUCKET_CLOSED_MANUAL, BUCKET_CLOSED_STOP, classify_measurement
    unreadable_marker = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                         "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                                    {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"},
                                    {"type": "SL_HIT", "timestamp": "not-a-time"}]}
    assert classify_measurement(unreadable_marker) == BUCKET_CLOSED_MANUAL  # every marker must be readable
    later_activation = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                        "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                                   {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"},
                                   {"type": "ACTIVATED", "timestamp": "2026-12-01T12:06:00+00:00"}]}
    assert classify_measurement(later_activation) == BUCKET_CLOSED_MANUAL  # terminal order ambiguous
    tied_terminal = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                     "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                                {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"},
                                {"type": "ACTIVATED", "timestamp": "2026-12-01T12:05:00+00:00"}]}
    assert classify_measurement(tied_terminal) == BUCKET_CLOSED_MANUAL
    clean_multi = {"status": "CLOSED_STOP", "targets": [], "timeline": [],
                   "events": [{"type": "ACTIVATED", "timestamp": "2026-12-01T12:00:00+00:00"},
                              {"type": "ACTIVATED", "timestamp": "2026-12-01T12:01:00+00:00"},
                              {"type": "SL_HIT", "timestamp": "2026-12-01T12:05:00+00:00"}]}
    assert classify_measurement(clean_multi) == BUCKET_CLOSED_STOP  # all readable, terminal stop
