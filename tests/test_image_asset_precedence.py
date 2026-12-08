"""An image-derived signal must not take its asset from the caption/header word when the image asset is missing or unusable."""
import pytest

from capitalguard.application.services.historical_semantic_materialization_service import (
    HistoricalSemanticMaterializationService as Svc,
)
from tests.test_historical_semantic_materialization_service import _image_result, _revision

SALT = iter("0123456789abcdef")


def _run(db_session, caption, asset, **kw):
    rev = _revision(db_session, caption, next(SALT))
    return Svc().materialize_revision(
        db_session, revision_id=rev.id,
        image_result=_image_result(entry="100", stop_loss="90", target="110", asset=asset, side="LONG"),
        default_market="FUTURES", **kw,
    )


def test_caption_alone_extracts_a_junk_asset_word(db_session):
    """Characterisation of the source: the text parser's fallback turns 'TEST ONLY' into asset TEST (text-only path)."""
    rev = _revision(db_session, "TEST ONLY", next(SALT))
    r = Svc().materialize_revision(db_session, revision_id=rev.id)
    assert r["canonical"]["asset"] == "TEST"


def test_agreeing_image_asset_with_junk_caption_is_conflict_not_test(db_session):
    r = _run(db_session, "TEST ONLY", "ETHUSDT")
    assert r["canonical"]["asset"] is None and r["status"] == "CONFLICT"


@pytest.mark.parametrize("bad_asset", ["ETH/USDT:", "ETH/USDT: LONG", None, "", "   "])
def test_unusable_image_asset_never_falls_back_to_caption_word(db_session, bad_asset):
    r = _run(db_session, "TEST ONLY", bad_asset)
    assert r["canonical"]["asset"] is None
    assert r["status"] == "INCOMPLETE"
    assert "asset" in r["missing_fields"]
    assert r["asset_source_issue"] == "IMAGE_ASSET_MISSING_OR_INVALID"
    assert r["canonical"]["entry"] == "100"  # numbers still reported, only the asset is withheld


def test_caption_naming_a_real_pair_is_not_trusted_when_image_asset_is_unusable(db_session):
    r = _run(db_session, "#BTCUSDT", "garbage:value")
    assert r["canonical"]["asset"] is None and r["status"] == "INCOMPLETE"


@pytest.mark.parametrize("good,expect", [("ETHUSDT", "ETHUSDT"), ("ETH/USDT", "ETHUSDT"), ("sol-usdt", "SOLUSDT")])
def test_valid_image_asset_without_caption_is_preserved(db_session, good, expect):
    r = _run(db_session, "", good)
    assert r["status"] == "SUCCESS" and r["canonical"]["asset"] == expect
    assert "asset_source_issue" not in r


def test_agreeing_caption_and_image_asset_still_succeeds(db_session):
    r = _run(db_session, "#ETHUSDT", "ETHUSDT")
    assert r["status"] == "SUCCESS" and r["canonical"]["asset"] == "ETHUSDT"


def test_failed_image_result_leaves_text_path_untouched(db_session):
    rev = _revision(db_session, "#BTCUSDT Futures LONG Entry 77K SL 76K TP 78K", next(SALT))
    r = Svc().materialize_revision(db_session, revision_id=rev.id, image_result={"status": "error"}, default_market="FUTURES")
    assert r["status"] == "SUCCESS" and r["canonical"]["asset"] == "BTCUSDT"


def test_complete_text_signal_with_decorative_photo_is_unchanged(db_session):
    """Regression guard: a photo with no financial fields and no asset must not blank a complete text signal."""
    rev = _revision(db_session, "#BTCUSDT Futures LONG Entry 77K SL 76K TP 78K", next(SALT))
    deco = {"status": "success", "data": {"market": "Futures"}}
    r = Svc().materialize_revision(db_session, revision_id=rev.id, image_result=deco, default_market="FUTURES")
    assert r["status"] == "SUCCESS" and r["canonical"]["asset"] == "BTCUSDT"
    assert "asset_source_issue" not in r


