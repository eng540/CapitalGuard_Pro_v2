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


# ---- role binding (reviewer item 2) ----
def test_number_under_the_wrong_role_is_not_extracted():
    text = "BTCUSDT LONG entry 64000 stop 63000 tp1 65000 tp2 66000"
    # the model calls the TP1 price "entry": the number is in the text but under the target marker
    c = ec.build_contract(text, {"asset": "BTCUSDT", "side": "LONG", "entry": "65000", "stop_loss": "63000",
                                 "targets": [{"price": "66000", "close_percent": 100}]}, method="ai")
    assert c["fields"]["entry"]["status"] == "INFERRED"
    assert c["fields"]["stop_loss"]["status"] == "EXTRACTED"
    assert c["fields"]["targets"][0]["price"]["status"] == "EXTRACTED"


def test_list_of_targets_after_one_marker_and_arabic_markers():
    c = ec.build_contract("ETHUSDT long entry 2450 sl 2380 targets 2520 2600 2700", {"asset": "ETHUSDT", "side": "LONG",
        "entry": "2450", "stop_loss": "2380", "targets": [{"price": p, "close_percent": 1} for p in ("2520", "2600", "2700")]}, method="ai")
    assert ec.unverified_price_fields(c) == []
    ar = ec.build_contract("شراء BTCUSDT دخول 64200 وقف 63000 هدف 65000", {"asset": "BTCUSDT", "side": "LONG", "entry": "64200",
        "stop_loss": "63000", "targets": [{"price": "65000", "close_percent": 100}]}, method="ai")
    assert ec.unverified_price_fields(ar) == []


def test_local_parser_agreement_binds_a_number_without_marker():
    text = "BTCUSDT long 64200 63000 65000"
    data = {"asset": "BTCUSDT", "side": "LONG", "entry": "64200", "stop_loss": "63000", "targets": [{"price": "65000", "close_percent": 100}]}
    # no role word near any number: the model's reading stands as long as each number is literally in the post
    assert ec.unverified_price_fields(ec.build_contract(text, data, method="ai")) == []
    local = {"entry": "64200", "stop_loss": "63000", "targets": [{"price": "65000"}]}
    assert ec.unverified_price_fields(ec.build_contract(text, data, method="ai", local_data=local)) == []


def test_asset_and_side_need_word_boundaries():
    c = ec.build_contract("SHORTLIST of ETHUSDTX ideas", {"asset": "ETHUSDT", "side": "SHORT", "entry": None, "stop_loss": None, "targets": []}, method="ai")
    assert c["fields"]["asset"]["status"] == "INFERRED" and c["fields"]["side"]["status"] == "INFERRED"
    c2 = ec.build_contract("ETHUSDT short now", {"asset": "ETHUSDT", "side": "SHORT", "entry": None, "stop_loss": None, "targets": []}, method="ai")
    assert c2["fields"]["asset"]["status"] == "EXTRACTED" and c2["fields"]["side"]["status"] == "EXTRACTED"


# ---- gate before staging (reviewer item 1) ----
def test_gate_downgrades_consistent_ai_reading_with_a_price_not_in_source():
    from capitalguard.application.services import historical_ai_routing as rt
    local = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="local")
    text = "ETHUSDT long entry 2450 stop 2380 tp 2520"
    data = {"asset": "ETHUSDT", "side": "LONG", "entry": "2450", "stop_loss": "2300",
            "targets": [{"price": "2520", "close_percent": 100.0}]}  # stop 2300 is not in the source
    d = rt.RoutingDecision(rt.AI_PARSED, True, "PARSED", "ai_service", data)
    g, contract = sh.gate_ai_decision(d, text, local)
    assert g.outcome == "AI_UNVERIFIED" and g.parse_status == "PARTIAL" and g.stage is True
    # Flag-only gate (owner 59996907): the model's values stay in the record; the conflicts name what is unverified.
    assert g.data["stop_loss"] == "2300" and g.data["entry"] == "2450" and "stop_loss" in g.conflicts
    rec = sh.live_record(g, text, local, None, contract)
    assert rec["needs_review"] is True and rec["gate"] == {"applied": True, "unverified": ["stop_loss"]}
    assert rec["contract"]["fields"]["stop_loss"]["status"] == "INFERRED"


def test_gate_passes_a_fully_bound_ai_reading_and_ignores_non_ai_outcomes():
    from capitalguard.application.services import historical_ai_routing as rt
    local = SimpleNamespace(parse_status="UNPARSED", data={}, parser_path="local")
    text = "ETHUSDT long entry 2450 stop 2380 tp 2520"
    data = {"asset": "ETHUSDT", "side": "LONG", "entry": "2450", "stop_loss": "2380", "targets": [{"price": "2520", "close_percent": 100.0}]}
    d = rt.RoutingDecision(rt.AI_PARSED, True, "PARSED", "ai_service", data)
    assert sh.gate_ai_decision(d, text, local)[0] is d
    pf = rt.RoutingDecision("PROVIDER_FAILURE", True, "PARTIAL", "local", data, "AI_DEADLINE")
    assert sh.gate_ai_decision(pf, text, local)[0] is pf


def test_an_unwritten_side_is_verified_by_the_plan_geometry_not_flagged():
    # Waffar 161/166: "enter X, stop below, targets above" with no LONG word is a fact of the text, never a mismatch.
    from capitalguard.application.services.extraction_contract import build_contract, EXTRACTED, INFERRED
    text = "العملة:CKB/USTD\nالدخول:0.017250\nالهدف:0.019369\nالهدف:0.020090\nوقف الخسارة:0.016300"
    data = {"asset": "CKBUSDT", "side": "LONG", "entry": "0.01725", "stop_loss": "0.0163",
            "targets": [{"price": "0.019369"}, {"price": "0.02009"}]}
    c = build_contract(text, data, method="ai")
    assert c["fields"]["side"]["status"] == EXTRACTED and c["fields"]["side"]["source"]["basis"] == "plan_geometry"
    assert "side" not in c["inferred"]
    # a geometry that contradicts the claimed side never certifies it
    bad = dict(data, side="SHORT")
    c2 = build_contract(text, bad, method="ai")
    assert c2["fields"]["side"]["status"] == INFERRED
    # and a price not in the text can never certify the side either
    bad2 = dict(data, stop_loss="0.015")
    c3 = build_contract(text, bad2, method="ai")
    assert c3["fields"]["side"]["status"] == INFERRED
