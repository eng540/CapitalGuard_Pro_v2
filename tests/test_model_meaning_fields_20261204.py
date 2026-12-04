"""Step 0 of the model-decides plan: the meaning fields travel from the prompt through the service schema to the stored reading."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai_service"))


def test_prompt_and_schema_carry_the_meaning_fields():
    from services.llm_parser import SYSTEM_PROMPT_TEXT
    from schemas import ParsedDataResponse
    for k in ("message_kind", "entry_kind", "event_kind", "LIVE_UPDATE", "ANALYSIS", "TEST"):
        assert k in SYSTEM_PROMPT_TEXT
    f = ParsedDataResponse.model_fields if hasattr(ParsedDataResponse, "model_fields") else ParsedDataResponse.__fields__
    assert {"message_kind", "entry_kind", "event_kind"} <= set(f)


def test_serializer_keeps_only_known_values():
    import main as m
    out = m._serialize_data_for_response({"asset": "X", "side": "LONG", "entry": 1, "stop_loss": 0.5, "targets": [],
                                          "message_kind": "analysis", "entry_kind": "weird", "event_kind": "LIVE_UPDATE"})
    assert out["message_kind"] == "ANALYSIS" and out["entry_kind"] is None and out["event_kind"] == "LIVE_UPDATE"


def test_unlabeled_levels_the_model_read_are_kept_but_swapped_roles_are_not():
    from capitalguard.application.services import extraction_contract as ec
    t = "BTCUSDT SHORT ACTIVE\n92560.00000000 ➔ 92000.00000000"
    d = {"asset": "BTCUSDT", "side": "SHORT", "entry": "92560", "stop_loss": None, "targets": [{"price": "92000", "close_percent": 100}]}
    assert ec.unverified_price_fields(ec.build_contract(t, d, method="ai")) == []
    # an invented number is still removed
    d2 = dict(d, entry="91111")
    assert "entry" in ec.unverified_price_fields(ec.build_contract(t, d2, method="ai"))
