"""Asset from two independent sources: the chart title read from the image and the caption hashtag/cashtag, exact match only."""
import pytest

import itertools

from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as Svc
from tests.test_historical_semantic_materialization_service import _image_result, _revision

_SALT = itertools.cycle("0123456789abcdef")


def _run(db_session, caption, asset):
    rev = _revision(db_session, caption, next(_SALT))
    return Svc().materialize_revision(db_session, revision_id=rev.id,
                                      image_result=_image_result(entry="100", stop_loss="90", target="110", asset=asset, side="LONG"),
                                      default_market="FUTURES")

TITLE = "SHELL / TetherUS · 2ساعة · Binance"


def test_title_and_caption_tags_agree_gives_asset_and_success(db_session):
    r = _run(db_session, "#shell $shell", TITLE)
    assert r["canonical"]["asset"] == "SHELLUSDT"
    assert r["status"] == "SUCCESS" and "asset" not in r["missing_fields"]
    assert "asset_source_issue" not in r
    ev = r["field_evidence"]["asset"][0]
    assert ev["verification"] == "IMAGE_TITLE_CAPTION_AGREE" and ev["modality"] == "IMAGE_AND_CAPTION"
    assert r["canonical"]["entry"] == "100"


@pytest.mark.parametrize("caption", ["#doge $doge", "#shell #doge", "$shell and $btc", "", "shell long", "TEST ONLY"])
def test_disagreement_extra_tag_or_no_tag_gives_no_asset(db_session, caption):
    r = _run(db_session, caption, TITLE)
    assert r["canonical"]["asset"] is None
    assert r["asset_source_issue"] == "IMAGE_ASSET_MISSING_OR_INVALID" and r["status"] == "INCOMPLETE"


@pytest.mark.parametrize("title", ["garbage:value", "SHELL", "SHELL / BTC", "OTHER / TetherUS", None])
def test_title_without_a_usdt_pair_or_with_other_base_gives_no_asset(db_session, title):
    r = _run(db_session, "#shell $shell", title)
    if title == "SHELL":
        assert r["canonical"]["asset"] == "SHELL"  # a clean image asset is the existing path, untouched
    else:
        assert r["canonical"]["asset"] is None


def test_caption_tag_with_usdt_suffix_agrees(db_session):
    assert _run(db_session, "#shellusdt", TITLE)["canonical"]["asset"] == "SHELLUSDT"


def _card(asset, status):
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": asset, "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES"}
    return build_single_result_card(cand, replay_result={"replay_status": status, "failure_reason": "boom"}).text


@pytest.mark.parametrize("status", ["FAILED", "PROGRESSION_FAILED", "REPLAY_PENDING", ""])
def test_card_without_asset_says_no_simulation_asset_unconfirmed(status):
    text = _card(None, status)
    assert "لا محاكاة: الأصل غير مؤكد" in text
    assert "تعذر تشغيل" not in text and "boom" not in text


def test_duplicate_card_without_asset_keeps_registered_line_and_adds_reason():
    text = _card(None, "ALREADY_REGISTERED")
    assert "هذه الرسالة مسجلة مسبقًا" in text and "لا محاكاة: الأصل غير مؤكد" in text


def test_card_with_asset_explains_failure_in_arabic_never_raw():
    text = _card("BTCUSDT", "FAILED")
    assert "السبب: تعذر تشغيل المحاكاة (خطأ داخلي)" in text
    assert "boom" not in text and "الأصل غير مؤكد" not in text


