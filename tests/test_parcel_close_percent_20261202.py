"""Stage 8: package-emoji shares (📦30%) are marked as evidence tokens
only when the complete set sums to 100; otherwise they stay unbound.
No local reading is produced (AI alone interprets)."""
from capitalguard.application.services.historical_parser_service import HistoricalParserService
from capitalguard.application.services.parsing_service import ParsingService
from capitalguard.infrastructure.db.repository import ParsingRepository

PARSER = HistoricalParserService(ParsingService(ParsingRepository))

TEXT = """📉 #BTCUSDT
🔴 SHORT • 20x

🏆 TRADE CLOSED
Final Price: 91100.0
Result: 💚 +0.44%
⏱️ 3h 12m
──────────────
🚪 Entry: 91500.00000000
🛑 Stop Loss: 92000.00000000 (0.55% Risk)
────────────────
🎯 Targets:
✅ TP1: 91300.0 (+0.2%) 📦30%
✅ TP2: 91200.0 (+0.3%) 📦20%
✅ TP3: 91100.0 (+0.4%) 📦50%
──────────────
🕐 Recent Activity:
▸ `21:12` 🎯 Target Hit
"""


def _targets(text):
    r = PARSER.evidence(text)
    out = []
    for tok in r.data["target_tokens"]:
        price, _, share = tok.partition("@")
        out.append((float(price.replace(",", "")), float(share) if share else None))
    return out


def test_package_shares_are_read_for_the_real_message():
    assert _targets(TEXT) == [(91300.0, 30.0), (91200.0, 20.0), (91100.0, 50.0)]


def test_without_the_emoji_nothing_changes():
    plain = TEXT.replace(" 📦30%", "").replace(" 📦20%", "").replace(" 📦50%", "")
    assert [p for p, _ in _targets(plain)] == [91300.0, 91200.0, 91100.0]
    assert [c for _, c in _targets(plain)] == [None, None, None]  # no share invented locally


def test_explicit_at_marker_wins_and_other_lines_do_not_leak():
    t = "LONG BTCUSDT\nEntry: 100\nSL: 90\nTP1: 110@40 📦99%\nTP2: 120 📦60%\n"
    # explicit @40 is marked; the lone 📦60% set is incomplete, so it
    # stays unbound evidence instead of being bound locally
    assert _targets(t) == [(110.0, 40.0), (120.0, None)]
    assert {99.0, 60.0} <= set(PARSER.evidence(t).data["unbound_pct_tokens"])


def test_out_of_range_share_is_ignored():
    t = "LONG BTCUSDT\nEntry: 100\nSL: 90\nTP1: 110 📦0%\nTP2: 120 📦250%\n"
    assert [c for _, c in _targets(t)] == [None, None]
    assert {0.0, 250.0} <= set(PARSER.evidence(t).data["unbound_pct_tokens"])


def test_mixed_or_non_100_sets_are_not_used_and_stay_unbound_evidence():
    mixed = TEXT.replace(" 📦20%", "")
    r = PARSER.evidence(mixed)
    assert r.data["target_tokens"] == ["91300.0", "91200.0", "91100.0"]
    assert {30.0, 50.0} <= set(r.data["unbound_pct_tokens"]) and 20.0 not in r.data["unbound_pct_tokens"]
    off = TEXT.replace("📦50%", "📦40%")
    r = PARSER.evidence(off)
    assert r.data["target_tokens"] == ["91300.0", "91200.0", "91100.0"]
    assert {20.0, 30.0, 40.0} <= set(r.data["unbound_pct_tokens"])
    ok = PARSER.evidence(TEXT)
    assert not ({30.0, 20.0, 50.0} & set(ok.data["unbound_pct_tokens"]))


def test_the_marker_never_leaks_and_a_package_is_not_a_leverage_or_a_target():
    no_lev = "BTCUSDT SHORT\nEntry: 91500\nSL: 92000\nTP1: 91300 📦30%\nTP2: 91200 📦70%\n"
    r = PARSER.evidence(no_lev)
    d = r.data
    assert d["target_tokens"] == ["91300@30", "91200@70"]
    assert d.get("stated_leverage") is None
    assert "PKGSHARE" not in repr(d) and "PKGSHARE" not in repr(r)
    from capitalguard.interfaces.telegram.leverage_text import extract_leverage
    assert extract_leverage(PARSER.parsing_service._normalize_text(no_lev.replace("📦", "PKGSHARE").replace("%", "PCT"))) is None


def test_package_shares_are_marked_as_evidence_for_the_ai_reading():
    """AI read 30/20/50; local evidence marks the same allocation as
    tokens to check the reading against, without producing a reading."""
    ev = PARSER.evidence(TEXT)
    assert ev.parse_status == "UNPARSED" and "targets" not in ev.data
    assert ev.data["target_tokens"] == ["91300.0@30", "91200.0@20", "91100.0@50"]


# Receipt 141 / signal 51 (prod, 2026-12-02 12:14): the stored signal had close_percent 0/0 because the regex candidates do not read 📦.
TEXT_141 = """📈 #BTCUSDT • 87,259.30
🟢 LONG • 20x

🏁 TRADE CLOSED
Net Result: 💚 +0.65%
⏱️  (2h)
Last Price: 87,000.00
────────────────
🚪 Entry : 86,406.50
🛑 Stop  : 85,000.00 (1.63% Risk)
────────────────
🎯 TARGETS
✅ TP1: 86,900.00 (0.6%) 📦30%
✅ TP2: 87,000.00 (0.7%) 📦70%
────────────────
🕐 Activity:
▸ `01:07` 🎯 Target Hit
"""


def test_no_share_is_taken_from_the_local_reader_any_more():
    # Owner 50594998: the rules reader is stopped, so the package shares are never read locally.
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService as M
    cands = [{"price": "86900.00", "close_percent": 0, "index": 1}, {"price": "87000.00", "close_percent": 0, "index": 2}]
    assert M._with_local_package_shares(TEXT_141, cands) == cands
    assert M._with_local_package_shares("", cands) == cands
