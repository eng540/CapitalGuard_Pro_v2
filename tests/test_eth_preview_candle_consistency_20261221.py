"""ETH preview card (2026-12-21): a SHORT zone written near 3000 (zone to 3083,
daily-close stop above 3100, targets 2900/2800/2700) was displayed with the real
ETHUSDT Futures 1m candle price 1479.10 as its entry — targets above the entry,
no source, no market label, no consistency check at fill time.

The preview layer now keeps the candle provenance, names the candle's market,
shows symbol/market/interval/Aden time/price/not-from-text, and refuses a
contradictory candle price as an entry while preserving the reading."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from capitalguard.interfaces.telegram import text_signal_handler as tsh

ETH_TEXT = ("#ETH / #Short / مناطق الدخول من السعر الحالي الى سعر 3083 / "
            "ايقاف خسارة اغلاق يوم اعلى 3100 / الهدف 2900-2800-2700")
AT = "2026-12-21T17:19:00+00:00"  # 20:19 Asia/Aden


def _candle(price, market="FUTURES"):
    return {"price": price, "source": "POST_TIME_CANDLE", "asset": "ETHUSDT",
            "market": market, "at": AT, "candle_at": AT}


def _build(monkeypatch, candle, *, side="SHORT", stop=3100, targets=(2900, 2800, 2700),
           entry_high=3083, kind="ZONE", leverage=None):
    data = {"asset": "ETHUSDT", "side": side, "entry": None, "entry_kind": kind,
            "stop_loss": stop, "stop_close": "1d",
            "targets": [{"price": t, "close_percent": share} for t, share in
                        zip(targets, (40, 30, 30) if len(targets) == 3 else (100,) * len(targets))]}
    if entry_high is not None:
        data["entry_high"] = entry_high
    if leverage is not None:
        data["leverage"] = leverage

    async def read(raw, uid):
        return SimpleNamespace(stage=True, data=dict(data))

    async def candle_fn(raw, date, asset):
        return dict(candle) if candle else None

    monkeypatch.setattr(tsh, "read_signal_text", read)
    monkeypatch.setattr(tsh, "_resolve_market_entry", candle_fn)
    return asyncio.run(tsh.build_preview_from_text(
        ETH_TEXT, 1, 5, datetime(2026, 12, 21, 17, 19, tzinfo=timezone.utc)))


def test_contradictory_candle_price_is_never_the_entry_and_reading_is_preserved(monkeypatch):
    p = _build(monkeypatch, _candle("1479.10"))
    # No contradictory entry displayed or recorded; the reading is intact.
    assert p["entry"] is None and not p.get("entry_resolved_from_market")
    assert p["entry_high"] == 3083 and p["stop_loss"] == 3100
    assert [t["price"] for t in p["targets"]] == [2900, 2800, 2700]
    assert p["side"] == "SHORT" and p["entry_kind"] == "ZONE"
    # Provenance kept whole, not the price alone.
    assert p["entry_market_source"] == {**_candle("1479.10"), "interval": "1m"}
    card = tsh.render_preview_card(p)
    assert "الدخول: <code>1479" not in card
    # Arabic source line: symbol, candle market named, interval, Aden time, price, not from text.
    for fragment in ("ETHUSDT", "سوق الشمعة", "العقود الآجلة Futures", "شمعة 1m",
                     "2026-12-21 20:19 بتوقيت عدن", "1479.1", "وليس من النص"):
        assert fragment in card, fragment
    # Diagnosed Arabic alert: current price, why it contradicts, empty entry, reading kept.
    for fragment in ("لم يُسجَّل دخول بالسعر الحالي", "أهداف البيع SHORT", "2900",
                     "ليست دون السعر الحالي 1479.1", "الدخول فارغ والقراءة محفوظة",
                     "لم تُشغَّل محاكاة"):
        assert fragment in card, fragment
    # SHORT proves Futures (Spot here is long-only): inferred, announced, and
    # the card never asks the analyst to choose a market the clue already proves.
    assert p["market"] == "Futures" and "market" in p["inferred"]
    assert "مستنتج: السوق العقود الآجلة Futures" in card
    assert "قرينة الاتجاه بيع SHORT" in card and "لم يُذكر في النص" in card
    assert "الاتجاه SHORT مؤكد بقرينة الأسعار" in card
    assert "دخول حاضر بالسعر الحالي، لا أمر LIMIT بعيد" in card
    blockers = tsh.preview_blockers(p)
    assert not any("اختر السوق" in b for b in blockers)
    assert any("يناقض مستويات النص" in b for b in blockers)  # approval stays blocked


def test_consistent_candle_price_fills_with_named_source(monkeypatch):
    p = _build(monkeypatch, _candle("3050"))
    assert p["entry"] == "3050" and p["entry_resolved_from_market"] is True
    assert not p.get("entry_market_conflict")
    card = tsh.render_preview_card(p)
    assert "مصدر سعر الدخول" in card and "سوق الشمعة" in card
    assert "العقود الآجلة Futures" in card and "2026-12-21 20:19 بتوقيت عدن" in card
    assert "لم يُسجَّل دخول" not in card


def test_candle_from_another_market_than_the_text_is_refused():
    preview = {"asset": "ETHUSDT", "side": "SHORT", "market": "Spot", "stop_loss": 3100,
               "targets": [{"price": 2900}], "entry_high": 3083}
    reasons = tsh._candle_entry_conflicts(preview, _candle("3050", market="FUTURES"))
    assert reasons and "سوق الشمعة" in reasons[0] and "فوري Spot" in reasons[0]


def test_long_contradiction_and_zone_edge_are_diagnosed():
    preview = {"asset": "ETHUSDT", "side": "LONG", "stop_loss": 2800,
               "targets": [{"price": 3200}], "entry_high": 3300}
    reasons = tsh._candle_entry_conflicts(preview, _candle("3300"))
    joined = "؛ ".join(reasons)
    assert "أهداف الشراء LONG" in joined and "حد منطقة الدخول" in joined


def test_market_change_invalidates_candle_price_source_and_conflict(monkeypatch):
    # Consistent LONG fill from a Futures candle; choosing Spot in the values
    # editor must drop the price, its provenance and any refusal with it.
    p = _build(monkeypatch, _candle("3000"), side="LONG", stop=2800,
               targets=(3200,), entry_high=None, kind="MARKET")
    assert p["entry"] == "3000" and p["entry_market_source"]["market"] == "FUTURES"
    changed = tsh._apply_values_text(p, "market=Spot")
    assert changed["market"] == "Spot" and changed["entry"] is None
    assert not changed.get("entry_resolved_from_market")
    assert not changed.get("entry_market_source") and not changed.get("entry_market_conflict")
    assert "سوق الشمعة" not in tsh.render_preview_card(changed)


def test_asset_change_invalidates_refused_candle_alert(monkeypatch):
    p = _build(monkeypatch, _candle("1479.10"))
    assert p.get("entry_market_conflict")
    changed = tsh._apply_values_text(p, "asset=BTCUSDT")
    assert changed["entry"] is None
    assert not changed.get("entry_market_source") and not changed.get("entry_market_conflict")
    assert "1479.1" not in tsh.render_preview_card(changed)


def test_explicit_entry_edit_clears_candle_provenance(monkeypatch):
    p = _build(monkeypatch, _candle("1479.10"))
    changed = tsh._apply_values_text(p, "entry=3050")
    assert str(changed["entry"]) == "3050"
    assert not changed.get("entry_market_source") and not changed.get("entry_market_conflict")
    assert "لم يُسجَّل دخول" not in tsh.render_preview_card(changed)


def test_candle_open_time_is_the_candles_own_not_the_post_minute(monkeypatch):
    candle = {**_candle("3050"), "at": "2026-12-21T17:19:37+00:00",
              "candle_at": "2026-12-21T17:20:00+00:00"}
    p = _build(monkeypatch, candle)
    card = tsh.render_preview_card(p)
    assert "افتتاحها 2026-12-21 20:20 بتوقيت عدن" in card
    assert "20:19" not in card


def test_short_zone_far_edge_below_current_price_is_consistent(monkeypatch):
    # Reviewer case: candle 3050, written far edge 2950, stop 3100, targets
    # 2900/2800/2700 — the edge is not a ceiling and must not refuse the fill.
    p = _build(monkeypatch, _candle("3050"), entry_high=2950)
    assert p["entry"] == "3050" and not p.get("entry_market_conflict")


def test_editing_targets_reevaluates_the_refusal_instead_of_citing_deleted_levels(monkeypatch):
    p = _build(monkeypatch, _candle("1479.10"))
    assert p.get("entry_market_conflict") and p["entry"] is None
    changed = tsh._apply_values_text(p, "targets=1300@40 1200@30 1100@30")
    # Levels corrected into consistency accept the same sourced price; no stale alert.
    assert changed["entry"] == "1479.10" and not changed.get("entry_market_conflict")
    card = tsh.render_preview_card(changed)
    assert "لم يُسجَّل دخول" not in card and "أهداف البيع SHORT (2900" not in card
    # Editing back into contradiction refuses again with the current levels cited.
    again = tsh._apply_values_text(changed, "targets=2900@40 2800@30 2700@30")
    assert again["entry"] is None and "2900" in again["entry_market_conflict"]


def test_side_inferred_from_written_prices_and_market_from_that_side(monkeypatch):
    p = _build(monkeypatch, _candle("3050"), side=None)
    assert p["side"] == "SHORT" and p["market"] == "Futures"
    assert set(p["inferred"]) >= {"side", "market"}
    card = tsh.render_preview_card(p)
    assert "مستنتج: الاتجاه SHORT" in card and "مستنتج: السوق العقود الآجلة Futures" in card


def test_leverage_infers_futures_for_a_long(monkeypatch):
    p = _build(monkeypatch, _candle("3000"), side="LONG", stop=2800, targets=(3200,),
               entry_high=None, kind="MARKET", leverage=10)
    assert p["market"] == "Futures" and "رافعة" in p["inferred"]["market"]
    assert p["order_type"] == "MARKET" and "order_type" in p["inferred"]


def test_stated_side_contradicting_price_clues_is_exposed_not_overwritten(monkeypatch):
    # Stated LONG, but stop above and targets below the written entry edge: SHORT clues.
    p = _build(monkeypatch, _candle("3050"), side="LONG")
    assert p["side"] == "LONG"
    assert any("يناقض قرينة الأسعار" in c for c in p["inference_conflicts"])
    assert any("يناقض قرينة الأسعار" in b for b in tsh.preview_blockers(p))


def test_no_clue_no_inferred_value(monkeypatch):
    # LONG without leverage and without decisive levels: market stays unchosen.
    p = _build(monkeypatch, None, side="LONG", stop=None, targets=(), entry_high=None, kind="MARKET")
    assert not p.get("market") and "market" not in (p.get("inferred") or {})


def test_inferred_market_order_retires_when_entry_is_typed(monkeypatch):
    p = _build(monkeypatch, _candle("100"), side="LONG", stop=90, targets=(110,),
               entry_high=None, kind="MARKET")
    assert p["order_type"] == "MARKET" and "order_type" in p["inferred"]
    changed = tsh._apply_values_text(p, "entry=101")
    assert str(changed["entry"]) == "101"
    assert changed.get("order_type") is None and "order_type" not in changed["inferred"]
    assert any("اختر نوع الطلب" in b for b in tsh.preview_blockers(changed))


def test_inferred_futures_retires_when_short_becomes_long_without_leverage(monkeypatch):
    p = _build(monkeypatch, _candle("3050"))
    assert p["market"] == "Futures" and "market" in p["inferred"]
    changed = tsh._apply_values_text(
        p, "side=LONG\nentry=3000\nstop=2800\ntargets=3200@100")
    assert changed["side"] == "LONG" and not changed.get("market")
    assert "market" not in changed["inferred"]
    assert any("اختر السوق" in b for b in tsh.preview_blockers(changed))


def test_candle_price_is_never_the_written_reference_for_side_inference(monkeypatch):
    # No stated side, no written entry number: the candle fills 100, and a
    # notes-only edit must not turn that market number into a written clue.
    p = _build(monkeypatch, _candle("100"), side=None, stop=90, targets=(110,),
               entry_high=None, kind="MARKET")
    assert p["entry"] == "100" and not p.get("side")
    changed = tsh._apply_values_text(p, "notes=مراجعة")
    assert not changed.get("side") and "side" not in changed["inferred"]
    assert "الدخول المكتوب" not in tsh.render_preview_card(changed)


def test_spot_candle_never_becomes_futures_entry_when_leverage_infers_futures(monkeypatch):
    p = _build(monkeypatch, _candle("100", market="SPOT"), side="LONG", stop=90,
               targets=(110,), entry_high=None, kind="MARKET")
    assert p["entry"] == "100" and not p.get("market")
    changed = tsh._apply_values_text(p, "order_type=LIMIT\nleverage=5")
    assert changed["market"] == "Futures"
    assert changed["entry"] is None and "سوق الشمعة" in changed["entry_market_conflict"]
    assert tsh.preview_blockers(changed)


def test_spot_candle_never_becomes_futures_entry_when_short_infers_futures(monkeypatch):
    p = _build(monkeypatch, _candle("100", market="SPOT"), side="LONG", stop=90,
               targets=(110,), entry_high=None, kind="MARKET")
    changed = tsh._apply_values_text(
        p, "side=SHORT\norder_type=LIMIT\nstop=110\ntargets=90@100")
    assert changed["side"] == "SHORT" and changed["market"] == "Futures"
    assert changed["entry"] is None and "سوق الشمعة" in changed["entry_market_conflict"]
    assert tsh.preview_blockers(changed)


def test_single_field_side_edit_keeps_analyst_choice_and_exposes_conflict():
    from unittest.mock import AsyncMock
    preview = tsh.new_preview_state("x", {
        "asset": "ETHUSDT", "side": None, "entry": 100, "stop_loss": 110,
        "targets": [{"price": 90, "close_percent": 100}]}, 5, None)
    preview.update(source="forward", card_message_id=555)
    tsh._apply_clue_inference(preview)
    assert preview["side"] == "SHORT" and "side" in preview["inferred"]
    tsh._register_edit_prompt(777, 888, preview["pid"], "side")
    message = SimpleNamespace(
        text="LONG", chat_id=777, message_id=889,
        reply_to_message=SimpleNamespace(message_id=888),
        from_user=SimpleNamespace(id=777), reply_text=AsyncMock(), reply_html=AsyncMock())
    context = SimpleNamespace(
        user_data={tsh.PREVIEW_KEY: preview},
        bot=SimpleNamespace(edit_message_text=AsyncMock(), delete_message=AsyncMock()))
    asyncio.run(tsh.text_signal_correction(SimpleNamespace(message=message), context))
    assert preview["side"] == "LONG" and "side" not in preview["inferred"]
    assert any("يناقض قرينة الأسعار" in c for c in preview["inference_conflicts"])
