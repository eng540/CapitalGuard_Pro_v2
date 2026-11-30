"""A market the message did not state is shown as assumed, identically on first cards and duplicate notices."""
from capitalguard.interfaces.telegram.historical_forwarding_handler import _mark_market_assumption
from capitalguard.interfaces.telegram.presentation_adapter import build_card

BASE = {"asset": "PEPEUSDT", "side": "SHORT", "entry": "1", "stop_loss": "2", "targets": [{"price": "0.5", "close_percent": 100}]}
LABEL = "افتراضي، غير مذكور في الرسالة"


def _card(data):
    return build_card(data).text


def test_policy_default_market_is_labelled_assumed():
    d = _mark_market_assumption({**BASE, "market": "FUTURES"}, {"market_resolution": {"value": "FUTURES", "source": "POLICY_DEFAULT"}})
    assert d["market_source"] == "ASSUMED" and LABEL in _card(d) and "FUTURES" in _card(d)


def test_stated_market_has_no_label():
    d = _mark_market_assumption({**BASE, "market": "SPOT"}, {"market_resolution": {"value": "SPOT", "source": "EXPLICIT"}})
    assert "market_source" not in d and LABEL not in _card(d)


def test_duplicate_card_without_a_projection_gets_the_same_assumed_market_as_the_first_card():
    first = _mark_market_assumption({**BASE, "market": "FUTURES"}, {"market_resolution": {"source": "POLICY_DEFAULT"}})
    dup = _mark_market_assumption(dict(BASE), {})
    assert dup["market"] == first["market"] == "FUTURES" and LABEL in _card(dup) and LABEL in _card(first)


def test_reading_that_carries_its_own_market_is_left_alone():
    d = _mark_market_assumption({**BASE, "market": "SPOT"}, {})
    assert d["market"] == "SPOT" and "market_source" not in d


def test_ai_service_no_longer_invents_futures_for_an_image_that_does_not_state_it():
    import pathlib
    src = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert '"Futures")' not in src.split("parsed_object.setdefault(\"market\"")[1][:80]
    assert 'data.get("market", "Futures")' not in pathlib.Path("ai_service/main.py").read_text()
