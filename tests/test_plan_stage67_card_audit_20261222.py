"""Plan stages 6-7 acceptance: unified manual card, softened barriers,
one Core card model (four axes), card per recommendation, labelled market
price, collective audit states/split denominator/provider-call cost.

Realistic prices named: BTC 45052.6 and ETH 1461.41, Kraken spot ticker,
observed 2026-12-22T17:54Z (Binance egress returned 451 from this host).
Entries/stops/targets sit at that live market, as real recommendations do.
"""
from datetime import datetime, timezone

import pytest

from capitalguard.application.services.correction_blockers import (
    correction_blockers, share_distribution,
)
from capitalguard.application.services.manual_card import (
    AI_INCOMPLETE, PROVIDER_FAILURE, apply_manual_correction, build_manual_card,
    cancel_manual_card, confirm_manual_card, duplicate_identity,
    preview_manual_card, render_manual_card_ar, resume_manual_card,
)
from capitalguard.application.services.result_card_service import measurement_card_model
from capitalguard.interfaces.telegram.measurement_card import render_result_card

SRC = {"channel_id": -100123, "channel_title": "قناة اختبار", "message_id": 42,
       "published_at": "2026-12-22T17:50:00+00:00"}


def _preview(**over):
    base = {
        "asset": "BTCUSDT", "market": "Futures", "side": "LONG",
        "entry": "45050", "stop_loss": "44100",
        "targets": [{"price": "45950", "close_percent": 50},
                    {"price": "46850", "close_percent": 50}],
        "channel_info": {"id": -100123}, "message_date": SRC["published_at"],
    }
    base.update(over)
    return base


# --- stage 6: softened barriers -------------------------------------------

def test_partial_and_absent_shares_pass_with_remainder_declared():
    partial = _preview(targets=[{"price": "45950", "close_percent": 30},
                                {"price": "46850", "close_percent": None}])
    assert correction_blockers(partial) == []
    dist = share_distribution(partial)
    assert dist["basis"] == "PARTIAL"
    assert dist["stated_pct"] == "30" and dist["unallocated_pct"] == "70"

    absent = _preview(targets=[{"price": "45950"}, {"price": "46850"}])
    assert correction_blockers(absent) == []
    assert share_distribution(absent)["basis"] == "UNKNOWN"


def test_zone_and_unlimited_levels_pass():
    zone = _preview(entry="44800", entry_high="45200")
    assert correction_blockers(zone) == []
    ladder = _preview(entry_terms=[
        {"price": "45050", "weight": 40}, {"price": "44600", "weight": None},
        {"price": "44200", "weight": 20}])
    assert correction_blockers(ladder) == []


def test_contradictions_still_block_by_name():
    assert "Spot" in correction_blockers(_preview(market="Spot", side="SHORT"))[0]
    assert "رافعة" in correction_blockers(_preview(market="Spot", leverage=10))[0]
    dup = _preview(targets=[{"price": "45950", "close_percent": 50},
                            {"price": "45950", "close_percent": 50}])
    assert "مكررة" in correction_blockers(dup)[0]
    over = _preview(targets=[{"price": "45950", "close_percent": 70},
                             {"price": "46850", "close_percent": 70}])
    assert "يتجاوز 100" in correction_blockers(over)[0]
    zero = _preview(targets=[{"price": "45950", "close_percent": 0},
                             {"price": "46850", "close_percent": 50}])
    assert correction_blockers(zero)


def test_stop_condition_travels_and_unknown_frame_blocks():
    assert correction_blockers(_preview(stop_close="1d")) == []
    assert correction_blockers(_preview(stop_close="weekly-ish"))


# --- stage 6: unified manual card ------------------------------------------