def test_complete_text_signal_with_empty_image_payload_is_unchanged(db_session):
    rev = _revision(db_session, "#BTCUSDT Futures LONG Entry 77K SL 76K TP 78K", next(SALT))
    r = Svc().materialize_revision(db_session, revision_id=rev.id, image_result={"status": "success", "data": {}}, default_market="FUTURES")
    assert r["status"] == "SUCCESS" and r["canonical"]["asset"] == "BTCUSDT"


def test_image_numbers_without_asset_still_withhold_caption_asset_even_with_full_text(db_session):
    rev = _revision(db_session, "#BTCUSDT Futures LONG Entry 77K SL 76K TP 78K", next(SALT))
    r = Svc().materialize_revision(db_session, revision_id=rev.id, image_result=_image_result(asset=None), default_market="FUTURES")
    assert r["canonical"]["asset"] is None and r["asset_source_issue"] == "IMAGE_ASSET_MISSING_OR_INVALID"


def test_card_for_asset_none_is_not_shown_as_complete_extraction():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": None, "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES"}
    card = build_single_result_card(cand, substatus="INCOMPLETE", internal_status="INCOMPLETE", allowed_actions={"DISMISS"})
    assert "تم استخراج التوصية" not in card.text
    assert "يحتاج استكمالًا" in card.text
    assert "TEST" not in card.text


def test_progression_with_withheld_asset_makes_no_replay_and_needs_review(db_session):
    from datetime import timedelta
    from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
    from tests.test_historical_forwarding_auto_progression import FakeProvider, SOURCE_TIME, _auto_batch, _candles
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text="TEST ONLY")
    proj = Svc().materialize_revision(db_session, revision_id=revision.id, image_result=_image_result(entry="100", stop_loss="90", target="110", asset="ETH/USDT:"), default_market="FUTURES")
    db_session.flush()
    assert proj["canonical"]["asset"] is None
    prov = FakeProvider(_candles(high=111))
    res = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=prov)
    assert prov.calls == 0 and res["progressed"] == 0 and res["review_required"] == 1
    assert res["items"][0]["status"] == "REVIEW_REQUIRED" and res["items"][0].get("replay_status") is None


def test_incomplete_card_keyboard_has_no_edit_or_complete_callback_through_real_builders():
    import inspect
    from capitalguard.interfaces.telegram import historical_forwarding_handler as hh
    from capitalguard.application.services.live_review_service import LiveReviewService
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    cand = {"asset": None, "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}], "market": "FUTURES"}
    card = build_single_result_card(cand, substatus="INCOMPLETE", internal_status="INCOMPLETE", allowed_actions={"DISMISS"},
                                    callback_data_factory=lambda a: f"hist:1:{a}")
    cbs = [b.callback_data for row in card.reply_markup.inline_keyboard for b in row]
    assert cbs == ["hist:1:DISMISS"]
    assert "تعديل القيم" not in card.text and "إكمال البيانات" not in card.text
    # the batch keyboard wrapper can only ever emit the three informational actions
    kb = hh._preview_action_markup(1, {"EDIT", "COMPLETE_DATA", "MANUAL_ENTRY", "ACCEPT_TEXT", "DISMISS"})
    assert [b.callback_data.rsplit(":", 1)[-1] for row in kb.inline_keyboard for b in row] == ["DISMISS"]
    # no caller of the card builders names an edit-type action
    src = inspect.getsource(hh) + inspect.getsource(LiveReviewService)
    for name in ("COMPLETE_DATA", "MANUAL_ENTRY"):
        assert f'"{name}"' not in src and f"'{name}'" not in src
    # EDIT: owner 80134611 allows it ONLY on a FAILED simulation (the draft card): the gate plus the callback, nowhere else.
    assert src.count('"EDIT"') == 2 and "if _edit_allowed(progression_items):" in src
