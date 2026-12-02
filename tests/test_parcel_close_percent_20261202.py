"""Defect fix under the parser freeze: per-target close share written as a package emoji (📦30%) is read, not lost."""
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
    r = PARSER.parse(text)
    return [(float(t["price"]), float(t["close_percent"])) for t in r.data["targets"]]


def test_package_shares_are_read_for_the_real_message():
    assert _targets(TEXT) == [(91300.0, 30.0), (91200.0, 20.0), (91100.0, 50.0)]


def test_without_the_emoji_nothing_changes():
    plain = TEXT.replace(" 📦30%", "").replace(" 📦20%", "").replace(" 📦50%", "")
    assert [p for p, _ in _targets(plain)] == [91300.0, 91200.0, 91100.0]
    assert _targets(plain)[-1][1] == 100.0 and _targets(plain)[0][1] == 0.0


def test_explicit_at_marker_wins_and_other_lines_do_not_leak():
    t = "LONG BTCUSDT\nEntry: 100\nSL: 90\nTP1: 110@40 📦99%\nTP2: 120 📦60%\n"
    assert _targets(t) == [(110.0, 40.0), (120.0, 60.0)]


def test_out_of_range_share_is_ignored():
    t = "LONG BTCUSDT\nEntry: 100\nSL: 90\nTP1: 110 📦0%\nTP2: 120 📦250%\n"
    assert [c for _, c in _targets(t)] != [0.0, 250.0]


def test_mixed_or_non_100_sets_are_not_used_and_stay_unbound_evidence():
    mixed = TEXT.replace(" 📦20%", "")
    r = PARSER.parse(mixed)
    assert [float(t["close_percent"]) for t in r.data["targets"]] == [0.0, 0.0, 100.0]
    assert {30.0, 50.0} <= set(r.data["unbound_pct_tokens"]) and 20.0 not in r.data["unbound_pct_tokens"]
    off = TEXT.replace("📦50%", "📦40%")
    r = PARSER.parse(off)
    assert [float(t["close_percent"]) for t in r.data["targets"]] == [0.0, 0.0, 100.0]
    assert {20.0, 30.0, 40.0} <= set(r.data["unbound_pct_tokens"])
    ok = PARSER.parse(TEXT)
    assert not ({30.0, 20.0, 50.0} & set(ok.data["unbound_pct_tokens"]))


def test_the_marker_never_leaks_and_a_package_is_not_a_leverage_or_a_target():
    no_lev = "BTCUSDT SHORT\nEntry: 91500\nSL: 92000\nTP1: 91300 📦30%\nTP2: 91200 📦70%\n"
    r = PARSER.parse(no_lev)
    d = r.data
    assert [float(t["close_percent"]) for t in d["targets"]] == [30.0, 70.0] and len(d["targets"]) == 2
    assert not d.get("leverage")
    assert "PKGSHARE" not in repr(d) and "PKGSHARE" not in repr(r)
    from capitalguard.interfaces.telegram.leverage_text import extract_leverage
    assert extract_leverage(PARSER.parsing_service._normalize_text(no_lev.replace("📦", "PKGSHARE").replace("%", "PCT"))) is None


def test_ai_reading_of_the_real_message_no_longer_conflicts_with_the_local_one():
    """The production record had conflict close_percent_unbound (AI read 30/20/50, local read 0/0/100 observed)."""
    from decimal import Decimal as D
    from capitalguard.application.services import historical_ai_routing as r
    hydrated = {"asset": "BTCUSDT", "side": "SHORT", "entry": D("91500"), "stop_loss": D("92000"),
                "targets": [{"price": D("91300.0"), "close_percent": 30.0}, {"price": D("91200.0"), "close_percent": 20.0},
                            {"price": D("91100.0"), "close_percent": 50.0}]}
    local = PARSER.parse(TEXT).data
    assert r._observed_conflicts(local, hydrated) == []
    # the allocation the parser read is what the model read: the stored reading keeps the same 30/20/50
    assert [float(t["close_percent"]) for t in local["targets"]] == [30.0, 20.0, 50.0]
    # a model that disagrees is still a reviewable conflict (not silently accepted)
    hydrated["targets"][0]["close_percent"] = 40.0
    assert "close_percent" in r._observed_conflicts(local, hydrated)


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


def test_stored_signal_takes_the_local_shares_even_when_candidates_have_none():
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService as M
    cands = [{"price": "86900.00", "close_percent": 0, "index": 1}, {"price": "87000.00", "close_percent": 0, "index": 2}]
    out = M._with_local_package_shares(TEXT_141, cands)
    assert [(t["price"], t["close_percent"], t["pct_observed"]) for t in out] == [("86900.00", 30.0, True), ("87000.00", 70.0, True)]


def test_shares_not_applied_when_incomplete_or_prices_differ():
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService as M
    cands = [{"price": "86900.00", "close_percent": 0, "index": 1}, {"price": "87000.00", "close_percent": 0, "index": 2}]
    assert M._with_local_package_shares(TEXT_141.replace(" 📦70%", ""), cands) == cands
    other = [{"price": "86900.00", "close_percent": 0, "index": 1}, {"price": "88000.00", "close_percent": 0, "index": 2}]
    assert M._with_local_package_shares(TEXT_141, other) == other
    assert M._with_local_package_shares("", cands) == cands


def test_shares_skipped_when_prices_repeat_and_failures_log_only_the_type(caplog):
    import logging
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService as M
    dup_text = TEXT_141.replace("87,000.00 (0.7%)", "86,900.00 (0.7%)")
    dup = [{"price": "86900.00", "close_percent": 0, "index": 1}, {"price": "86900.00", "close_percent": 0, "index": 2}]
    assert M._with_local_package_shares(dup_text, dup) == dup
    bad = [{"price": "not-a-number", "close_percent": 0, "index": 1}]
    with caplog.at_level(logging.WARNING):
        assert M._with_local_package_shares(TEXT_141, bad) == bad
    assert "error_type=" in caplog.text and "not-a-number" not in caplog.text
