"""Presentation-only checks of synthetic PLAN entries; no writer, market or send."""
import asyncio
from decimal import Decimal as D
from types import SimpleNamespace as NS


from capitalguard.domain.entry_plan import EntryPlan
from capitalguard.interfaces.telegram import ui_texts as ui
from tests.test_ui_texts_html_escape import _rec


def sample_plan(**overrides):
    plan = EntryPlan.from_terms([
        {"kind": "CMP", "price": "32.125", "weight": "55.5"},
        {"kind": "LIMIT", "price": "29.75", "weight": "44.5"},
    ], 3_600_000, False)
    params = dict(
        native_order_kind="PLAN", native_acceptance_revision="synthetic-review", entry_plan_terms=plan.as_terms(),
        asset=NS(value="DEMOUSDT"), side=NS(value="LONG"), status=NS(value="CLOSED"),
        entry=D("399"), entry_activation_price=D("398"), exit_price=D("397"), stop_loss=D("27.2"),
        targets=NS(values=[{"price": "37.4", "close_percent": "25.5"}, {"price": "40", "close_percent": "74.5"}]),
        display_ref=None, record_id=7,
    )
    return _rec(**{**params, **overrides})


def render(rec):
    return asyncio.run(ui.build_trade_card_text(rec, "DemoBot", raise_on_error=True))


def test_plan_presents_terms_not_scalar_entry_or_unproved_exit_or_return():
    card = render(sample_plan())
    assert "مرجع سوقي: <code>32.125</code> · <code>55.5%</code>" in card
    assert "حدّي: <code>29.75</code> · <code>44.5%</code>" in card
    assert "إغلاق شمعة نهائية (60 دقيقة) دون <code>27.2</code>" in card
    assert "<code>37.4</code> · حصة <code>25.5%</code>" in card
    assert "<code>40</code> · حصة <code>74.5%</code>" in card
    assert "العائد السعري الموزون: <b>⚪ غير متاح</b>" in card
    assert all(x not in card for x in ("399", "398", "397", "Risk:", "Exit:", "synthetic-review", "Open Analytics", "startapp="))


def test_plan_range_keeps_both_endpoints_and_short_inclusive_stop():
    plan = EntryPlan.from_terms([{"price": "32.123456789", "price_to": "33.5", "weight": "100"}], 900_000, True)
    card = render(sample_plan(side=NS(value="SHORT"), entry_plan_terms=plan.as_terms(), status=NS(value="PENDING")))
    assert "<code>32.123456789</code> إلى <code>33.5</code> · <code>100%</code>" in card
    assert "إغلاق شمعة نهائية (15 دقيقة) عند أو فوق" in card
    assert "بانتظار دليل الدخول" in card and "399" not in card


def test_missing_or_unbound_plan_terms_never_fall_back_to_scalar():
    for rec in (sample_plan(entry_plan_terms={}), sample_plan(native_order_kind=None)):
        card = render(rec)
        assert "تفاصيل خطة الدخول غير متاحة" in card
        assert "399" not in card


def test_scoped_plan_card_uses_shared_result_validator_only(monkeypatch):
    from capitalguard.application.services import position_returns
    rec = sample_plan()
    called = []

    def _proof(r):
        called.append(r)
        return True, D("1.25")

    monkeypatch.setattr(position_returns, "recorded_recommendation_result", _proof)
    assert "+1.25%" in render(rec)
    assert called == [rec]


def test_loose_final_close_does_not_count_as_plan_basis():
    close = NS(event_type="FINAL_CLOSE", event_data={"mode": "AUTO", "weighted_price_return_pct": "9.9999"})
    assert "العائد السعري الموزون: <b>⚪ غير متاح</b>" in render(sample_plan(events=[close]))


def test_plain_scalar_card_preserves_current_display():
    card = render(_rec())
    assert "سعر الدخول: <code>100.000</code>" in card and "المخاطرة: -5.00%" in card
    assert "🎯 <b>الأهداف</b>" in card and "الحصة 50%" in card
    assert "الدخول المخطّط" not in card



def test_price_stop_is_inclusive_without_candle_even_if_close_mode_is_strict():
    plan = EntryPlan.from_terms([{"price": "31", "weight": "100"}], None, False)
    card = render(sample_plan(entry_plan_terms=plan.as_terms()))
    assert "السعر عند أو دون <code>27.2</code>" in card
    assert "إغلاق شمعة" not in card


def test_source_plan_basis_uses_proved_sequence_not_event_list_order_and_isolates_return_direction():
    revision = 'synthetic-review'
    first = NS(event_type='ACTIVATED', event_data=dict(mode='NATIVE_PLAN', revision=revision,
        plan_effect={'position': 3}, entry_basis='32.125', funded_share='55.5'))
    final = NS(event_type='FINAL_CLOSE', event_data=dict(mode='NATIVE_PLAN', revision=revision,
        plan_effect={'position': 5}, entry_basis='30.932875', funded_share='100', result_basis='WEIGHTED_EXITS',
        weighted_price_return_pct='2.5000'))
    rec = sample_plan(source_plan_monitor=True, source_plan_status=NS(value='CLOSED'), source_plan_events=[final, first])
    card = render(rec)
    assert '<code>\u2066+2.50%\u2069</code>' in card and '<code>30.932875</code>' in card
    conflict = NS(event_type='ENTRY_LEG_FILLED', event_data=dict(final.event_data, entry_basis='31.25'))
    rec.source_plan_events.append(conflict)
    assert 'أساس الدخول المثبت' not in render(rec)
