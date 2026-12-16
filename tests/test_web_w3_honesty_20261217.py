"""W3: the Web create path never invents leverage (no silent 20x, no fabricated 'Lev:' note)."""
import pytest

from capitalguard.interfaces.api.routers import webapp as web


def _payload(**kw):
    base = dict(actor_telegram_id=1, asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT", entry=100.0,
                stop_loss=95.0, targets_raw="110@100", notes="my note", channel_ids=[])
    base.update(kw)
    return web.AnalystRecommendationPreview(**base) if hasattr(web, "AnalystRecommendationPreview") else web.WebAppSignal(**base)


def test_leverage_has_no_silent_default():
    assert web.WebAppSignal.model_fields["leverage"].default is None if hasattr(web.WebAppSignal, "model_fields") \
        else web.WebAppSignal.__fields__["leverage"].default is None


def test_absent_leverage_is_absent_and_no_fabricated_note():
    cmd = web._web_recommendation_from_payload(_payload())
    assert "leverage_x" not in cmd and cmd["notes"] == "my note" and "Lev" not in cmd["notes"]


def test_explicit_futures_leverage_uses_the_core_field_not_a_note():
    cmd = web._web_recommendation_from_payload(_payload(leverage="10"))
    assert cmd["leverage_x"] == 10 and "Lev" not in cmd["notes"]


def test_spot_never_carries_leverage_and_invalid_values_are_refused():
    from capitalguard.application.services.creation_service import RecommendationValidationError
    assert "leverage_x" not in web._web_recommendation_from_payload(_payload(market="Spot"))
    with pytest.raises(RecommendationValidationError):
        web._web_recommendation_from_payload(_payload(market="Spot", leverage="20"))
    for bad in ("0", "126", "2.5", "x"):
        with pytest.raises(RecommendationValidationError):
            web._web_recommendation_from_payload(_payload(leverage=bad))
