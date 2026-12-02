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
