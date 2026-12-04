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
