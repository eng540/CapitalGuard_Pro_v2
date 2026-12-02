"""A clock time in a card's "Latest Updates" lines (`17:46`) must not become a target price."""
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

CARD = """🟢 #BTCUSDT • LONG

🏁 TRADE CLOSED
Result: 💚 +0.08% | ⏱️ (0m)
Exit: 71,700.00
────────────────
🚪 Entry: 71,599.80
🛑 Stop : 71,000.00 (Risk: -0.84%)

🎯 TARGETS
✅ TP1: 71,600.00 (40%)
✅ TP2: 71,700.00 (60%)
────────────────
🕐 Latest Updates:
▪️ `17:46` Tp2 ✅
▪️ `17:46` 💰 Partial Exit
▪️ `17:46` Final Close

🔍 Open Analytics"""


def _prices(text):
    r = HistoricalParserService(ParsingService(ParsingRepository)).parse(text)
    return [str(t["price"]) for t in r.data["targets"]]


def test_clock_time_after_tp_marker_is_not_a_target():
    assert _prices(CARD) == ["71600.00", "71700.00"]


def test_normal_targets_unchanged():
    assert _prices("BTCUSDT LONG entry 71000 stop 70000 TP1: 72000 TP2: 73000 TP3: 74000") == ["72000", "73000", "74000"]
    assert _prices("BTCUSDT LONG entry 71000 stop 70000 TP 72000 73000") == ["72000", "73000"]


def _targets(text):
    r = HistoricalParserService(ParsingService(ParsingRepository)).parse(text)
    return [(str(t["price"]), t["close_percent"], t.get("pct_observed")) for t in r.data["targets"]], r.data["unbound_pct_tokens"]


def test_own_card_share_format_is_a_stated_share():
    t, unbound = _targets(CARD)
    assert t == [("71600.00", 40.0, True), ("71700.00", 60.0, True)]
    assert 40.0 not in unbound and 60.0 not in unbound


def test_card_shares_not_summing_to_100_are_not_applied():
    text = CARD.replace("(60%)", "(30%)")
    t, unbound = _targets(text)
    assert all(c == 0.0 or c == 100.0 for _, c, _ in t) and not any(o for _, _, o in t if o)
    assert 40.0 in unbound and 30.0 in unbound


def test_mixed_card_shares_are_not_applied_and_risk_percent_is_not_a_share():
    text = CARD.replace(" (60%)", "")
    t, _ = _targets(text)
    assert not any(o for _, _, o in t if o)


def test_clock_variants_are_not_targets():
    base = "BTCUSDT LONG entry 71000 stop 70000 TP1: 72000 TP2: 73000\n"
    assert _prices(base + "Tp2 17:46 Final Close") == ["72000", "73000"]
    assert _prices(base + "▪️ ١٧:٤٦ Tp2 ✅\n▪️ Tp2 ١٧:٤٦ Final") == ["72000", "73000"]
    assert _prices(base + "TP1 5:10 hit") == ["72000", "73000"]


def test_package_card_with_clock_line_keeps_shares():
    text = ("BTCUSDT LONG entry 71000 stop 70000\nTP1: 72000 \U0001F4E630%\nTP2: 73000 \U0001F4E670%\n"
            "Latest Updates:\n▪️ `17:46` Tp2 ✅\n")
    t, _ = _targets(text)
    assert t == [("72000", 30.0, True), ("73000", 70.0, True)]


def test_new_card_gain_percent_with_package_share_is_not_a_share():
    text = ("BTCUSDT LONG entry 86406.5 stop 85000\n\U0001F3AF TARGETS\n"
            "TP1: 86,900.00 (0.6%) \U0001F4E630%\nTP2: 87,000.00 (0.7%) \U0001F4E670%\n")
    t, _ = _targets(text)
    assert t == [("86900.00", 30.0, True), ("87000.00", 70.0, True)]
