"""order_type is never invented by the ai-service: no default LIMIT (measured: 30 of 30 true signals carried an
order_type nobody stated). It stays None unless the source states it."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_service"))

from main import _serialize_data_for_response  # noqa: E402
from schemas import ParsedDataResponse  # noqa: E402

BASE = {"asset": "BTCUSDT", "side": "LONG", "entry": "60000", "stop_loss": "59000",
        "targets": [{"price": "61000", "close_percent": 100.0}]}


def test_unstated_order_type_is_none_in_payload_and_response_model():
    payload = _serialize_data_for_response(dict(BASE))
    assert payload["order_type"] is None
    assert ParsedDataResponse(**payload).order_type is None


def test_response_model_default_is_none_when_field_absent():
    assert ParsedDataResponse(asset="BTCUSDT", side="LONG", entry="1", stop_loss="0.5", targets=[]).order_type is None


def test_stated_order_type_is_kept():
    payload = _serialize_data_for_response({**BASE, "order_type": "MARKET"})
    assert payload["order_type"] == "MARKET"


def test_image_parser_does_not_default_order_type():
    src = (Path(__file__).resolve().parents[1] / "ai_service" / "services" / "image_parser.py").read_text()
    assert '"order_type", parsed_object.get("order_type", "LIMIT")' not in src
    assert 'setdefault("order_type", None)' in src
