"""Side contract unified across _classify_llm_output and _hydrate (3.4
reviewer reservation): a genuinely missing direction stays in the
denominator as direction_missing; a genuine conflict (exact direction
tokens for both sides) is named direction_conflicting in both paths; a
malformed side ([], ["LONG", "SHORT"], "BUYER SELLER", separator-only
"/"/"---", any non-string or non-alias token) is rejected in both paths,
never saved as missing; only null/empty/whitespace-only is missing.
The ai-service response serializer obeys the same contract so a conflict
can never be serialized as missing downstream.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from main import _serialize_data_for_response  # noqa: E402
from services.llm_parser import _classify_llm_output  # noqa: E402

from capitalguard.application.services.historical_ai_routing import _hydrate  # noqa: E402


def _classify(side_marker, **extra):
    data = {"asset": "BTCUSDT", "entry": 100, "stop_loss": 90,
            "targets": [110], "message_kind": "SIGNAL", **extra}
    if side_marker is not _ABSENT:
        data["side"] = side_marker
    return _classify_llm_output(json.dumps(data))


def _hydrate_side(side_marker, **extra):
    data = {"asset": "BTCUSDT", "entry": "100", "stop_loss": "90",
            "targets": [{"price": "110"}], **extra}
    if side_marker is not _ABSENT:
        data["side"] = side_marker
    return _hydrate(data)


def _serialize(side_marker, **extra):
    data = {"asset": "BTCUSDT", "entry": "100", "stop_loss": "90",
            "targets": [{"price": "110"}], **extra}
    if side_marker is not _ABSENT:
        data["side"] = side_marker
    return _serialize_data_for_response(data)


class _Absent:
    pass


_ABSENT = _Absent()

MALFORMED = [[], ["LONG", "SHORT"], "BUYER SELLER", {}, False, 0,
             "NEUTRAL", "LONGX SHORT", "LONG LONG", "BUY LONG"]
MISSING = [None, "", "   ", _ABSENT]
CONFLICT = ["LONG SHORT", "BUY/SELL", "شراء بيع", "long, short"]
VALID = [("LONG", "LONG"), ("buy", "LONG"), ("شراء", "LONG"),
         ("SHORT", "SHORT"), ("sell", "SHORT"), ("بيع", "SHORT")]


@pytest.mark.parametrize("side", MALFORMED)
def test_malformed_side_rejected_in_both_paths_never_missing(side):
    verdict, data = _classify(side)
    assert verdict == "malformed" and data is None
    assert _hydrate_side(side) is None
    with pytest.raises(ValueError):
        _serialize(side)


@pytest.mark.parametrize("side", ["/", "---", " / ", "-_-", ",;|+:"])
def test_separator_only_side_is_malformed_not_missing(side):
    # Non-whitespace content with no approved alias token is stated but
    # unusable -- malformed in classify, hydrate and the serializer,
    # never direction_missing. Only null/empty/whitespace-only is missing
    # (covered by test_missing_side_kept_named_missing_in_both_paths).
    verdict, data = _classify(side)
    assert verdict == "malformed" and data is None
    assert _hydrate_side(side) is None
    with pytest.raises(ValueError):
        _serialize(side)


@pytest.mark.parametrize("side", MISSING)
def test_missing_side_kept_named_missing_in_both_paths(side):
    verdict, data = _classify(side)
    assert verdict == "ok"
    assert data["side"] is None and data["side_conflict"] is False
    assert "direction_missing" in data["partial_reasons"]
    assert "direction_conflicting" not in data["partial_reasons"]

    out = _hydrate_side(side)
    assert out is not None and out["side"] is None
    assert "direction_missing" in out["partial_reasons"]
    assert "direction_conflicting" not in out["partial_reasons"]
    assert not out.get("side_conflict")

    payload = _serialize(side)
    assert payload["side"] is None and payload["side_conflict"] is False
    assert "direction_missing" in payload["partial_reasons"]


@pytest.mark.parametrize("side", CONFLICT)
def test_conflicting_side_named_conflicting_in_both_paths(side):
    verdict, data = _classify(side)
    assert verdict == "ok"
    assert data["side"] is None and data["side_conflict"] is True
    assert "direction_conflicting" in data["partial_reasons"]
    assert "direction_missing" not in data["partial_reasons"]

    out = _hydrate_side(side)  # direct, no side_conflict flag supplied
    assert out is not None and out["side"] is None
    assert out["side_conflict"] is True
    assert "direction_conflicting" in out["partial_reasons"]
    assert "direction_missing" not in out["partial_reasons"]

    payload = _serialize(side)
    assert payload["side"] is None and payload["side_conflict"] is True
    assert "direction_conflicting" in payload["partial_reasons"]
    assert "direction_missing" not in payload["partial_reasons"]


@pytest.mark.parametrize("side,canonical", VALID)
def test_valid_side_canonical_in_both_paths(side, canonical):
    verdict, data = _classify(side)
    assert verdict == "ok" and data["side"] == canonical
    assert data["side_conflict"] is False
    assert not [r for r in data["partial_reasons"] if r.startswith("direction_")]

    out = _hydrate_side(side)
    assert out is not None and out["side"] == canonical
    assert not [r for r in out.get("partial_reasons", []) if r.startswith("direction_")]

    assert _serialize(side)["side"] == canonical


def test_serialized_conflict_flag_with_missing_side_named_in_both_paths():
    # The ai-service serialized form of a conflict: side null + flag true.
    verdict, data = _classify(None, side_conflict=True)
    assert verdict == "ok" and data["side"] is None
    assert data["side_conflict"] is True
    assert "direction_conflicting" in data["partial_reasons"]

    out = _hydrate_side(None, side_conflict=True)
    assert out is not None and out["side"] is None and out["side_conflict"] is True
    assert "direction_conflicting" in out["partial_reasons"]
    assert "direction_missing" not in out["partial_reasons"]


@pytest.mark.parametrize("side,extra", [
    ("LONG", {"side_conflict": True}),       # stated direction + conflict flag
    ("BUYER SELLER", {"side_conflict": True}),  # flag never launders malformed
    (["LONG", "SHORT"], {"side_conflict": True}),
    (None, {"side_conflict": "yes"}),        # flag must be a real bool
    ("LONG", {"side_conflict": 1}),
])
def test_contradictory_or_non_bool_conflict_flag_rejected_in_both_paths(side, extra):
    verdict, data = _classify(side, **extra)
    assert verdict == "malformed" and data is None
    assert _hydrate_side(side, **extra) is None
    with pytest.raises(ValueError):
        _serialize(side, **extra)


@pytest.mark.parametrize("side", [None, "LONG SHORT", "LONG"])
def test_classify_serialize_hydrate_chain_preserves_side_verdict(side):
    verdict, data = _classify(side)
    assert verdict == "ok"
    payload = _serialize_data_for_response(data)
    out = _hydrate(payload)
    assert out is not None
    assert out["side"] == data["side"] == payload["side"]
    assert bool(out.get("side_conflict")) == data["side_conflict"] == payload["side_conflict"]
    direction = [r for r in out.get("partial_reasons", []) if r.startswith("direction_")]
    assert direction == [r for r in data["partial_reasons"] if r.startswith("direction_")]
