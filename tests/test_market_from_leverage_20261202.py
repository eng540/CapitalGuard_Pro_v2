"""Owner rule (2026-12-02): no market stated but a leverage named = FUTURES, firm; stated spot + leverage = needs review."""
import pytest

from capitalguard.application.services import historical_single_truth as H
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
from capitalguard.interfaces.telegram.historical_forwarding_handler import _mark_market_assumption
from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card

BASE = {"asset": "BTCUSDT", "side": "SHORT", "entry": "91500", "stop_loss": "92000", "targets": [{"price": "91300", "close_percent": 100}]}


def _res(raw, default="FUTURES"):
    p = S()._build_projection([], raw_text=raw, image_payload=None, default_market=default)
    return p["market_resolution"], p["canonical"]["market"], p


def test_a_leverage_only_is_inferred_futures():
    res, market, p = _res("BTCUSDT SHORT 20x\nentry 91500")
    assert (res["source"], market) == ("INFERRED_FROM_LEVERAGE", "FUTURES") and "market" not in p["unspecified_fields"]


def test_b_explicit_futures_is_unchanged():
    res, market, _ = _res("BTCUSDT futures SHORT 20x entry 91500")
    assert (res["source"], market) == ("EXPLICIT", "FUTURES")


def test_c_explicit_spot_with_leverage_stays_spot_and_is_flagged():
    res, market, _ = _res("BTCUSDT spot\nSHORT 20x\nentry 91500")
    assert (res["source"], market, res.get("note")) == ("EXPLICIT", "SPOT", "SPOT_WITH_LEVERAGE")
    out = _mark_market_assumption({"market": "SPOT"}, {"market_resolution": res})
    assert out["market_leverage_conflict"] is True
    card = build_single_result_card({**BASE, "market": "SPOT", "market_leverage_conflict": True}).text
    assert "تحتاج مراجعة: السوق المذكور في الرسالة فوري مع ذكر رافعة" in card and "المحاكاة تستخدم السوق المذكور (الفوري)" in card


def test_d_no_leverage_no_market_keeps_the_default_label():
    res, market, _ = _res("BTCUSDT SHORT entry 91500")
    assert res["source"] == "POLICY_DEFAULT"
    out = _mark_market_assumption({"market": "FUTURES"}, {"market_resolution": res})
    assert out["market_source"] == "ASSUMED"
    assert "افتراضي، غير مذكور" not in build_single_result_card({**BASE, **out}).text


def test_e_inferred_futures_wording_and_no_silent_spot_fallback_message():
    res = {"source": "INFERRED_FROM_LEVERAGE", "value": "FUTURES"}
    out = _mark_market_assumption({"market": None}, {"market_resolution": res})
    assert out["market"] == "FUTURES" and out["market_source"] == "INFERRED_LEVERAGE"
    text = build_single_result_card({**BASE, **out}).text
    assert "FUTURES</code>" in text and "مستنتج" not in text and "افتراضي" not in text
    failed = build_single_result_card({**BASE, **out}, replay_result={"replay_status": "PROVIDER_UNAVAILABLE"}).text
    assert "بيانات العقود غير متاحة" in failed
    ok = build_single_result_card({**BASE, **out}, replay_result={"replay_status": "COMPLETED"}).text
    assert "بيانات العقود غير متاحة" not in ok


@pytest.mark.parametrize("raw", ["BTCUSDT SHORT no leverage entry 91500", "BTCUSDT SHORT TP1 2x reward entry 91500", "BTCUSDT SHORT risk 3x entry 91500"])
def test_f_unrelated_leverage_words_do_not_infer(raw):
    res, _, _ = _res(raw)
    assert res["source"] == "POLICY_DEFAULT"


def test_single_truth_projection_follows_the_same_rule():
    rec = {"reading": {"asset": "BTCUSDT", "side": "SHORT", "entry": "91500", "stop_loss": "92000", "targets": ["91300"], "leverage": "20"}}
    p = H.projection_from_record(rec, {}, "FUTURES")
    assert p["market_resolution"]["source"] == "INFERRED_FROM_LEVERAGE" and p["canonical"]["market"] == "FUTURES"
    rec["reading"]["market"] = "SPOT"
    p = H.projection_from_record(rec, {}, "FUTURES")
    assert p["market_resolution"]["source"] == "EXPLICIT" and p["market_resolution"]["note"] == "SPOT_WITH_LEVERAGE"
    rec["reading"].pop("market"); rec["reading"].pop("leverage")
    assert H.projection_from_record(rec, {}, "FUTURES")["market_resolution"]["source"] in ("POLICY_DEFAULT", None)