def test_manual_card_provenance_permission_and_denominator():
    card = build_manual_card(kind=AI_INCOMPLETE, source=SRC, owner_id=7,
                             read_values={"asset": "BTCUSDT", "side": "LONG"})
    assert card["official_denominator"] is False
    assert "entry" in card["missing_fields"]
    with pytest.raises(PermissionError):
        apply_manual_correction(card, {"entry": "45050"}, user_id=99)
    apply_manual_correction(card, {
        "market": "Futures", "entry": "45050", "stop_loss": "44100",
        "targets": [{"price": "45950", "close_percent": 30},
                    {"price": "46850", "close_percent": None}],
    }, user_id=7, now=datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc))
    prov = {p["field"]: p for p in card["provenance"]}
    assert prov["entry"]["source"] == "user_corrected"
    assert prov["entry"]["before"] is None and prov["entry"]["after"] == "45050"
    preview = preview_manual_card(card)
    assert preview["ready"] and preview["distribution"]["basis"] == "PARTIAL"
    assert preview["official_denominator"] is False
    confirmed = confirm_manual_card(card, user_id=7)
    assert confirmed["reading_source"] == "user_corrected"
    text = render_manual_card_ar(card)
    assert "خارج مقام المحلل الرسمي" in text and "45050" in text


def test_provider_failure_card_declares_wait_no_local_reading():
    card = build_manual_card(kind=PROVIDER_FAILURE, source=SRC, owner_id=7)
    text = render_manual_card_ar(card)
    assert "تعذر مزود القراءة" in text
    cancel_manual_card(card)
    resume_manual_card(card)
    assert card["state"] == "DRAFT"


def test_duplicate_identity_only_on_proven_identity():
    assert duplicate_identity(proven_identity=False, already_registered=True)["state"] == "UNKNOWN"
    assert duplicate_identity(proven_identity=True, already_registered=True)["state"] == "DUPLICATE"
    assert duplicate_identity(proven_identity=True, seen_blocked=True)["state"] == "SEEN_BLOCKED"
    assert duplicate_identity(proven_identity=True, edited=True)["state"] == "EDITED"
    assert duplicate_identity(proven_identity=True)["state"] == "NEW"


# --- stage 6: one Core card model, four axes --------------------------------

def _measurement():
    return {
        "status": "CLOSED_TARGETS", "pnl_pct": "2.00", "r_multiple": "1.05",
        "targets": [{"n": 1, "level": "45950", "hit": True, "planned_pct": "2.00", "planned_r": "0.95"},
                    {"n": 2, "level": "46850", "hit": False, "planned_pct": "4.00", "planned_r": "1.89"}],
        "equal_split_scenario": {"basis": "ASSUMED_EQUAL_SCENARIO", "official": False,
                                 "denominator": 0, "shares_pct": ["50", "50"],
                                 "pnl_pct": "1.00", "r_multiple": "0.47"},
        "estimated_first_level_r": {"value": "0.95", "official": False, "denominator": 0},
        "result_contract": {"availability": "PARTIAL_REALIZED_ONLY", "value": "0.60",
                            "sign": "WIN", "denominator": 1, "complete": False,
                            "residual_pct": "70.00", "unallocated_pct": "70.00",
                            "r_multiple": {"value": "0.28", "partial": True}},
    }


def test_card_model_four_axes_scenario_estimate_stop_market_price():
    model = measurement_card_model(
        _measurement(), shares=[30, None], stop_condition="1d",
        market_price={"symbol": "BTCUSDT", "market": "FUTURES", "price": 45052.6,
                      "source": "Binance", "observed_at": "2026-12-22T17:54:57+00:00"})
    assert set(model["axes"]) == {"status", "hits", "money", "distribution"}
    assert model["axes"]["distribution"]["basis"] == "PARTIAL"
    assert model["equal_split_scenario"]["official"] is False
    assert model["estimated_r"]["value"] == "0.95"
    assert "إغلاق شمعة يوم" in model["stop_condition_ar"]
    assert model["targets"][0]["share_pct"] == 30
    assert model["targets"][1]["share_pct"] is None
    text = render_result_card(model, detail=False)
    for needle in ("الحالة:", "الربح/الخسارة:", "حصص مذكورة جزئياً كما كُتبت، بلا إكمال",
                   "<b>الأهداف:</b>", "الحصة 30%",
                   "سيناريو منفصل بتوزيع متساوٍ افتراضي", "خارج النتيجة الرسمية والمقام",
                   "R تقديري من المستوى الأول", "تقديري، خارج المقام الرسمي",
                   "غير مخصص: <code>70.00%</code>", "BTCUSDT",
                   "العقود الآجلة Futures", "Binance", "12-22 20:54 بتوقيت عدن",
                   "فتح التحليل"):
        assert needle in text, needle
    detail = render_result_card(model, detail=True)
    for needle in ("سيناريو منفصل بتوزيع متساوٍ افتراضي", "خارج النتيجة الرسمية والمقام",
                   "غير مخصص: <code>70.00%</code>", "R تقديري", "خارج المقام الرسمي",
                   "BTCUSDT", "العقود الآجلة Futures"):
        assert needle in detail, needle
    assert any("المصدر Binance" in line and "وقت الرصد 12-22 20:54 بتوقيت عدن" in line for line in detail.splitlines())
    assert "0.0%" not in text


