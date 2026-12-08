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


# --- v1 additions (Waffar, before the contract freezes) ---
@pytest.mark.parametrize("raw", ["Margin", "perp-dex", "OTC"])
def test_a_stated_but_unknown_market_is_refused_not_assumed(raw):
    with pytest.raises(CandidateError) as e:
        from_reading({**GOOD, "market": raw})
    assert str(e.value) == "MARKET_UNKNOWN"


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_a_missing_market_is_assumed_futures(raw):
    c = from_reading({**GOOD, "market": raw})
    assert (c.market, c.market_assumed) == ("Futures", True)


@pytest.mark.parametrize("pct", [float("nan"), float("inf"), -1, 100.5, "x"])
def test_close_percent_must_be_finite_and_in_range(pct):
    with pytest.raises(CandidateError) as e:
        from_reading({**GOOD, "targets": [{"price": 110, "close_percent": pct}]})
    assert str(e.value) == "CLOSE_PERCENT_INVALID"


@pytest.mark.parametrize("pct", [0, 0.0, None, 100, 33.3])
def test_close_percent_edges_are_accepted(pct):
    assert from_reading({**GOOD, "targets": [{"price": 110, "close_percent": pct}]}).targets[0].close_percent == float(pct or 0)


def test_source_identity_is_channel_plus_message_id_and_a_text_fingerprint():
    a = from_reading(GOOD, channel_info={"id": -1, "title": "Old title"}, source_message_id=77, source_text="BTC  LONG\nentry 100")
    b = from_reading(GOOD, channel_info={"id": -1, "title": "Renamed"}, source_message_id=77, source_text="BTC LONG entry 100")
    assert (a.channel_id, a.source_message_id) == (b.channel_id, b.source_message_id) == (-1, 77)
    assert a.source_text_sha256 == b.source_text_sha256 and len(a.source_text_sha256) == 64   # whitespace-insensitive
    assert from_reading(GOOD, source_text="other").source_text_sha256 != a.source_text_sha256
    none = from_reading(GOOD)
    assert none.source_message_id is None and none.source_text_sha256 is None


@pytest.mark.parametrize("bad", [0, -5, True, "7", 1.5])
def test_source_message_id_must_be_a_positive_int(bad):
    with pytest.raises(CandidateError) as e:
        from_reading(GOOD, source_message_id=bad)
    assert str(e.value) == "SOURCE_MESSAGE_INVALID"


def test_entry_kind_and_range():
    assert from_reading(GOOD).entry_kind == "LIMIT" and from_reading(GOOD).entry_high is None
    c = from_reading({**GOOD, "entry_kind": "zone", "entry_high": Decimal("105")})
    assert (c.entry_kind, c.entry, c.entry_high) == ("ZONE", Decimal("100"), Decimal("105"))
    assert from_reading({**GOOD, "entry_kind": "ladder"}).entry_kind == "LADDER"
    assert from_reading({**GOOD, "entry_kind": "weird"}).entry_kind == "LIMIT"
    assert from_reading({**GOOD, "entry_high": Decimal("100")}).entry_high is None   # same as entry: no range
    with pytest.raises(CandidateError):
        from_reading({**GOOD, "entry_high": -1})


@pytest.mark.parametrize("kind", ["MARKET", "ZONE", "market"])
def test_pending_market_or_zone_entry_is_refused_with_its_own_class(kind):
    with pytest.raises(CandidateError) as e:
        from_reading({**GOOD, "entry": None, "entry_kind": kind})
    assert str(e.value) == "ENTRY_PENDING"


@pytest.mark.parametrize("kind", ["LIMIT", "LADDER", None])
def test_a_missing_entry_on_other_kinds_is_a_number_error(kind):
    with pytest.raises(CandidateError) as e:
        from_reading({**GOOD, "entry": None, "entry_kind": kind})
    assert str(e.value) == "NUMBER_INVALID"