from capitalguard.interfaces.telegram.leverage_text import market_leverage, valid_leverage


@pytest.mark.parametrize("raw", ["BTCUSDT potential 10x", "SOL long expecting 5x profit", "100x gem", "x2", "targets 2x-3x", "BTC LONG\nTP1 2x\nreward 3x",
                                 "ETH SHORT up to 10x return", "buy ETH risk 3x"])
def test_r3_promo_and_target_phrases_never_count(raw):
    assert market_leverage(raw) is None
    assert _res(raw)[0]["source"] == "POLICY_DEFAULT"


@pytest.mark.parametrize("raw,n", [("🔴 SHORT • 20x\n#BTCUSDT", 20), ("BTCUSDT\nLeverage: 20x", 20), ("BTCUSDT SHORT Cross 10x", 10), ("رافعة 15 BTCUSDT", 15),
                                   ("#BTCUSDT LONG x25", 25), ("ETH short isolated 5x entry 3000", 5), ("BTCUSDT 125x LONG", 125)])
def test_r3_header_line_or_leverage_word_counts(raw, n):
    assert market_leverage(raw) == n
    assert _res(raw)[0]["source"] == "INFERRED_FROM_LEVERAGE"


@pytest.mark.parametrize("value", [0, 126, 1000, -5, "abc", None, "", "x"])
def test_r3_cap_applies_to_text_and_ai_reading(value):
    assert valid_leverage(value) is None
    assert market_leverage(f"BTCUSDT SHORT leverage {value}") is None if isinstance(value, int) else True
    rec = {"reading": {"asset": "BTCUSDT", "side": "SHORT", "entry": "1", "stop_loss": "2", "targets": ["0.5"], "leverage": value}}
    assert H.projection_from_record(rec, {}, "FUTURES")["market_resolution"]["source"] in ("POLICY_DEFAULT", None)


def test_r3_valid_ai_leverage_counts():
    assert valid_leverage("20x") == 20 and valid_leverage(125) == 125 and valid_leverage("1") == 1


def test_the_real_btcusdt_message_is_inferred_futures():
    from tests.test_parcel_close_percent_20261202 import TEXT
    res, market, _ = _res(TEXT, default=None)
    assert (res["source"], market) == ("INFERRED_FROM_LEVERAGE", "FUTURES")


import pytest as _pytest
from capitalguard.interfaces.telegram.leverage_text import market_leverage as _ml


@_pytest.mark.parametrize("line", [
    "#SOL LONG this can do 10x", "BTC long, 10x from here", "buy #ETH 3x your money", "long BTC, expecting a 5x",
    "BTC buy now, moon 100x", "BTC LONG with SL 2x ATR", "Long ETH, stop = 2x", "SOL buy 3x-5x"])
def test_free_prose_nx_is_never_leverage(line):
    assert _ml(line) is None


@_pytest.mark.parametrize("line,n", [("🔴 SHORT • 20x", 20), ("#BTCUSDT LONG x25", 25), ("BTCUSDT 125x LONG", 125)])
def test_header_only_nx_still_counts(line, n):
    assert _ml(line) == n


@_pytest.mark.parametrize("line", ["BTC LONG SL 2x", "ETH SHORT SL 2x", "BTC LONG ATR 2x", "BTC LONG ROI 10x", "SOL BUY NOW 5x",
                                   "BTC LONG ALL IN 10x", "BTC LONG MOON 100x", "BTC LONG WIN 3x"])
def test_caps_words_are_not_symbols(line):
    assert _ml(line, "BTCUSDT") is None


def test_one_bare_symbol_header_counts():
    assert _ml("BTC LONG 10x", "BTCUSDT") == 10 and _ml("LONG ETH 5x", "ETHUSDT") == 5
    assert _ml("BTC LONG 10x") is None     # no parsed asset: a bare caps token is never trusted


@_pytest.mark.parametrize("line", ["LONG SL 2x", "SHORT NOW 5x", "SELL ALL 5x", "LONG ATR 2x", "BUY MAX 10x", "LONG DCA 3x"])
def test_caps_word_is_not_the_asset_base(line):
    assert _ml(line, "BTCUSDT") is None and _ml(line) is None


