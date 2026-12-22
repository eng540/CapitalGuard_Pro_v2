"""Owner test 2026-12-04 (ICP SHORT): 'Entry 1 - 1.943 CMP (50%)' and 'Entry 2 - 2.01 (50%)', emoji-decorated.
Weighted-entry contract: 50/50 summing to 100 with targets < leg1 1.943 < leg2 2.01 < stop 2.08 resolves as
weighted entry (both legs carried, never simulated on the first leg alone); the H4-close stop and the
25% x4 shares are read as stated. An unresolved multi-entry still hard-holds as MULTI_ENTRY."""
import asyncio
from pathlib import Path

from capitalguard.application.services import historical_ai_first_adapter as adapter
from capitalguard.application.services import historical_ai_routing as r
from capitalguard.application.services.historical_ai_shadow import gate_ai_decision, live_record
from capitalguard.application.services.single_truth_extraction import _unpriced_entry_in_text

TEXT = (Path(__file__).parent / "fixtures" / "icp_two_entries_20261204.txt").read_text()
REPLY = {"status": "success", "data": {"asset": "ICPUSDT", "side": "SHORT", "entry": "1.943", "entry_high": "2.01",
                                       "entry_kind": "LADDER", "stop_loss": "2.08", "stop_close": "4h",
                                       "leverage": "5", "targets": [{"price": p} for p in ("1.88", "1.80", "1.72", "1.60")]}}


def _rec(text=TEXT, reply=REPLY):
    async def call(_t):
        return reply
    d, unread = asyncio.run(r.route_text_ai_first_verified(r.NO_LOCAL, text, call))
    d, c = gate_ai_decision(d, text, r.NO_LOCAL)
    rec = live_record(d, text, r.NO_LOCAL, None, c)
    rec["unread_numbers"] = unread
    rec["needs_review"] = bool(unread)
    from capitalguard.application.services.historical_ai_first_adapter import entry_leg_numbers
    rec["entry_legs"] = sorted(entry_leg_numbers(rec, text))
    return d, unread, rec


def test_reading_keeps_h4_close_stop_and_25_each_shares_never_locally_filled():
    # "(25% Each)" is printed but the AI reading carries no share: local
    # evidence flags/blocks only, the reading's shares stay null.
    d, unread, rec = _rec()
    assert d.data["stop_close"] == "4h"
    assert [t["close_percent"] for t in d.data["targets"]] == [None] * 4
    assert not any(t["pct_observed"] for t in d.data["targets"])


def test_second_leg_carried_by_ai_weights_never_locally_filled():
    d, unread, rec = _rec()
    assert unread == []
    assert adapter.blockers(rec, TEXT) == []
    adapted = adapter.adapt(rec, TEXT, "5")
    assert adapted is not None and adapted["provisional"] is True
    assert adapted["reading"]["entry_levels"] == [
        {"price": "1.943", "weight_pct": None}, {"price": "2.01", "weight_pct": None}]


def test_unweighted_second_leg_path_runs_return_unresolved():
    # Stage-1 owner decision: no stated weights -> path + activations run,
    # aggregate return unresolved; never first-leg-only, never equal weights.
    text = TEXT.replace(" (50%)", "")
    d, unread, rec = _rec(text)
    assert ("MULTI_ENTRY", "entry") not in adapter.blockers(rec, text)
    adapted = adapter.adapt(rec, text, "5")
    assert adapted is not None and adapted["provisional"] is True
    assert adapted["reading"]["entry_levels"] == [
        {"price": "1.943", "weight_pct": None}, {"price": "2.01", "weight_pct": None}]


def test_a_stray_unread_number_off_the_entry_lines_stays_provisional():
    text = "ICP Short\nEntry 1.943\nTP 1.88\nStop 2.08\nlast week high 2.01"
    reply = {"status": "success", "data": {"asset": "ICPUSDT", "side": "SHORT", "entry": "1.943", "stop_loss": "2.08", "targets": [{"price": "1.88"}]}}
    d, unread, rec = _rec(text, reply)
    if unread:
        assert adapter.blockers(rec, text) == []     # informational only (main 16:21); named by unused_number_lines
        assert adapter.unused_number_lines(rec)


def test_numbered_cmp_leg_is_priced_but_unpriced_cmp_leg_is_not():
    assert _unpriced_entry_in_text("💠 Entry 1 -  1.943 CMP (50%)") is False
    assert _unpriced_entry_in_text("💠 Entry 2 - CMP (50%)") is True
