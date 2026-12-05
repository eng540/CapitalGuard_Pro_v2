"""Owner 63130801 (flag-only): a price the system's text check cannot locate is named and simulated provisionally, never a
blocked "no final reading". Cases: receipts 604 (BTC 7838, shared-k range) and 594 (XRP 7809, conditional targets)."""
import asyncio

from capitalguard.application.services import historical_ai_first_adapter as adapter
from tests.test_acceptance_ai_reading_20261202 import Seq, _reply, _record_for

BTC = ("#BTC H4\n\nThis morning BTC swept the Nov 29-30 lows (58.0-58.3k), bottomed at 57.9k.\n\n"
       "📍 Long zone: 59.8–60.3k (4H FVG), best 58.6–59.2k (OTE)\n\n🎯 61.5k → 62.2k → 63–64.5k\n\n"
       "🟢 Daily close above 62.2k = trend shift\n\nInvalidation - H4 close below 57.9k\n\n@cryptosignals")
XRP = ("#XRP H4\n\nPlan: retrace into the 4H FVG $0.914–0.933.\n\n🎯 $0.99–1.01, then $1.026\n\n"
       "🟢 4H close above $1.026 → $1.044, then $1.085–1.107\n\n❌ 4H close below $0.889")


def test_unlocated_prices_are_named_and_simulated_provisionally_not_blocked():
    for text, reply in ((BTC, _reply("BTCUSDT", "LONG", 59800, 57900, [61500, 62200, 63000, 64500])),
                        (XRP, _reply("XRPUSDT", "LONG", 0.914, 0.889, [0.99, 1.01, 1.026, 1.044, 1.085, 1.107]))):
        rec = _record_for(text, reply)
        # the record shape the inspect showed for receipts 604 and 594: the text check could not locate some prices
        rec["outcome"], rec["failure_class"] = "AI_UNVERIFIED", "AI_UNVERIFIED_FIELDS"
        rec["unresolved_reasons"] = ["AI_UNVERIFIED_FIELDS"]
        rec["gate"] = {"applied": True, "unverified": ["targets[4]"]}
        found = adapter.blockers(rec, text)
        assert not any(code in ("OUTCOME", "FAILURE") for code, _ in found), found
        out = adapter.adapt(rec, text)
        assert out is not None and out["provisional"] is True and out["needs_review"] is True
