"""A market the message did not state is shown as assumed, identically on first cards and duplicate notices."""
from capitalguard.interfaces.telegram.historical_forwarding_handler import _mark_market_assumption
from capitalguard.interfaces.telegram.presentation_adapter import build_card

BASE = {"asset": "PEPEUSDT", "side": "SHORT", "entry": "1", "stop_loss": "2", "targets": [{"price": "0.5", "close_percent": 100}]}
LABEL = "افتراضي، غير مذكور في الرسالة"  # must never reach the main card


def _card(data):
    return build_card(data).text


def test_policy_default_market_is_labelled_assumed():
    d = _mark_market_assumption({**BASE, "market": "FUTURES"}, {"market_resolution": {"value": "FUTURES", "source": "POLICY_DEFAULT"}})
    assert d["market_source"] == "ASSUMED" and LABEL not in _card(d) and "FUTURES" in _card(d)


def test_stated_market_has_no_label():
    d = _mark_market_assumption({**BASE, "market": "SPOT"}, {"market_resolution": {"value": "SPOT", "source": "EXPLICIT"}})
    assert "market_source" not in d and LABEL not in _card(d)


def test_duplicate_card_takes_the_market_from_the_same_policy_source_as_the_first_card():
    for policy in ("FUTURES", "SPOT"):
        proj = {"market_resolution": {"value": policy, "source": "POLICY_DEFAULT"}}
        first = _mark_market_assumption({**BASE, "market": policy}, proj)
        dup = _mark_market_assumption({**BASE, "market": policy}, proj)
        assert dup["market"] == first["market"] == policy and LABEL not in _card(dup) and LABEL not in _card(first)


def test_no_stated_market_and_no_policy_shows_unspecified_never_a_made_up_market():
    d = _mark_market_assumption(dict(BASE), {})
    assert not d.get("market") and "market_source" not in d
    text = _card(d)
    assert "غير محدد" in text and "FUTURES" not in text and LABEL not in text


def test_the_vision_prompt_reads_a_market_only_when_the_image_prints_it():
    # Current contract (AI alone reads, stage 8): the vision prompt may carry
    # a market only as printed in the image — never inferred from the pair,
    # the leverage or the exchange, and omitted/null when not printed.
    import pathlib
    src = pathlib.Path("ai_service/services/image_parser.py").read_text()
    prompt = src.split("SYSTEM_PROMPT_VISION")[1].split('"""')[1]
    assert 'only if the image itself prints the market' in prompt
    assert 'omit "market" or return null' in prompt
    assert "Never infer it from the pair, the leverage or the exchange" in prompt


def test_reading_that_carries_its_own_market_is_left_alone():
    d = _mark_market_assumption({**BASE, "market": "SPOT"}, {})
    assert d["market"] == "SPOT" and "market_source" not in d


def test_ai_service_no_longer_invents_futures_for_an_image_that_does_not_state_it():
    import pathlib
    src = pathlib.Path("ai_service/services/image_parser.py").read_text()
    assert '"Futures")' not in src.split("parsed_object.setdefault(\"market\"")[1][:80]
    assert 'data.get("market", "Futures")' not in pathlib.Path("ai_service/main.py").read_text()