def test_zero_share_never_displayed():
    model = measurement_card_model(_measurement(), shares=[0, 0])
    assert all(t["share_pct"] is None for t in model["targets"])


# --- stage 6: labelled market price, symbol+market key ----------------------

@pytest.mark.asyncio
async def test_market_price_quote_spot_futures_not_mixed(monkeypatch):
    from capitalguard.application.services import price_service as ps

    async def fake_cached(self, symbol, market, force_refresh=False, allow_coingecko=True):
        return {"SPOT": 45052.6, "FUTURES": 45080.0}[str(market).upper()]

    monkeypatch.setattr(ps.PriceService, "get_cached_price", fake_cached)
    svc = ps.PriceService()
    spot = await svc.get_market_price_quote("BTCUSDT", "Spot")
    fut = await svc.get_market_price_quote("BTCUSDT", "Futures")
    assert spot["market"] == "SPOT" and spot["price"] == 45052.6
    assert fut["market"] == "FUTURES" and fut["price"] == 45080.0
    assert spot["source"] and spot["observed_at"] and not spot["aggregate"]


@pytest.mark.asyncio
async def test_aggregate_never_claims_futures(monkeypatch):
    from capitalguard.application.services import price_service as ps

    async def fake_cached(self, symbol, market, force_refresh=False, allow_coingecko=True):
        return 45129.0 if allow_coingecko else None

    monkeypatch.setattr(ps.PriceService, "get_cached_price", fake_cached)
    svc = ps.PriceService()
    assert await svc.get_market_price_quote("BTCUSDT", "Futures") is None
    agg = await svc.get_market_price_quote("BTCUSDT", "Futures", allow_aggregate=True)
    assert agg["aggregate"] is True and agg["market"] is None


# --- stage 7: collective audit states, split denominator, cost --------------

def _items():
    # provider_calls here are actual measurements returned with each
    # reading (stamped measured / no_core_request), never the Core count:
    # 5 Core requests, 6 measured provider calls.
    return [
        {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS", "ai_read_sends": 1,
         "core_requests": 1, "provider_calls": 1, "provider_calls_source": "measured"},
        {"state": "NON_AUDITABLE", "reason": "EXTRACTION_UNAVAILABLE", "ai_read_sends": 3,
         "core_requests": 3, "provider_calls": 4, "provider_calls_source": "measured"},
        {"state": "NON_AUDITABLE", "reason": "NO_STOP", "ai_read_sends": 1,
         "core_requests": 1, "provider_calls": 1, "provider_calls_source": "measured"},
        {"state": "EXCLUDED", "reason": "ANALYSIS", "ai_read_sends": 0,
         "core_requests": 0, "provider_calls": 0, "provider_calls_source": "no_core_request"},
    ]


def test_audit_split_denominator_and_states():
    from capitalguard.application.services.channel_audit_service import _summarize
    report = _summarize(_items(), scope_complete=True, phase="FINISHED", retry_available=True)
    assert report["audit_state"] == "PARTIAL"
    split = report["split_denominator"]
    assert split["denominator"] == 3 and split["read"] == 2 and split["unreadable"] == 1
    assert split["unreadable_reasons"] == {"EXTRACTION_UNAVAILABLE": 1}
    assert split["coverage"] == {"numerator": 1, "denominator": 3}
    assert report["channel_verdict_allowed"] is False  # below 30 completed
    assert report["manual_correction_in_collective"] is False

    stalled = _summarize(_items(), scope_complete=True, phase="FINISHED", retry_available=False)
    assert stalled["audit_state"] == "STALLED"
    done = _summarize([{"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS"}],
                      scope_complete=True, phase="FINISHED")
    assert done["audit_state"] == "COMPLETED"


