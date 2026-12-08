"""M3 gate (a): the SignalCandidate contract. Pure data; nothing creates or tracks from it yet."""
import dataclasses
from datetime import datetime, timezone
from decimal import Decimal
import pytest
from capitalguard.domain.signal_candidate import CONTRACT_VERSION, CandidateError, SignalCandidate, from_reading

GOOD = {"asset": "btcusdt", "side": "long", "entry": Decimal("100"), "stop_loss": Decimal("90"),
        "targets": [{"price": Decimal("110"), "close_percent": 50.0}, {"price": Decimal("120"), "close_percent": 50.0}]}
T0 = datetime(2026, 12, 8, 0, 25, 37, tzinfo=timezone.utc)


def test_builds_with_normalised_fields():
    c = from_reading(GOOD, original_published_at=T0, channel_info={"id": -100123, "title": "Ch"})
    assert (c.asset, c.side, c.entry, c.stop_loss) == ("BTCUSDT", "LONG", Decimal("100"), Decimal("90"))
    assert [(t.price, t.close_percent) for t in c.targets] == [(Decimal("110"), 50.0), (Decimal("120"), 50.0)]
    assert c.original_published_at == T0 and c.channel_id == -100123 and c.channel_title == "Ch"
    assert c.contract_version == CONTRACT_VERSION == 1 and c.source_kind == "FORWARD"


def test_market_unstated_is_futures_assumed():
    c = from_reading(GOOD)
    assert (c.market, c.market_assumed) == ("Futures", True)


@pytest.mark.parametrize("stated,market", [("Spot", "Spot"), ("SPOT", "Spot"), ("Futures", "Futures"), ("futures", "Futures")])
def test_market_stated_is_not_assumed(stated, market):
    c = from_reading({**GOOD, "market": stated})
    assert (c.market, c.market_assumed) == (market, False)


def test_chart_basis_and_flags_carried_sorted():
    c = from_reading({**GOOD, "values_basis": "CHART", "review_flags": ["B", "A", "A"]})
    assert c.values_basis == "CHART" and c.review_flags == ("A", "B")
    assert from_reading({**GOOD, "values_basis": "garbage"}).values_basis == "STATED"


def test_candidate_is_immutable():
    c = from_reading(GOOD)
    with pytest.raises(dataclasses.FrozenInstanceError):
        c.entry = Decimal("1")  # type: ignore[misc]
    assert isinstance(c, SignalCandidate)


@pytest.mark.parametrize("patch,code", [
    ({"side": "UP"}, "SIDE_INVALID"), ({"side": None}, "SIDE_INVALID"), ({"asset": " "}, "ASSET_INVALID"),
    ({"targets": []}, "TARGETS_INVALID"), ({"entry": None}, "NUMBER_INVALID"), ({"entry": 0}, "NUMBER_INVALID"),
    ({"stop_loss": Decimal("NaN")}, "NUMBER_INVALID"), ({"targets": [{"price": "x"}]}, "NUMBER_INVALID"),
    ({"targets": [{"price": -1}]}, "NUMBER_INVALID"),
])
def test_unusable_reading_is_refused_with_a_class(patch, code):
    with pytest.raises(CandidateError) as e:
        from_reading({**GOOD, **patch})
    assert str(e.value) == code