@pytest.mark.parametrize("replay,needle", [
    ({"replay_status": "REPLAY_PARTIAL", "failure_reason": "Historical candle provider returned no evidence"}, "لا توجد شموع مكتملة"),
    ({"replay_status": "REPLAY_PARTIAL", "termination_reason": "DATA_TRUNCATED_WHILE_ACTIVE"}, "ما زالت مفتوحة"),
    ({"replay_status": "REPLAY_PARTIAL", "coverage_status": "GAPPED"}, "التغطية جزئية"),
    ({"replay_status": "REPLAY_PARTIAL", "coverage_status": "UNAVAILABLE"}, "لا تتوفر بيانات تغطي الفترة المطلوبة"),
    ({"replay_status": "REPLAY_PARTIAL"}, "لا نتيجة نهائية بعد؛ التفاصيل محفوظة"),
    ({"replay_status": "SOMETHING_NEW"}, "لا نتيجة نهائية بعد؛ التفاصيل محفوظة"),
])
def test_partial_replay_card_shows_a_specific_reason_never_the_generic_line(replay, needle):
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": "SOLUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES"}
    text = build_single_result_card(cand, replay_result=replay).text
    assert needle in text and "لم تكتمل بعد" not in text and "ستُعاد" not in text


def test_asset_conflict_logs_the_disagreeing_values(caplog):
    import logging
    from types import SimpleNamespace as NS
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
    def row(i, ft, val, mod):
        return NS(id=i, field_type=ft, value_json=val, normalized_value=val, span_text=str(val), status="CANDIDATE", review_status="PENDING",
                  provenance_json={"modality": mod}, extractor_version="t")
    rows = [row(1, "ASSET", "SHELL", "TEXT"), row(2, "ASSET", "SHELLX", "IMAGE")]
    with caplog.at_level(logging.WARNING):
        out = S()._build_projection(rows, raw_text="#shell", image_payload=None)
    assert "asset" in out["conflicting_fields"]
    msgs = [r.getMessage() for r in caplog.records if "asset conflict" in r.getMessage()]
    assert msgs and "SHELL" in msgs[0] and "SHELLX" in msgs[0] and "IMAGE" in msgs[0]


def _proj(values):
    from types import SimpleNamespace as NS
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
    rows = [NS(id=i, field_type="ASSET", value_json=v, normalized_value=v, span_text=v, status="CANDIDATE", review_status="PENDING",
               provenance_json={"modality": "IMAGE" if i else "TEXT"}, extractor_version="t") for i, v in enumerate(values)]
    return S()._build_projection(rows, raw_text="x", image_payload=None)


import pytest

@pytest.mark.parametrize("values,expected", [
    (["SHELL", "SHELLUSDT"], "SHELLUSDT"),
    (["SHELL/USDT", "SHELL"], "SHELLUSDT"),
    (["BTCUSDT", "BTC"], "BTCUSDT"),
    (["ETHUSDC", "ETH"], "ETHUSDC"),
    (["SOLTETHERUS", "SOL"], "SOLUSDT"),
    (["SOL/TETHERUS", "SOLUSDT"], "SOLUSDT"),
    (["USDC", "USDCUSDT"], "USDCUSDT"),
])
def test_same_base_and_one_quote_agree(values, expected):
    out = _proj(values)
    assert "asset" not in out["conflicting_fields"] and out["canonical"]["asset"] == expected


@pytest.mark.parametrize("values", [
    ["SHELL", "SHELX"],            # different base
    ["BTCUSDT", "BTCUSDC"],        # different quote
    ["SHELL", "SHELLX"],           # extra letters are a different asset
    ["BTCUSDT", "ETHUSDT"],
    ["SHELL", "SHELLUSDT", "SHELLUSDC"],
    ["1000PEPE", "PEPE"],          # a multiplier prefix is a different quoted unit
    ["BTC", "BTCBUSD"],            # BUSD is not a kept quote: BTCBUSD is a different string, stays a conflict
])
def test_different_base_or_quote_stays_a_conflict(values):
    out = _proj(values)
    assert "asset" in out["conflicting_fields"] and out["canonical"]["asset"] is None


def test_conflict_log_truncates_each_value_to_20_chars(caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        _proj(["A" * 40, "B" * 40])
    msg = [r.getMessage() for r in caplog.records if "asset conflict" in r.getMessage()][0]
    assert "A" * 20 in msg and "A" * 21 not in msg and "B" * 21 not in msg
