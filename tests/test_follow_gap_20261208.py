"""PR3 gap fill: no moment between a card's run and the Follow press is without an owner. The minutes in between are walked with the SAME
replay_candles from the run's stored state (rolled back, nothing written to the historical record)."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import MagicMock

import pytest

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as R, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import HistoricalSignalEvent, UserTrade, UserTradeStatus
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

M = timedelta(minutes=1)
PUB = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
COVER = PUB + 10 * M


def _signal(s, n, activated):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB, raw_text=f"gap {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=PUB, analyst_id=1, asset="BTCUSDT", side="LONG", entry=D("100"),
                            stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}], market="Futures")
    if activated:    # the run (before COVER) already filled the entry
        svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=PUB + M, dedup_key=f"act{n}",
                         market_as_of=PUB + M, data_source="t", price=D("100"))
    s.flush()
    return sig


def _c(i, lo, hi):
    return MarketCandle("BTCUSDT", "Futures", COVER + i * M, D(str(lo)), D(str(hi)), D(str(lo)), D(str(hi)), D(1), "t")


def _gap(s, sig, candles, now):
    n = s.query(HistoricalSignalEvent).count()
    out = LifecycleService.evaluate_follow_gap(s, sig.id, candles, now)
    assert s.query(HistoricalSignalEvent).count() == n          # rolled back: nothing written to the historical record
    return out


def test_stop_touched_in_the_gap_is_detected(registry):
    s = registry()
    sig = _signal(s, 1, True)
    out = _gap(s, sig, [_c(0, 95, 105), _c(1, 89, 105), _c(2, 95, 105)], COVER + 3 * M)
    assert out["status"] == "ENDED" and out["reason"] == "STOP_TOUCHED" and out["at"] == COVER + M


def test_target_touched_in_the_gap_is_detected(registry):
    s = registry()
    sig = _signal(s, 2, True)
    out = _gap(s, sig, [_c(0, 95, 105), _c(1, 95, 111)], COVER + 2 * M)
    assert out["status"] == "ENDED" and out["reason"] == "TARGET_REACHED"


def test_quiet_gap_stays_open(registry):
    s = registry()
    sig = _signal(s, 3, True)
    assert _gap(s, sig, [_c(0, 95, 105), _c(1, 96, 104)], COVER + 2 * M) == {"status": "OPEN", "tp_events": []}


def test_pending_order_fills_in_the_gap_then_the_stop_ends_it(registry):
    s = registry()
    sig = _signal(s, 4, False)                                   # the run ended with the entry NOT yet touched
    out = _gap(s, sig, [_c(0, 101, 105), _c(1, 99, 101), _c(2, 89, 100)], COVER + 3 * M)
    assert out["status"] == "ENDED" and out["reason"] == "STOP_TOUCHED"          # entry touched in candle 1, stop in candle 2


def test_pending_order_stop_before_the_entry_is_not_a_trade(registry):
    s = registry()
    sig = _signal(s, 5, False)
    assert _gap(s, sig, [_c(0, 101, 105), _c(1, 88, 95)], COVER + 2 * M) == {"status": "OPEN", "tp_events": []}


class _Prov:
    def __init__(self, candles):
        self.candles = candles

    def fetch_with_coverage(self, **kw):
        return self.candles, "ep", None


def _item(s, u, sig):
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price": "110"}],
                  status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH", original_published_at=PUB)
    s.add(t)
    s.commit()
    return t


def _adopt(s, t, sig, now, candles):
    run = {"signal_id": sig.id, "coverage_end": COVER.isoformat()}
    return asyncio.run(h._adopt_run_boundary(s, t.id, run, None, provider=_Prov(candles), now=now))


def test_an_old_card_with_a_complete_quiet_gap_sets_the_marker_to_now(registry):
    s = registry()
    u, _ = _analyst(s, 884001)
    sig = _signal(s, 6, True)
    t = _item(s, u, sig)
    now = COVER + 5 * M
    marker, state = _adopt(s, t, sig, now, [_c(i, 96, 104) for i in range(5)])
    assert (marker, state) == (now, "OPEN")
    s.flush()
    s.refresh(t)
    assert t.replay_marker_at.replace(tzinfo=timezone.utc) == now


def test_an_incomplete_gap_is_partial_no_marker_and_one_partial_event(registry):
    s = registry()
    u, _ = _analyst(s, 884002)
    sig = _signal(s, 7, True)
    t = _item(s, u, sig)
    marker, state = _adopt(s, t, sig, COVER + 5 * M, [_c(0, 96, 104), _c(1, 96, 104), _c(3, 96, 104)])   # a hole
    assert (marker, state) == (None, "PARTIAL")
    s.refresh(t)
    assert t.replay_marker_at is None
    assert [e.event_type for e in t.events] == ["WATCH_REPLAY_PARTIAL"]


def test_a_card_inside_the_threshold_needs_no_fetch(registry):
    s = registry()
    u, _ = _analyst(s, 884003)
    sig = _signal(s, 8, True)
    t = _item(s, u, sig)
    marker, state = _adopt(s, t, sig, COVER + 1 * M, [])
    assert (marker, state) == (COVER, "FRESH")


def test_a_gap_stop_ends_the_item_through_the_terminal_writer_after_commit(registry):
    s = registry()
    u, _ = _analyst(s, 884004)
    sig = _signal(s, 9, True)
    t = _item(s, u, sig)
    calls = []

    class _L:
        async def process_watch_terminal_event(self, *a, **k):
            calls.append((a, k))

    async def go():
        run = {"signal_id": sig.id, "coverage_end": COVER.isoformat()}
        now = COVER + 3 * M
        marker, state = await h._adopt_run_boundary(s, t.id, run, _L(), provider=_Prov([_c(0, 95, 105), _c(1, 89, 105), _c(2, 95, 105)]), now=now)
        for _ in range(3):
            await asyncio.sleep(0)                                           # give an eager task every chance to run
        assert state == "ENDED" and calls == []                          # not before the commit
        s.commit()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert len(calls) == 1 and calls[0][0][1] == "STOP_TOUCHED" and calls[0][1]["source"] == "REPLAY" and calls[0][1]["event_time"] == COVER + M


def test_the_stored_fill_is_what_makes_a_gap_stop_a_trade_stop(registry):
    s = registry()
    filled, unfilled = _signal(s, 10, True), _signal(s, 11, False)
    gap = [_c(0, 91, 99), _c(1, 88, 95)]                              # the entry (100) is never touched in the gap; the stop is
    assert _gap(s, filled, gap, COVER + 2 * M)["reason"] == "STOP_TOUCHED"
    assert _gap(s, unfilled, gap, COVER + 2 * M) == {"status": "OPEN", "tp_events": []}


def test_a_stop_and_target_in_one_gap_candle_is_the_conservative_stop(registry):
    s = registry()
    sig = _signal(s, 12, True)
    out = _gap(s, sig, [_c(0, 88, 112)], COVER + 1 * M)
    assert out["status"] == "ENDED" and out["reason"] == "STOP_TOUCHED"


def test_a_second_press_does_not_duplicate_the_partial_event(registry):
    s = registry()
    u, _ = _analyst(s, 884005)
    sig = _signal(s, 10, True)
    t = _item(s, u, sig)
    holes = [_c(0, 96, 104), _c(1, 96, 104), _c(3, 96, 104)]
    assert _adopt(s, t, sig, COVER + 5 * M, holes) == (None, "PARTIAL")
    assert _adopt(s, t, sig, COVER + 7 * M, holes) == (None, "PARTIAL")        # a later second press: a different 'now'
    s.refresh(t)
    assert [e.event_type for e in t.events].count("WATCH_REPLAY_PARTIAL") == 1


def test_a_card_older_than_1000_minutes_is_always_partial(registry):
    s = registry()
    u, _ = _analyst(s, 884006)
    sig = _signal(s, 11, True)
    t = _item(s, u, sig)
    assert _adopt(s, t, sig, COVER + 1001 * M, [_c(i, 96, 104) for i in range(1001)]) == (None, "PARTIAL")
    s.refresh(t)
    assert t.replay_marker_at is None


def test_a_failing_background_end_is_logged_not_swallowed(registry, caplog):
    s = registry()
    u, _ = _analyst(s, 884007)
    sig = _signal(s, 12, True)
    t = _item(s, u, sig)

    class _L:
        async def process_watch_terminal_event(self, *a, **k):
            raise RuntimeError("secret-row-data")

    async def go():
        run = {"signal_id": sig.id, "coverage_end": COVER.isoformat()}
        await h._adopt_run_boundary(s, t.id, run, _L(), provider=_Prov([_c(0, 95, 105), _c(1, 89, 105), _c(2, 95, 105)]), now=COVER + 3 * M)
        s.commit()
        for _ in range(4):
            await asyncio.sleep(0)
    with caplog.at_level("ERROR"):
        asyncio.run(go())
    msgs = [r.getMessage() for r in caplog.records if "Follow end task failed" in r.getMessage()]
    assert msgs == ["Follow end task failed: error_type=RuntimeError"]
    assert not h._FOLLOW_END_TASKS


def _run_row(s, sig, end):
    from uuid import uuid4
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    r = HistoricalReplayRun(run_ref=f"HREP-{uuid4().hex[:24].upper()}", signal_id=sig.id, materialization_id=1, request_fingerprint=uuid4().hex,
                            replay_version="t", policy_version="t", status="COMPLETED", window_start=PUB, window_end=end, actual_end=end)
    s.add(r)
    s.flush()
    return r


def _offer_item(session, item):
    from tests.test_watch_button_historical_card_20261208 import READING, T0
    data = dict(READING)
    data["semantic_status"] = "SUCCESS"
    return h._watch_offer_for_single_card(session, [(data, {"metadata": {"source_message_timestamp": T0}}, "PARSED")], "Src", progression_item=item)


def test_a_duplicate_or_db_restored_item_gets_its_run_recovered_from_the_stored_run(registry):
    """Real run row; the item has only replay_run_id (the duplicate_item / _item_from_db shape): before the fix the offer's run had
    coverage_end None and signal_id None, so the press adopted nothing."""
    s = registry()
    sig = _signal(s, 13, True)
    row = _run_row(s, sig, COVER)
    run = h._run_for_offer(s, {"replay_run_id": row.id, "lifecycle_status": "ACTIVE_POSITION"})
    assert run["signal_id"] == sig.id and run["coverage_end"] == row.actual_end.isoformat() and run["replay_run_id"] == row.id


def test_an_item_with_no_run_id_stays_without_an_end_and_does_not_guess(registry):
    s = registry()
    assert h._run_for_offer(s, {"lifecycle_status": "ACTIVE_POSITION"})["coverage_end"] is None
    assert h._run_for_offer(s, {"replay_run_id": 999999})["coverage_end"] is None


def test_a_press_without_a_run_end_warns_instead_of_staying_silent(registry):
    s = registry()
    u, _ = _analyst(s, 884008)
    sig = _signal(s, 14, True)
    t = _item(s, u, sig)
    marker, state = asyncio.run(h._adopt_run_boundary(s, t.id, {"signal_id": sig.id, "coverage_end": None}, None, provider=_Prov([]), now=COVER))
    assert (marker, state) == (None, "NO_RUN")
    text = h._follow_confirmation_text(t.id, marker, state)
    assert "⚠️" in text and "لم تُفحص" in text


def test_the_ended_confirmation_names_the_last_target_not_the_first():
    """P3: under the one behaviour a gap ENDED means the stop or the LAST target; the text must not say the first."""
    text = h._follow_confirmation_text(1, COVER, "ENDED")
    assert "الهدف الأخير" in text and "الهدف الأول" not in text


def test_the_stored_offer_of_a_duplicate_shaped_item_carries_the_recovered_run(registry):
    s = registry()
    sig = _signal(s, 15, True)
    row = _run_row(s, sig, COVER)
    offer = _offer_item(s, {"replay_run_id": row.id, "lifecycle_status": "ACTIVE_POSITION"})
    assert offer["run"]["coverage_end"] == COVER.isoformat() and offer["run"]["signal_id"] == sig.id


def _signal2(s, n):
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB, raw_text=f"gap2 {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=PUB, analyst_id=1, asset="BTCUSDT", side="LONG", entry=D("100"),
                            stop_loss=D("90"), targets=[{"price": "110", "close_percent": 50}, {"price": "120", "close_percent": 50}],
                            market="Futures")
    svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=PUB + M, dedup_key=f"act2{n}",
                     market_as_of=PUB + M, data_source="t", price=D("100"))
    s.flush()
    return sig


def test_the_gap_ends_only_at_the_last_target_an_earlier_one_is_an_event(registry):
    """P3: BEFORE this change the gap evaluator returned ENDED at the FIRST target; now TP1 is a returned event and the walk continues."""
    s = registry()
    sig = _signal2(s, 30)
    out = _gap(s, sig, [_c(0, 95, 105), _c(1, 95, 111), _c(2, 95, 105)], COVER + 3 * M)
    assert out["status"] == "OPEN"
    assert [(t["index"], t["price"], t["at"]) for t in out["tp_events"]] == [(1, D("110"), COVER + M)]


def test_the_last_target_in_the_gap_ends_it_and_lists_every_touch(registry):
    s = registry()
    sig = _signal2(s, 31)
    out = _gap(s, sig, [_c(0, 95, 105), _c(1, 95, 111), _c(2, 95, 121)], COVER + 3 * M)
    assert out["status"] == "ENDED" and out["reason"] == "TARGET_REACHED" and out["at"] == COVER + 2 * M
    assert [t["index"] for t in out["tp_events"]] == [1, 2]


def test_a_gap_stop_after_an_earlier_target_still_ends_as_a_stop_and_keeps_the_touch(registry):
    s = registry()
    sig = _signal2(s, 32)
    out = _gap(s, sig, [_c(0, 95, 105), _c(1, 95, 111), _c(2, 89, 100)], COVER + 3 * M)
    assert out["status"] == "ENDED" and out["reason"] == "STOP_TOUCHED" and out["at"] == COVER + 2 * M
    assert [t["index"] for t in out["tp_events"]] == [1]


def test_the_gap_target_events_are_written_after_the_commit_at_their_own_times(registry):
    """An OPEN adoption whose gap crossed an earlier target records WATCH_TP1_HIT via the one target writer, REPLAY at the touch minute."""
    s = registry()
    u, _ = _analyst(s, 884030)
    sig = _signal2(s, 33)
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110"}, {"price": "120"}], status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH",
                  original_published_at=PUB)
    s.add(t)
    s.commit()
    calls = []

    class _L:
        async def process_watch_target_event(self, *a, **k):
            calls.append((a, k))

    async def go():
        run = {"signal_id": sig.id, "coverage_end": COVER.isoformat()}
        now = COVER + 3 * M
        marker, state = await h._adopt_run_boundary(s, t.id, run, _L(),
                                                    provider=_Prov([_c(0, 95, 105), _c(1, 95, 111), _c(2, 95, 105)]), now=now)
        for _ in range(3):
            await asyncio.sleep(0)
        assert (marker, state) == (now, "OPEN") and calls == []          # not before the commit
        s.commit()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert len(calls) == 1
    a, k = calls[0]
    assert a[:3] == (t.id, 1, D("110"))
    assert k["event_time"] == COVER + M and k["source"] == "REPLAY"


def test_an_ending_at_the_last_target_writes_no_target_event_for_it(registry):
    """The last target is the ENDING (written by the terminal writer), never also a WATCH_TP event; only the earlier touches are."""
    s = registry()
    u, _ = _analyst(s, 884031)
    sig = _signal2(s, 34)
    t = UserTrade(user_id=u.id, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
                  targets=[{"price": "110"}, {"price": "120"}], status=UserTradeStatus.WATCHLIST, tracking_kind="WATCH",
                  original_published_at=PUB)
    s.add(t)
    s.commit()
    tps, ends = [], []

    class _L:
        async def process_watch_target_event(self, *a, **k):
            tps.append((a, k))

        async def process_watch_terminal_event(self, *a, **k):
            ends.append((a, k))

    async def go():
        run = {"signal_id": sig.id, "coverage_end": COVER.isoformat()}
        now = COVER + 3 * M
        marker, state = await h._adopt_run_boundary(s, t.id, run, _L(),
                                                    provider=_Prov([_c(0, 95, 105), _c(1, 95, 111), _c(2, 95, 121)]), now=now)
        for _ in range(3):
            await asyncio.sleep(0)
        assert state == "ENDED" and tps == [] and ends == []                               # not before the commit
        s.commit()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    asyncio.run(go())
    assert [a[:2] for a, k in tps] == [(t.id, 1)] and tps[0][1]["event_time"] == COVER + M   # TP1 only, at its own minute
    assert len(ends) == 1 and ends[0][0][1] == "TARGET_REACHED" and ends[0][1]["event_time"] == COVER + 2 * M