def test_ai_cost_counts_provider_calls_tokens_cost_when_measured():
    from capitalguard.application.services.channel_audit_service import _ai_cost
    items = _items()
    items[0]["provider_usage"] = {"total_tokens": 1200, "cost": 0.01}
    cost = _ai_cost(items, {"phase": "FINISHED", "scope_complete": True})
    assert cost["provider_calls"] == 6
    assert cost["core_requests"] == 5
    assert cost["reader_sends"] == 5
    # Usage measured on one post only: tokens/cost stay unknown, not partial.
    assert cost["provider_tokens"] is None and cost["provider_cost"] is None


@pytest.mark.asyncio
async def test_one_core_request_many_attempts_never_publishes_one_call():
    # One Core request whose reader internally tried several provider
    # routes: Core measured only its own request. Without a measured
    # provider count returned with the reading, provider_calls is
    # unknown (null) — publishing 1 would understate the actual calls.
    from capitalguard.application.services import channel_audit_service as svc
    from capitalguard.application.services.historical_ai_shadow import AUDIT_ATTEMPTS
    budget = {"sends": 0, "core_requests": 0, "retries": 0}
    token = AUDIT_ATTEMPTS.set(budget)
    try:
        await svc._guard_attempt()
    finally:
        AUDIT_ATTEMPTS.reset(token)
    assert budget["core_requests"] == 1 and budget["sends"] == 1
    assert "provider_calls" not in budget
    assert svc._measured_provider_calls(budget, {"reading": {}}) is None
    item = {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
            "ai_read_sends": 1, "core_requests": 1,
            "provider_calls": None, "provider_calls_source": "unknown"}
    cost = svc._ai_cost([item], {"phase": "FINISHED", "scope_complete": True})
    assert cost["core_requests"] == 1
    assert cost["provider_calls"] is None


def test_provider_calls_only_from_actual_measurement_or_unknown():
    from capitalguard.application.services.channel_audit_service import (
        _ai_cost, _measured_provider_calls)
    # Measured several attempts behind one Core request: publish the
    # measured 4, with the Core counter kept separate at 1.
    assert _measured_provider_calls({"sends": 1}, {"provider_calls": 4}) == 4
    item = {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
            "ai_read_sends": 1, "core_requests": 1,
            "provider_calls": 4, "provider_calls_source": "measured"}
    cost = _ai_cost([item], {"phase": "FINISHED", "scope_complete": True})
    assert cost["core_requests"] == 1 and cost["provider_calls"] == 4
    # A measurement covering only part of the sends never understates.
    assert _measured_provider_calls({"sends": 3}, {"provider_calls": 1}) is None
    assert _measured_provider_calls(
        {"sends": 3},
        {"provider_calls": 5, "provider_calls_measured_sends": 3}) == 5
    # No Core request: proven zero. Invalid measurement: unknown.
    assert _measured_provider_calls({"sends": 0}) == 0
    assert _measured_provider_calls({"sends": 1}, {"provider_calls": True}) is None
    # Legacy stamp (Core counter under a provider name, no source):
    # provider calls stay unknown, Core requests still publish.
    legacy = {"state": "FULL_REPLAY", "reason": "CLOSED_TARGETS",
              "ai_read_sends": 1, "provider_calls": 1}
    cost = _ai_cost([legacy], {"phase": "FINISHED", "scope_complete": True})
    assert cost["core_requests"] == 1 and cost["provider_calls"] is None


def test_cost_refusal_arabic_retry_after_no_reading():
    from capitalguard.interfaces.api.routers.channel_audit import router
    assert router is not None
    import inspect
    from capitalguard.interfaces.api.routers import channel_audit as mod
    src = inspect.getsource(mod.start_public)
    assert "Retry-After" in src and "message_ar" in src and "reading_consumed" in src


def test_router_capability_closed_and_fingerprint_covers_behavior(monkeypatch):
    import sys
    sys.path.insert(0, "ai_service")
    from services.provider_router import ProviderRouter, get_provider_router
    router = ProviderRouter([])
    with pytest.raises(ValueError):
        router.routes_for("audio")
    monkeypatch.setenv("AI_RATE_LIMIT_COOLDOWN_SECONDS", "99")
    first = get_provider_router()
    monkeypatch.setenv("AI_RATE_LIMIT_COOLDOWN_SECONDS", "7")
    second = get_provider_router()
    assert first is not second
    assert second.rate_limit_cooldown_seconds == 7.0
