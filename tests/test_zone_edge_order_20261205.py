"""Owner decisions 62228736 (D27) and 63130801 (D28), 2026-12-05.

D27: a stated entry zone is ONE order at the first touched edge; the result is computed from the edge price only.
D28: no stop-timeframe regex injection; the ai-service consistency check flags and keeps the reading; unstated
percentages stay unstated (single target = 100%, never forced last-target-100)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from capitalguard.application.services.entry_zones import simulate_zones, zone_edge_order
from capitalguard.application.services.entry_zone_overlay import compute_overlay
from capitalguard.interfaces.telegram.zones_card import zones_lines


def _c(minutes, o, hi, lo, cl, start):
    return SimpleNamespace(open_time=start + timedelta(minutes=minutes), open=Decimal(str(o)), high=Decimal(str(hi)),
                           low=Decimal(str(lo)), close=Decimal(str(cl)))


T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
# SHORT zone 60300-62500, price at decision ~60305 (below mid): the lower edge fills first; all targets hit later.
SHORT_CANDLES = [
    _c(0, 60305, 60400, 60250, 60300, T0),
    _c(1, 60300, 60350, 59000, 59100, T0),
    _c(2, 59100, 59200, 56000, 56500, T0),
    _c(3, 56500, 56600, 52000, 52500, T0),
]
TARGETS4 = [{"price": "58800", "close_percent": 25, "pct_observed": True}, {"price": "57000", "close_percent": 25, "pct_observed": True},
            {"price": "55000", "close_percent": 25, "pct_observed": True}, {"price": "53000", "close_percent": 25, "pct_observed": True}]


def test_zone_is_one_order_at_first_touched_edge_short():
    out = zone_edge_order("SHORT", "60300", "62500", "64600", TARGETS4, SHORT_CANDLES, T0)
    assert out["status"] == "OK" and out["mode"] == "EDGE_ORDER"
    assert out["edge"] == str(Decimal("60300")) and out["zones_total"] == 1 and out["zones_filled"] == 1
    rows = out["zones"]
    assert len(rows) == 1 and rows[0]["state"] == "FILLED" and rows[0]["fill_price"] == str(Decimal("60300"))
    assert out["state"] == "CLOSED_TARGETS" and out["r_multiple"] is not None
    # R unit = |edge - stop| = 4300; points = 60300-53000 path weighted: 25%*(1500+3300+5300+7300) = 4350
    assert Decimal(out["pnl_points"]) == Decimal("4350.0000")


def test_zone_is_one_order_at_first_touched_edge_long():
    candles = [_c(0, 120, 121, 119, 120, T0), _c(1, 120, 120, 109, 110, T0), _c(2, 110, 130, 110, 129, T0)]
    out = zone_edge_order("LONG", "100", "110", "90", [{"price": "130", "close_percent": 100}], candles, T0)
    assert out["status"] == "OK" and out["edge"] == str(Decimal("110"))  # price above the zone: upper edge first
    assert out["zones"][0]["fill_price"] == str(Decimal("110"))


def test_gap_open_still_fills_at_the_edge_price_only():
    candles = [_c(0, 120, 121, 119, 120, T0), _c(1, 105, 106, 104, 105, T0), _c(2, 105, 130, 105, 129, T0)]
    out = zone_edge_order("LONG", "100", "110", "90", [{"price": "130", "close_percent": 100}], candles, T0)
    row = out["zones"][0]
    assert row["state"] == "FILLED" and row["kind"] == "GAP_OPEN" and row["fill_price"] == str(Decimal("110"))


def test_reference_unknown_takes_conservative_edge():
    late = T0 + timedelta(hours=1)
    candles = [_c(60, 120, 121, 119, 120, T0), _c(61, 120, 120, 108, 109, T0)]
    out = zone_edge_order("LONG", "100", "110", "90", [{"price": "130", "close_percent": 100}], candles, T0)
    assert out["edge"] == str(Decimal("110"))  # LONG with unknown approach: upper (worse) edge


def test_overlay_dispatch_and_card_lines():
    z = compute_overlay(None, asset="BTC", market="FUTURES", side="SHORT", entry="60300", entry_high="62500",
                        stop_loss="64600", targets=TARGETS4, decision_time=T0,
                        end_time=T0 + timedelta(minutes=5), now=T0 + timedelta(minutes=5),
                        candles=SHORT_CANDLES, model="EDGE_ORDER")
    assert z["mode"] == "EDGE_ORDER" and z["zones_total"] == 1
    txt = "\n".join(zones_lines(z))
    assert "المنطقة أمر واحد" in txt and "مستقلة" not in txt and "60300" in txt


def test_live_service_uses_edge_order_model():
    import inspect
    from capitalguard.application.services import historical_forwarding_service as svc
    src = inspect.getsource(svc)
    assert 'model="EDGE_ORDER"' in src and 'model="INDEPENDENT"' not in src


# --- D28: no injection, flags not voiding, percentages ---

def test_stop_close_is_never_injected_from_text():
    from capitalguard.application.services.historical_ai_first_adapter import _verified_stop_close
    # The model read nothing; the text states a frame stop: stays unread (no injection).
    assert _verified_stop_close({"stop_loss": "64600"}, "Stoploss - H1 close above $64.6k") == {}
    # The model read it and the text confirms: kept.
    assert _verified_stop_close({"stop_close": "1h"}, "Stoploss - H1 close above $64.6k") == {"stop_close": "1h"}


def test_blockers_flag_unread_frame_stop():
    from capitalguard.application.services.historical_ai_first_adapter import blockers
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    text = "Stop 64600 (4H)"
    record = {"raw_text_sha256": raw_text_sha256(text), "mode": "AI_FIRST", "outcome": "AI_PARSED", "contract": {"missing": [], "conflicting": [], "fields": {}},
              "final_reading": {"asset": "BTC", "side": "SHORT", "entry": "60300", "stop_loss": "64600",
                                "targets": [{"price": "58800"}]}}
    found = blockers(record, text)
    assert ("UNREAD", "stop_close_frame") in found


def test_ai_service_keeps_the_reading_and_stamps_flags():
    import sys
    sys.path.insert(0, "ai_service")
    from services.parsing_utils import _financial_consistency_check, normalize_targets
    data = {"side": "LONG", "entry": "100", "stop_loss": "110",
            "targets": [{"price": "120", "close_percent": 0}, {"price": "130", "close_percent": 0}]}
    flags = _financial_consistency_check(data)
    assert flags == ["GEOMETRY_LONG_STOP_NOT_BELOW_ENTRY"] and data["entry"] == Decimal("100")  # kept, not voided
    # Percentages: multi-target unstated stays unstated; a single target is 100%; never forced last-target-100.
    multi = normalize_targets([{"price": "120", "close_percent": 0}, {"price": "130", "close_percent": 0}])
    assert all(t["close_percent"] == 0.0 for t in multi)
    single = normalize_targets([{"price": "120", "close_percent": 0}])
    assert single[0]["close_percent"] == 100.0


def test_decisions_registered():
    src = open("docs/DECISIONS_REGISTER.md", encoding="utf-8").read()
    assert "D27 (62228736" in src and "D28 (63130801" in src


def test_each_phrase_counts_as_stated_split_and_leverage_range_is_shown_as_stated():
    from capitalguard.application.services.historical_ai_routing import _mark_stated_splits
    h = {"targets": [{"price": p, "close_percent": 25} for p in ("58800", "57000", "55000", "53000")]}
    out = _mark_stated_splits(h, "Targets - 58.8k - 57k - 55k - 53k (25% Each)")
    assert all(t["pct_observed"] is True for t in out["targets"])
    unstated = _mark_stated_splits(h, "Targets - 58.8k - 57k - 55k - 53k")
    assert all(t["pct_observed"] is False for t in unstated["targets"])
    from capitalguard.interfaces.telegram.leverage_text import extract_leverage
    assert extract_leverage("Lev - 10-20x (As per your Risk Management)") == "10-20x"
    assert extract_leverage("leverage 20x") == "20x"


def test_model_prompts_match_d27_d28():
    import sys
    sys.path.insert(0, "ai_service")
    from services.llm_parser import SYSTEM_PROMPT_TEXT
    from services.image_parser import SYSTEM_PROMPT_VISION
    assert "never a range" not in SYSTEM_PROMPT_TEXT and "ZONE" in SYSTEM_PROMPT_TEXT
    assert "never guesses or fills a stop timeframe" in SYSTEM_PROMPT_TEXT and "X% each" in SYSTEM_PROMPT_TEXT
    assert "Financial validation failed" not in SYSTEM_PROMPT_VISION and "must be less than" not in SYSTEM_PROMPT_VISION


def test_purge_stamp_is_unique_per_run():
    import inspect
    from capitalguard.application.services import historical_purge_service as P
    assert "%H%M%S" in inspect.getsource(P.execute)


def test_card_with_edge_order_zone_hides_entry_price_measurement():
    import inspect
    from capitalguard.interfaces.telegram import presentation_adapter as A
    src = inspect.getsource(A)
    assert 'elif replay.get("measurement"):' in src and '"EDGE_ORDER" and _ez.get("status") == "OK"' in src


def test_parse_decimal_token_accepts_exponent_form():
    import sys
    sys.path.insert(0, "ai_service")
    from decimal import Decimal
    from services.parsing_utils import parse_decimal_token as p
    assert p("3.6e-06") == Decimal("0.0000036") and p("1e-05") == Decimal("0.00001") and p("0.0000036") == Decimal("0.0000036")


def test_image_caption_reaches_every_vision_payload_and_the_stop_frame_list_is_complete():
    import sys
    sys.path.insert(0, "ai_service")
    from services import image_parser as I
    from services.llm_parser import SYSTEM_PROMPT_TEXT
    I._CAPTION.set("Stop 4H close below 1.2")
    for build in (I._build_google_vision_payload, I._build_openai_vision_payload, I._build_claude_vision_payload):
        assert "Stop 4H close below 1.2" in str(build("AAAA", "image/jpeg"))
    I._CAPTION.set("")
    assert "Caption posted" not in str(I._build_openai_vision_payload("AAAA", "image/jpeg"))
    assert '"2h"' in SYSTEM_PROMPT_TEXT and '"30m"' in SYSTEM_PROMPT_TEXT


def test_asset_spellings_of_one_symbol_are_not_a_candidate_conflict():
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService as M
    assert M.asset_base("HANAUSDT") == M.asset_base("#HANA") == M.asset_base("hana/usdt") == "HANA"
    assert M.asset_base("QTUMUSDT") != M.asset_base("TLMUSDT")


def test_equal_target_prices_are_not_a_geometry_conflict_but_wrong_side_still_is():
    from decimal import Decimal as D
    from capitalguard.application.services.historical_ai_first_adapter import _geometry_ok as g
    assert g("SHORT", D("85274.3"), D("85500"), [D("84300"), D("84300"), D("84200")])
    assert g("LONG", D(1), D("0.9"), [D("1.1"), D("1.1"), D("1.2")])
    assert not g("LONG", D(1), D("0.9"), [D("1.2"), D("1.1")]) and not g("SHORT", D(1), D("1.1"), [D("1.2")])
