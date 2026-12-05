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


def test_prompt_asks_for_range_hold_target_and_stop_close():
    t = p.SYSTEM_PROMPT_TEXT
    assert "entry_high" in t and "hold_target" in t and "stop_close" in t


def test_new_optional_fields_survive_normalization():
    raw = json.dumps({"asset": "FETUSDT", "side": "LONG", "entry": 0.151, "entry_high": 0.193, "stop_loss": 0.144,
                      "targets": [{"price": 0.228}], "hold_target": {"low": 0.38, "high": 0.5}, "stop_close": "1d"})
    verdict, data = p._classify_llm_output(raw)
    assert verdict == "ok"
    assert data["stop_close"] == "1d"
    assert Decimal(str(data["hold_target"]["high"])) == Decimal("0.5")
    assert Decimal(str(data["entry_high"])) == Decimal("0.193")
    from schemas import ParsedDataResponse
    resp = ParsedDataResponse(asset="FETUSDT", side="LONG", entry="0.151", stop_loss="0.144", entry_high=str(data["entry_high"]),
                              targets=[{"price": "0.228", "close_percent": 100.0}], hold_target=data["hold_target"], stop_close=data["stop_close"])
    dumped = resp.model_dump() if hasattr(resp, "model_dump") else resp.dict()
    assert dumped["entry_high"] == "0.193" and dumped["stop_close"] == "1d" and dumped["hold_target"]["low"] is not None


@pytest.mark.parametrize("lit", ["1e999999999", "1e-999999999", "1e400", "1e-400", "0." + "0" * 60 + "1"])
def test_extreme_numbers_are_rejected_fast(lit):
    import time
    raw = '{"asset":"X","side":"LONG","entry":%s,"stop_loss":90,"targets":[110]}' % lit
    t0 = time.monotonic()
    verdict, _ = p._classify_llm_output(raw)
    assert time.monotonic() - t0 < 1 and verdict != "ok"


def test_ordinary_numbers_and_percent_unchanged():
    raw = '{"asset":"X","side":"LONG","entry":100.5,"stop_loss":90,"targets":[{"price":110.25,"close_percent":33.3},{"price":120,"close_percent":33.3},{"price":130,"close_percent":33.4}]}'
    verdict, data = p._classify_llm_output(raw)
    assert verdict == "ok" and Decimal(str(data["entry"])) == Decimal("100.5")
    assert [t["close_percent"] for t in data["targets"]] == [33.3, 33.3, 33.4]


def test_cg_side_accepts_string_prices_end_to_end():
    import asyncio
    from types import SimpleNamespace
    from capitalguard.application.services import historical_ai_routing as r

    async def call(_):
        return {"status": "success", "data": {"asset": "PEPEUSDT", "side": "SHORT", "entry": "0.0000036", "stop_loss": "0.0000038",
                "targets": [{"price": "0.0000035", "close_percent": 33.3}, {"price": "0.0000034", "close_percent": 33.3}, {"price": "0.00000325", "close_percent": 33.4}]}}
    loc = SimpleNamespace(data={}, parse_status="UNPARSED", parser_path="regex")
    d = asyncio.run(r.route_text_ai_first(loc, "PEPEUSDT SHORT Entry 0.0000036 SL 0.0000038", call))
    assert d.outcome == r.AI_PARSED and d.data["financial_consistency"]["is_consistent"] is True


def test_two_entries_in_one_post_are_a_range_and_prompt_says_so():
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService as S
    assert S._text_entry_range_second("Entry 1: 100\nEntry 2: 98", "100") is None
    assert "entry_high" in p.SYSTEM_PROMPT_TEXT and "Never drop a price" in p.SYSTEM_PROMPT_TEXT  # owner 50771990: two entries in one post are a range
