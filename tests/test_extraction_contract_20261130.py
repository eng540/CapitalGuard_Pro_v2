import asyncio
from types import SimpleNamespace

from capitalguard.application.services import extraction_contract as ec
from capitalguard.application.services import historical_ai_shadow as sh

TEXT = "ETHUSDT LONG entry 2,450 SL 2380 TP1 2520 (50%) TP2 2600"
DATA = {"asset": "ETHUSDT", "side": "LONG", "entry": "2450", "stop_loss": "2380",
        "targets": [{"price": "2520", "close_percent": 50.0}, {"price": "2600", "close_percent": 50.0}]}


def test_values_found_in_text_are_extracted_with_spans():
    c = ec.build_contract(TEXT, DATA, method="ai", allocation_provenance=["SOURCE_BARE_TOKEN", "SOURCE_REMAINDER"])
    f = c["fields"]
    assert f["entry"]["status"] == "EXTRACTED" and TEXT[slice(*f["entry"]["source"]["span"])] == "2,450"
    assert f["stop_loss"]["status"] == "EXTRACTED"
    assert f["targets"][0]["price"]["status"] == "EXTRACTED"
    assert f["targets"][0]["close_percent"]["status"] == "EXTRACTED"
    assert f["targets"][1]["close_percent"]["status"] == "INFERRED"  # remainder is derived, not read
    assert ec.validate_contract(c) == []


def test_value_not_in_source_is_inferred_not_trusted():
    bad = dict(DATA, stop_loss="2300")  # model invented a stop
    c = ec.build_contract(TEXT, bad, method="ai")
    assert c["fields"]["stop_loss"]["status"] == "INFERRED" and "stop_loss" in c["inferred"]
    assert c["fields"]["stop_loss"]["source"] is None


def test_missing_and_conflicting():
    c = ec.build_contract("ETHUSDT long", {"asset": "ETHUSDT", "side": "LONG", "entry": None, "stop_loss": None, "targets": []},
                          method="local_parser", conflicts=("side",))
    assert c["fields"]["entry"]["status"] == "MISSING" and set(c["missing"]) >= {"entry", "stop_loss", "targets"}
    assert c["fields"]["side"]["status"] == "CONFLICTING" and "side" in c["conflicting"]


def test_same_number_is_not_reused_for_two_fields():
    c = ec.build_contract("entry 100 stop 90", {"asset": "X", "side": "LONG", "entry": "100", "stop_loss": "100", "targets": []}, method="ai")
    assert c["fields"]["entry"]["status"] == "EXTRACTED" and c["fields"]["stop_loss"]["status"] == "INFERRED"


def test_arabic_digits_and_words():
    t = "شراء BTCUSDT دخول ٦٤٢٠٠ وقف ٦٣٠٠٠ هدف ٦٥٠٠٠"
    c = ec.build_contract(t, {"asset": "BTCUSDT", "side": "LONG", "entry": "64200", "stop_loss": "63000",
                              "targets": [{"price": "65000", "close_percent": 100.0}]}, method="ai")
    assert c["fields"]["side"]["status"] == "EXTRACTED" and c["fields"]["entry"]["status"] == "EXTRACTED"


def test_validator_rejects_claims_without_source():
    c = ec.build_contract(TEXT, DATA, method="ai")
    c["fields"]["entry"]["source"] = None
    assert "entry:extracted_without_source" in ec.validate_contract(c)
    c["fields"]["entry"]["status"] = "BOGUS"
    assert "entry:bad_status" in ec.validate_contract(c)
    assert ec.validate_contract({"version": "x"}) == ["bad_version"]


def test_contract_holds_no_message_text():
    c = ec.build_contract(TEXT, DATA, method="ai", sha256="abc")
    assert "TP1" not in repr(c) and c["source_sha256"] == "abc"


def test_shadow_record_includes_contract():
    local = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="local")
    reply = {"status": "success", "model_info": {"model": "m1"}, "data": {"asset": "ETHUSDT", "side": "LONG", "entry": "2450",
             "stop_loss": "2380", "targets": [{"price": "2520", "close_percent": 50.0}, {"price": "2600", "close_percent": 50.0}]}}

    async def call(t):
        return reply
    rec = asyncio.run(sh.run_shadow(local, TEXT, call, retry_delays=()))
    assert rec["contract"]["method"] == "ai" and rec["contract"]["model_info"] == {"model": "m1"}
    assert rec["contract"]["fields"]["entry"]["status"] == "EXTRACTED"
