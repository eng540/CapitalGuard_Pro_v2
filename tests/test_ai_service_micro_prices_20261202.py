import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))
from services import llm_parser as p  # noqa: E402


def _raw(side, entry, stop, targets):
    return json.dumps({"asset": "X", "side": side, "entry": entry, "stop_loss": stop, "targets": [{"price": t} for t in targets]})


@pytest.mark.parametrize("entry,stop,targets", [
    (0.0000036, 0.0000038, [0.0000035, 0.0000034, 0.00000325]),     # PEPE, JSON numbers (float repr is 3.6e-06)
    (0.00001234, 0.00001300, [0.00001100, 0.00001000]),              # SHIB-like
    (0.0000000081, 0.0000000090, [0.0000000070, 0.0000000060]),      # tiny
    ("0.00000360", "0.00000380", ["0.00000350", "0.00000340"]),      # strings
])
def test_micro_priced_short_reads_as_a_signal(entry, stop, targets):
    verdict, data = p._classify_llm_output(_raw("SHORT", entry, stop, targets))
    assert verdict == "ok" and data["asset"] == "X"
    assert Decimal(str(data["entry"])) == Decimal(str(entry))
    assert all(isinstance(v, (str, Decimal)) for v in (data["entry"], data["stop_loss"]))


def test_ordinary_prices_unchanged():
    verdict, data = p._classify_llm_output(_raw("LONG", 100.5, 90, [110, 120.25]))
    assert verdict == "ok" and Decimal(str(data["entry"])) == Decimal("100.5")