def _e2e(raw):
    from types import SimpleNamespace as NS

    def row(i, ft, val):
        return NS(id=i, field_type=ft, value_json=val, normalized_value=val, span_text=str(val), status="CANDIDATE",
                  review_status="PENDING", provenance_json={"modality": "TEXT"}, extractor_version="t")
    rows = [row(1, "ASSET", "BTCUSDT"), row(2, "DIRECTION", "LONG"), row(3, "ENTRY", "91500"), row(4, "STOP_LOSS", "90000"), row(5, "TARGET", "93000")]
    return S()._build_projection(rows, raw_text=raw, image_payload=None, default_market=None)


def test_e2e_bare_caps_header_counts_only_with_the_parsed_asset_read():
    """"BTC LONG 10x" through _build_projection with the asset read as BTCUSDT: FUTURES; caps words like SL never."""
    p = _e2e("BTC LONG 10x\nentry 91500")
    assert p["canonical"].get("asset") == "BTCUSDT"
    assert (p["market_resolution"]["source"], p["canonical"]["market"]) == ("INFERRED_FROM_LEVERAGE", "FUTURES")
    q = _e2e("BTC LONG SL 10x\nentry 91500")
    assert q["market_resolution"]["source"] != "INFERRED_FROM_LEVERAGE" and q["canonical"]["market"] is None


def test_card_label_matches_the_failure_kind():
    res = {"source": "INFERRED_FROM_LEVERAGE", "value": "FUTURES"}
    out = _mark_market_assumption({"market": None}, {"market_resolution": res})
    card = lambda r: build_single_result_card({**BASE, **out}, replay_result=r).text
    code_error = card({"replay_status": "FAILED", "error_type": "ValueError"})
    assert "تعذر تشغيل المحاكاة (خطأ داخلي)" in code_error and "ValueError" not in code_error and "بيانات العقود غير متاحة" not in code_error
    provider = card({"replay_status": "FAILED", "failure_code": "PROVIDER_UNAVAILABLE", "failure_reason": "x"})
    assert "بيانات العقود غير متاحة" in provider and "خطأ داخلي" not in provider
    partial = card({"replay_status": "REPLAY_PARTIAL"})
    assert "بيانات العقود غير متاحة" not in partial and "خطأ داخلي" not in partial


def test_replay_error_detail_has_location_and_masks_values():
    from capitalguard.application.services.historical_forwarding_service import _safe_error_detail
    try:
        raise ValueError("bad value 'secret-token' at 1764633600000 for 91850.9")
    except ValueError as exc:
        d = _safe_error_detail(exc)
    assert d.startswith("ValueError@test_market_from_leverage_20261202.py:test_replay_error_detail") and "secret" not in d and "91850" not in d and "cannot" not in d.split(" msg=")[0] and "1764633600000" not in d


def test_failure_reason_alone_does_not_trigger_data_label():
    res = {"source": "INFERRED_FROM_LEVERAGE", "value": "FUTURES"}
    out = _mark_market_assumption({"market": None}, {"market_resolution": res})
    t = build_single_result_card({**BASE, **out}, replay_result={"replay_status": "FAILED", "failure_reason": "something"}).text
    assert "بيانات العقود غير متاحة" not in t


def _run_batch(db_session, caplog, error):
    import logging
    from datetime import timedelta
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from tests.test_historical_forwarding_auto_progression import SOURCE_TIME, FakeProvider
    from tests.test_market_unspecified_does_not_block_20261130 import _seeded_batch
    # Stage 8: no local interpreter reads the text; seed the stored AI reading.
    batch, _, _, _ = _seeded_batch(db_session, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    with caplog.at_level(logging.DEBUG):
        res = HistoricalForwardingService().auto_progress_canonical_batch(
            db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=FakeProvider(error=error))
    return res["items"][0]


def test_except_path_value_error_sets_error_type_card_and_log(db_session, caplog):
    item = _run_batch(db_session, caplog, ValueError("boom 'secret-9999' 123456"))
    assert item["error_type"] == "ValueError" and item["replay_status"] == "FAILED"
    res = {"source": "INFERRED_FROM_LEVERAGE", "value": "FUTURES"}
    out = _mark_market_assumption({"market": None}, {"market_resolution": res})
    text = build_single_result_card({**BASE, **out}, replay_result=item).text
    assert "تعذر تشغيل المحاكاة (خطأ داخلي)" in text and "ValueError" not in text and "بيانات العقود غير متاحة" not in text
    rec = [r.getMessage() for r in caplog.records if "G6 batch replay failed" in r.getMessage()]
    assert rec and "detail=ValueError@" in rec[0] and " app=" in rec[0] and "secret" not in rec[0] and "123456" not in rec[0]
