"""Stage 8 evidence marking: a clock time (`17:46`) must not become a
target token, and bracket shares stay unbound evidence (AI alone reads)."""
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
    r = HistoricalParserService(ParsingService(ParsingRepository)).evidence(text)
    return [tok.split("@")[0].replace(",", "") for tok in r.data["target_tokens"]]


def test_clock_time_after_tp_marker_is_not_a_target():
    assert _prices(CARD) == ["71600.00", "71700.00"]


def test_normal_targets_unchanged():
    assert _prices("BTCUSDT LONG entry 71000 stop 70000 TP1: 72000 TP2: 73000 TP3: 74000") == ["72000", "73000", "74000"]
    assert _prices("BTCUSDT LONG entry 71000 stop 70000 TP 72000 73000") == ["72000", "73000"]


def _targets(text):
    # Evidence tokens only: "price@share" when a complete package-share set
    # is marked; a bare token means no share was bound locally.
    r = HistoricalParserService(ParsingService(ParsingRepository)).evidence(text)
    out = []
    for tok in r.data["target_tokens"]:
        price, _, share = tok.partition("@")
        out.append((price.replace(",", ""), float(share) if share else None, bool(share)))
    return out, r.data["unbound_pct_tokens"]


def test_own_card_bracket_shares_stay_unbound_evidence():
    t, unbound = _targets(CARD)
    assert t == [("71600.00", None, False), ("71700.00", None, False)]
    assert 40.0 in unbound and 60.0 in unbound


def test_card_shares_not_summing_to_100_are_not_applied():
    text = CARD.replace("(60%)", "(30%)")
    t, unbound = _targets(text)
    assert all(c is None for _, c, _ in t) and not any(o for _, _, o in t if o)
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


def test_leveraged_roi_brackets_are_not_shares():
    # entry 100, 10x: gains 1/2/3/4% x10 = 10/20/30/40 (sum 100), a model of ROI printed in brackets
    text = "BTCUSDT LONG 10x entry 100 stop 90\nTP1: 101 (10%)\nTP2: 102 (20%)\nTP3: 103 (30%)\nTP4: 104 (40%)\n"
    t, unbound = _targets(text)
    assert not any(o for _, _, o in t if o)
    assert 10.0 in unbound


def test_gain_brackets_without_leverage_are_not_shares():
    text = "BTCUSDT LONG entry 86406.5 stop 85000\nTP1: 86,900.00 (0.6%)\nTP2: 87,000.00 (0.7%)\n"
    t, _ = _targets(text)
    assert not any(o for _, _, o in t if o)


def test_real_card_bracket_shares_are_never_applied_locally():
    t, unbound = _targets(CARD)
    assert t == [("71600.00", None, False), ("71700.00", None, False)]
    assert {40.0, 60.0} <= set(unbound)
