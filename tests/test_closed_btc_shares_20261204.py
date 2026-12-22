"""Live card 2026-12-04 (owner forward 59409985), superseded 2026-12-22 19:52:
30/70 shares printed in the post but absent from the AI reading are never
filled locally; they stay null, money is flagged/blocked, and the header
quote 91,921.10 raises no false 'number not carried' review flag."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
from capitalguard.application.services.historical_reading_completeness import unread_numbers
from capitalguard.application.services.historical_single_truth import projection_from_record
from capitalguard.application.services.replay_measurement import Levels, measure

TEXT = (Path(__file__).parent / "fixtures" / "closed_btc_30_70_20261204.txt").read_text()
REPLY = {"status": "success", "data": {"asset": "BTCUSDT", "side": "LONG", "entry": "91900", "stop_loss": "91000", "leverage": "20",
                                       "targets": [{"price": "91990"}, {"price": "92000"}]}}


def _record():
    async def call(_t):
        return REPLY
    d, unread = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, TEXT, call))
    d, contract = gate_ai_decision(d, TEXT, r.NO_LOCAL)
    return d, unread, live_record(d, TEXT, r.NO_LOCAL, None, contract)


def test_header_quote_is_not_an_unread_number():
    d, unread, rec = _record()
    assert unread == []


def test_real_left_out_price_is_still_flagged():
    rec = {"asset": "BTCUSDT", "entry": "91900", "stop_loss": "91000", "targets": [{"price": "91990"}]}
    assert unread_numbers("BTCUSDT LONG\nEntry 91,900\nStop 91,000\nTP1 91,990\nTP2 92,500", rec) == ["92,500"]


def test_title_line_with_a_carried_number_is_not_skipped():
    rec = {"asset": "BTCUSDT", "entry": "91900.50", "stop_loss": "91000", "targets": [{"price": "91990"}]}
    assert unread_numbers("BTCUSDT 91,900.50\nStop 91,000\nTP1 91,990", rec) == []
    rec2 = {"asset": "BTCUSDT", "entry": "91900", "stop_loss": "91000", "targets": [{"price": "91990"}]}
    assert unread_numbers("BTCUSDT\nEntry 91,900\nStop 91,000\nTP1 91,990\nTP2 92,000.5", rec2) == ["92,000.5"]


def test_printed_shares_absent_from_ai_never_reach_the_projection():
    d, unread, rec = _record()
    assert [t["close_percent"] for t in d.data["targets"]] == [None, None]
    assert [t["pct_observed"] for t in d.data["targets"]] == [False, False]
    out = adapter.adapt(rec, TEXT, "20")
    assert out is not None and [l["pct"] for l in out["reading"]["target_levels"]] == [None, None]
    review = out["structured_review"]  # 📦30/70 evidence flags/blocks only
    assert review["share_evidence_unread"] is True
    assert review["money_issues"] == [("SHARES_NOT_CARRIED", "targets")]
    assert review["path_issues"] == []
    assert review["data_contract"]["shares"]["money_blocked"] is True
    proj = projection_from_record(out, {}, None)
    assert proj["status"] == "SUCCESS"


def test_simulated_result_uses_30_70():
    t0 = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
    lv = Levels("LONG", D("91900"), D("91000"), (D("91990"), D("92000")), (D("0.3"), D("0.7")))
    ev = [{"type": "ACTIVATED", "timestamp": t0, "price": D("91900")},
          {"type": "TP1", "timestamp": t0, "price": D("91990")},
          {"type": "TP2", "timestamp": t0 + timedelta(minutes=1), "price": D("92000")}]
    out = measure(lv, ev)
    assert D("0.10") <= D(out["pnl_pct"]) <= D("0.11")
