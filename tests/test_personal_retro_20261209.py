"""M3 retro (owner ruling telegram 84812751, reviewer conditions 1-10): a personal press on an open card is retroactive, as if the trade had been
built inside the system. Real evaluate_follow_gap (the ONE evaluator) on real candles, real HistoricalSignal and stored run events, real personal
writers, real hinge. Stand-ins: the Telegram query, the candle provider, and the dispatch/commit hook. The clock is frozen with fa.END."""
import asyncio
from contextlib import nullcontext
from datetime import timedelta, timezone
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock

import pytest

import tests.test_follow_adopts_run_20261208 as fa
from tests.test_follow_adopts_run_20261208 import _fresh_end  # noqa: F401
from capitalguard.application.services import lifecycle_service as lifecycle_module
from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.lifecycle_service import LifecycleService
from capitalguard.infrastructure.db.models import HistoricalSignalEvent, UserTrade, UserTradeEvent, UserTradeStatus
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_watch_button_historical_card_20261208 import READING, _batch
from tests.test_watch_first_caller_20261208 import _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401

M = timedelta(minutes=1)
RUN_ID = 9
T50 = [{"price": "3100", "close_percent": 50}, {"price": "3200", "close_percent": 50}]


GAP = [5]


def _end():
    return fa.NOW0.replace(second=0, microsecond=0) - GAP[0] * M    # the run's coverage end: a 5-minute gap to walk (GAP) 


def _signal(s, n, activated, targets=("3100", "3200")):
    end = _end()
    pub = end - 10 * M
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=pub, raw_text=f"retro {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=pub, analyst_id=1, asset="ETHUSDT", side="LONG", entry=D("3000"),
                            stop_loss=D("2900"), targets=[{"price": t, "close_percent": 50} for t in targets], market="Futures")
    if activated:        # the stored run (before the coverage end) already filled the entry
        svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=pub + M, dedup_key=f"ract{n}", market_as_of=pub + M,
                         data_source="t", price=D("3000"), replay_run_id=RUN_ID)
    s.flush()
    return sig, pub + M


def _c(i, lo, hi):
    return MarketCandle("ETHUSDT", "Futures", _end() + i * M, D(str(lo)), D(str(hi)), D(str(lo)), D(str(hi)), D(1), "t")


def _quiet(n):
    return [_c(i, 3010, 3050) for i in range(n)]


class _Prov:
    candles = []
    calls = []
    gen = None            # when set: (hole_minute_index or None): one quiet candle per minute in [start, end), like the real provider

    def fetch_with_coverage(self, **kw):
        _Prov.calls.append((kw["start"], kw["end"]))
        if _Prov.gen is not None:
            out, cur, base = [], kw["start"], _end()
            while cur < kw["end"] and len(out) < kw["limit"]:      # the provider's own per-call limit
                if int((cur - base).total_seconds() // 60) != _Prov.gen[0]:
                    out.append(MarketCandle("ETHUSDT", "Futures", cur, D("3010"), D("3050"), D("3010"), D("3050"), D(1), "t"))
                cur += M
            return out, "ep", None
        return list(_Prov.candles), "ep", None


@pytest.fixture
def world(registry, monkeypatch):
    s = registry()
    _Prov.gen = None
    _Prov.calls = []
    GAP[0] = 5
    monkeypatch.setattr(lifecycle_module, "session_scope", lambda: nullcontext(s))
    life = LifecycleService(repo=RecommendationRepository(), notifier=MagicMock())
    life.alert_service = MagicMock()
    life.alert_service.remove_single_trigger = AsyncMock()
    async def _commit(session, obj, rebuild_alerts=True, **kw):
        life._stage_durable_notices(session)
        session.commit()
        await life._flush_follower_notices(session)
    life._commit_and_dispatch = AsyncMock(side_effect=_commit)
    life._notify_trade_event = AsyncMock()
    monkeypatch.setattr("capitalguard.infrastructure.market.historical_ohlcv_provider.BinanceHistoricalOhlcvProvider", _Prov)
    return s, life


def _press(monkeypatch, s, life, tid, sig, candles, targets=None, reading=None, batch=None):
    _Prov.candles = candles
    if batch is not None:
        from capitalguard.infrastructure.db.models import User
        u = s.get(User, batch.requested_by_user_id)
    else:
        u, _ = _analyst(s, tid)
    rd = dict(reading or READING)
    rd["targets"] = targets or T50
    run = {"signal_id": sig.id, "replay_run_id": RUN_ID, "coverage_end": _end().isoformat(), "lifecycle_status": "ACTIVE_POSITION"}
    offer = {"reading": rd, "published_at": (fa.NOW0 - 10 * M).isoformat(), "channel": {"id": -100555, "title": "C"}, "raw_text": "t", "run": run}   # published_at is young: these tests exercise the walk, not the 12h window (a long GAP would otherwise age the publish past it)
    b = batch or _batch(s, u, offer=offer)
    svc = _svc()
    svc.lifecycle_service = life
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *a, **k: svc)
    q = MagicMock()
    q.answer, q.edit_message_reply_markup, q.message.reply_text = AsyncMock(), AsyncMock(), AsyncMock()
    q.message.text_html = None
    asyncio.run(h._personal_press(q, MagicMock(), s, u, b.id))
    s.commit()                      # the handler wrapper commits after the press
    s.expire_all()
    q.batch = b
    return q


def _row(s):
    s.expire_all()
    rows = s.query(UserTrade).all()
    return rows[0] if rows else None


def _evs(s, row):
    return [(e.event_type, e.event_timestamp.replace(tzinfo=timezone.utc) if e.event_timestamp else None)
            for e in s.query(UserTradeEvent).filter_by(user_trade_id=row.id).order_by(UserTradeEvent.id)]


def _utc(d):
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---- the flipped probe: entered earlier, TP1 hit in the gap, price moved away -------------------------------------------------------------
def test_entered_tp1_hit_price_moved_away_is_activated_with_real_times_one_tp_and_the_marker(world, monkeypatch):
    s, life = world
    sig, entry_at = _signal(s, 1, True)
    _press(monkeypatch, s, life, 887001, sig, [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)])
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and _utc(row.activated_at) == entry_at           # the REAL entry time, not now
    evs = _evs(s, row)
    assert [e for e, _ in evs if e.startswith("TP")] == ["TP1_HIT"] and dict(evs)["TP1_HIT"] == _end() + M
    assert D(str(row.open_size_percent)) == D("50") and _utc(row.replay_marker_at) == fa.NOW0.replace(second=0, microsecond=0)
    # a later LIVE touch of the same target and entry writes no duplicate (the live engine checks these exact event types)
    asyncio.run(life.process_user_trade_tp_hit_event(row.id, 1, D("3100")))
    asyncio.run(life.process_user_trade_activation_event(row.id))
    s.expire_all()
    assert sorted(e for e, _ in _evs(s, row)).count("TP1_HIT") == 1 and [e for e, _ in _evs(s, row)].count("ACTIVATED") == 1


def test_the_entry_inside_the_gap_activates_at_the_candle_time_with_tp1_after_it(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 2, False)
    _press(monkeypatch, s, life, 887002, sig, [_c(0, 3010, 3050), _c(1, 2990, 3050), _c(2, 3040, 3110), _c(3, 3020, 3050), _c(4, 3010, 3050)])
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and _utc(row.activated_at) == _end() + M
    assert dict(_evs(s, row))["ACTIVATED"] == _end() + M and dict(_evs(s, row))["TP1_HIT"] == _end() + 2 * M


def test_not_entered_stays_pending_and_takes_the_marker_too(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 3, False)
    _press(monkeypatch, s, life, 887003, sig, _quiet(5))
    row = _row(s)
    assert row.status == UserTradeStatus.PENDING_ACTIVATION and row.activated_at is None and _evs(s, row) == [("FORWARDED", None)] or \
        [e for e, _ in _evs(s, row)] == ["FORWARDED"]
    assert _utc(row.replay_marker_at) == fa.NOW0.replace(second=0, microsecond=0)


# ---- rejections: no row at all -----------------------------------------------------------------------------------------------------------
def test_a_stop_before_the_entry_inside_the_gap_is_rejected_no_row(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 4, False)
    q = _press(monkeypatch, s, life, 887004, sig, [_c(0, 3010, 3050), _c(1, 2890, 3020), _c(2, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)])
    assert _row(s) is None and "الوقف قبل الدخول" in str(q.message.reply_text.await_args_list)


def test_entered_then_stop_or_final_target_or_both_in_one_candle_is_rejected_no_row(world, monkeypatch):
    s, life = world
    for n, cs in enumerate([
        [_c(0, 3010, 3050), _c(1, 2890, 3050), _c(2, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)],           # stop
        [_c(0, 3010, 3050), _c(1, 3010, 3250), _c(2, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)],           # last target
        [_c(0, 3010, 3050), _c(1, 2890, 3250), _c(2, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)],           # stop and target, one candle
    ]):
        sig, _ = _signal(s, 40 + n, True)
        _press(monkeypatch, s, life, 887040 + n, sig, cs)
    assert s.query(UserTrade).count() == 0


def test_replayed_targets_that_would_close_the_trade_reject_the_card(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 6, True, targets=("3100", "3200", "3300"))
    big = [{"price": "3100", "close_percent": 100}, {"price": "3200", "close_percent": 0}, {"price": "3300", "close_percent": 0}]
    _press(monkeypatch, s, life, 887006, sig, [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3010, 3050)], targets=big)
    assert s.query(UserTrade).count() == 0


def test_a_hole_in_the_gap_or_a_walk_that_cannot_run_creates_nothing(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 7, True)
    _press(monkeypatch, s, life, 887007, sig, [_c(0, 3010, 3050), _c(1, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)])     # hole
    assert s.query(UserTrade).count() == 0


def test_even_a_one_minute_gap_is_walked_never_skipped(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 8, True)
    calls = []
    real = h._follow_gap_verdict

    async def spy(*a, **k):
        calls.append(1)
        return await real(*a, **k)
    monkeypatch.setattr(h, "_follow_gap_verdict", spy)
    _Prov.candles = [_c(4, 3010, 3050)]
    u, _ = _analyst(s, 887008)
    offer = {"run": {"signal_id": sig.id, "replay_run_id": RUN_ID, "coverage_end": (_end() + 4 * M).isoformat(), "lifecycle_status": "ACTIVE_POSITION"}}
    out = asyncio.run(h.personal_gate_facts(s, offer, fa.NOW0, close_percents=[50, 50]))
    assert calls == [1] and out["replay_evidence_verified"] is True and out["plan"]["reject"] is None


# ---- the one personal writer ------------------------------------------------------------------------------------------------------------
def _pending(s, tid, marker=None):
    u, _ = _analyst(s, tid)
    t = UserTrade(user_id=u.id, asset="ETHUSDT", side="LONG", entry=D("3000"), stop_loss=D("2900"), targets=T50,
                  status=UserTradeStatus.PENDING_ACTIVATION, tracking_kind=None, replay_marker_at=marker, open_size_percent=D("100"))
    s.add(t)
    s.commit()
    return t


def test_the_replay_boundary_on_the_personal_writers(world):
    s, life = world
    marker = fa.NOW0.replace(second=0, microsecond=0)
    t = _pending(s, 887010, marker)
    assert asyncio.run(life.process_user_trade_activation_event(t.id, event_time=marker, source="REPLAY", price=D("3000"))) is False   # replay ON the marker
    assert asyncio.run(life.process_user_trade_activation_event(t.id, event_time=marker - M, source="REPLAY", price=D("3000"))) is True
    assert asyncio.run(life.process_user_trade_tp_hit_event(t.id, 1, D("3100"), event_time=marker, source="REPLAY")) is False
    assert asyncio.run(life.process_user_trade_tp_hit_event(t.id, 1, D("3100"), event_time=marker - M, source="REPLAY")) is True
    assert asyncio.run(life.process_user_trade_tp_hit_event(t.id, 1, D("3100"), event_time=marker - M, source="REPLAY")) is False       # retry: no-op
    far = _pending(s, 887011, fa.NOW0 + timedelta(hours=1))                       # LIVE before the marker is refused
    asyncio.run(life.process_user_trade_activation_event(far.id))
    s.expire_all()
    assert s.get(UserTrade, far.id).status == UserTradeStatus.PENDING_ACTIVATION


def test_replayed_events_send_no_notice_and_a_live_call_still_does(world):
    s, life = world
    marker = fa.NOW0.replace(second=0, microsecond=0)
    t = _pending(s, 887012, marker)
    asyncio.run(life.process_user_trade_activation_event(t.id, event_time=marker - 2 * M, source="REPLAY", price=D("3000")))
    asyncio.run(life.process_user_trade_tp_hit_event(t.id, 1, D("3100"), event_time=marker - M, source="REPLAY"))
    life._notify_trade_event.assert_not_awaited()
    live = _pending(s, 887013)
    asyncio.run(life.process_user_trade_activation_event(live.id))
    life._notify_trade_event.assert_awaited()


def test_a_replayed_trade_equals_the_live_trade_on_the_same_candles(world):
    s, life = world
    marker = fa.NOW0.replace(second=0, microsecond=0)
    rp = _pending(s, 887014, marker)
    asyncio.run(life.process_user_trade_activation_event(rp.id, event_time=marker - 3 * M, source="REPLAY", price=D("3000")))
    asyncio.run(life.process_user_trade_tp_hit_event(rp.id, 1, D("3100"), event_time=marker - 2 * M, source="REPLAY"))
    lv = _pending(s, 887015)
    asyncio.run(life.process_user_trade_activation_event(lv.id))
    asyncio.run(life.process_user_trade_tp_hit_event(lv.id, 1, D("3100")))
    s.expire_all()
    a, b = s.get(UserTrade, rp.id), s.get(UserTrade, lv.id)
    assert (a.status, D(str(a.open_size_percent))) == (b.status, D(str(b.open_size_percent))) == (UserTradeStatus.ACTIVATED, D("50"))
    assert [e for e, _ in _evs(s, a)] == [e for e, _ in _evs(s, b)] == ["ACTIVATED", "TP1_HIT"]


def test_a_replayed_target_that_would_close_is_refused_by_the_writer_itself(world):
    s, life = world
    marker = fa.NOW0.replace(second=0, microsecond=0)
    t = _pending(s, 887016, marker)
    asyncio.run(life.process_user_trade_activation_event(t.id, event_time=marker - 3 * M, source="REPLAY", price=D("3000")))
    assert asyncio.run(life.process_user_trade_tp_hit_event(t.id, 2, D("3200"), event_time=marker - M, source="REPLAY")) is False
    s.expire_all()
    assert s.get(UserTrade, t.id).status == UserTradeStatus.ACTIVATED


def test_an_interrupted_sequence_is_safe_to_retry_and_the_marker_comes_last(world):
    s, life = world
    now_min = fa.NOW0.replace(second=0, microsecond=0)
    t = _pending(s, 887017)
    plan = {"reject": None, "entry": {"at": now_min - 3 * M, "price": D("3000")}, "tps": [{"index": 1, "price": D("3100"), "at": now_min - 2 * M}]}
    asyncio.run(life.process_user_trade_activation_event(t.id, event_time=plan["entry"]["at"], source="REPLAY", price=D("3000")))   # interrupted here
    s.expire_all()
    assert s.get(UserTrade, t.id).replay_marker_at is None
    state = asyncio.run(h._apply_personal_retro(s, life, t.id, plan, now_min))
    s.expire_all()
    row = s.get(UserTrade, t.id)
    assert state in ("ACTIVATED", "PENDING_ACTIVATION") and _utc(row.replay_marker_at) == now_min
    assert [e for e, _ in _evs(s, row)] == ["ACTIVATED", "TP1_HIT"]


def test_the_stored_run_is_read_by_run_id_not_by_signal(world):
    s, life = world
    sig, _ = _signal(s, 9, False)
    svc = HistoricalSignalService()
    svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=_end() - 9 * M, dedup_key="other-run", market_as_of=_end() - 9 * M,
                     data_source="t", price=D("3000"), replay_run_id=77)           # a DIFFERENT run of the same signal
    s.flush()
    plan = LifecycleService.personal_retro_plan(s, sig.id, RUN_ID, _end(), {"status": "OPEN", "tp_events": []}, [D(50), D(50)])
    assert plan == {"reject": None, "entry": None, "tps": []}


def test_the_gap_walk_resumes_from_the_adopted_runs_events_only(world):
    """Condition 7: an ACTIVATED stored under ANOTHER run of the same signal must not make the pending order look filled."""
    s, life = world
    sig, _ = _signal(s, 10, False)
    HistoricalSignalService().record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=_end() - 9 * M, dedup_key="other-run-2",
                                           market_as_of=_end() - 9 * M, data_source="t", price=D("3000"), replay_run_id=77)
    s.flush()
    quiet = _quiet(5)
    by_run = LifecycleService.evaluate_follow_gap(s, sig.id, quiet, fa.NOW0.replace(second=0, microsecond=0), run_id=RUN_ID, personal=True)
    mixed = LifecycleService.evaluate_follow_gap(s, sig.id, [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3010, 3050), _c(3, 3010, 3050), _c(4, 3010, 3050)],
                                                 fa.NOW0.replace(second=0, microsecond=0), run_id=RUN_ID, personal=True)
    assert by_run == {"status": "OPEN", "tp_events": []}
    assert mixed.get("tp_events") == []        # not entered under run 9: the TP touch at 3110 is not a target of a trade that never filled


# ---- review demands on #676: unbounded age, mid-sequence failure, no silent skip, stored stop ---------------------------------------------
def _facts(s, sig, gap, **kw):
    GAP[0] = gap
    offer = {"run": {"signal_id": sig.id, "replay_run_id": RUN_ID, "coverage_end": _end().isoformat(), "lifecycle_status": "ACTIVE_POSITION"}}
    return asyncio.run(h.personal_gate_facts(s, offer, fa.NOW0, close_percents=[50, 50], **kw))


def test_a_1500_minute_gap_is_walked_in_pages_with_no_age_cap(world):
    s, life = world
    GAP[0] = 1500
    sig, _ = _signal(s, 20, True)
    _Prov.gen = (None,)
    out = _facts(s, sig, 1500)
    assert out["replay_evidence_verified"] is True and out["plan"]["reject"] is None and out["walk_code"] is None
    nm = fa.NOW0.replace(second=0, microsecond=0)          # the pages are consecutive, no overlap and no gap, so no candle repeats
    assert _Prov.calls == [(_end(), _end() + 1000 * M), (_end() + 1000 * M, nm)]


def test_a_hole_on_the_second_page_rejects_with_a_clear_code_and_message(world, monkeypatch):
    s, life = world
    GAP[0] = 1500
    sig, _ = _signal(s, 21, True)
    _Prov.gen = (1200,)                                  # minute 1200 = inside page 2 (minutes 1000-1499)
    assert _facts(s, sig, 1500)["walk_code"] == "WALK_HOLE"
    q = _press(monkeypatch, s, life, 887021, sig, [])
    assert s.query(UserTrade).count() == 0 and "ثقب" in str(q.message.reply_text.await_args_list)


def test_the_budget_exceeded_rejects_with_a_clear_code_and_message(world, monkeypatch):
    s, life = world
    GAP[0] = 1500
    sig, _ = _signal(s, 22, True)
    _Prov.gen = (None,)
    monkeypatch.setattr(h, "FOLLOW_SPOT_WALK_BUDGET", 0)
    assert _facts(s, sig, 1500)["walk_code"] == "WALK_TIMEOUT"
    q = _press(monkeypatch, s, life, 887022, sig, [])
    assert s.query(UserTrade).count() == 0 and "في الوقت المحدد" in str(q.message.reply_text.await_args_list)


def test_the_watch_walk_keeps_its_1000_minute_limit_unchanged(world):
    s, life = world
    GAP[0] = 1500
    sig, _ = _signal(s, 23, True)
    _Prov.gen = (None,)
    run = {"signal_id": sig.id, "replay_run_id": RUN_ID}
    nm = fa.NOW0.replace(second=0, microsecond=0)
    assert asyncio.run(h._follow_gap_verdict(s, run, _end(), nm, _Prov(), personal=False)) is None
    assert _Prov.calls == []                               # WATCH over 1000 minutes refuses BEFORE any fetch: the cap is unchanged


def test_a_tp_writer_failure_after_the_entry_is_pending_then_the_second_press_completes_it(world, monkeypatch):
    s, life = world
    sig, entry_at = _signal(s, 24, True)
    candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_tp_hit_event
    boom = {"n": 0}

    async def flaky(*a, **k):
        boom["n"] += 1
        out = await real(*a, **k)          # the write AND its commit land first...
        if boom["n"] == 1:
            raise RuntimeError("injected") # ...then the failure escapes (the post-commit path from the SHADOW review)
        return out
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887024, sig, candles)
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and row.replay_marker_at is None and [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1
    assert q1.batch.metadata_json["personal_result"]["status"] == "RETRO_PENDING" and "لم يكتمل" in str(q1.message.reply_text.await_args_list)
    q2 = _press(monkeypatch, s, life, 887024, sig, candles, batch=q1.batch)
    row = _row(s)
    assert s.query(UserTrade).count() == 1 and [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1 and [e for e, _ in _evs(s, row)].count("ACTIVATED") == 1
    assert row.replay_marker_at is not None and D(str(row.open_size_percent)) == D("50")
    assert q2.batch.metadata_json["personal_result"]["status"] == "ACTIVATED"


def test_the_retro_writes_never_skip_silently_without_the_personal_writer(world):
    s, life = world
    now_min = fa.NOW0.replace(second=0, microsecond=0)
    t = _pending(s, 887025)
    plan = {"reject": None, "entry": {"at": now_min - 3 * M, "price": D("3000")}, "tps": []}
    with pytest.raises(RuntimeError):
        asyncio.run(h._apply_personal_retro(s, None, t.id, plan, now_min))
    s.expire_all()
    assert s.get(UserTrade, t.id).replay_marker_at is None               # no marker on a row nothing was written to
    assert asyncio.run(h._apply_personal_retro(s, None, t.id, {"reject": None, "entry": None, "tps": []}, now_min)) == "PENDING_ACTIVATION"


def test_a_stop_stored_in_the_same_run_before_the_coverage_end_rejects_the_card(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 26, True)
    HistoricalSignalService().record_event(s, signal_id=sig.id, event_type="SL", event_timestamp=_end() - 5 * M, dedup_key="stored-sl-26",
                                           market_as_of=_end() - 5 * M, data_source="t", price=D("2900"), replay_run_id=RUN_ID)
    s.flush()
    q = _press(monkeypatch, s, life, 887026, sig, _quiet(5))
    assert s.query(UserTrade).count() == 0 and "انتهت" in str(q.message.reply_text.await_args_list)


def test_a_fetch_that_runs_past_its_own_timeout_rejects_with_a_clear_code(world, monkeypatch):
    import time as _time
    s, life = world
    GAP[0] = 1500
    sig, _ = _signal(s, 25, True)
    monkeypatch.setattr(h, "FOLLOW_GAP_FETCH_TIMEOUT", 0.05)     # each page gets 50 ms; the provider needs a second
    class SlowProv:
        def fetch_with_coverage(self, **kw):
            _time.sleep(1.0)
            return [], "ep", None
    monkeypatch.setattr("capitalguard.infrastructure.market.historical_ohlcv_provider.BinanceHistoricalOhlcvProvider", SlowProv)
    assert _facts(s, sig, 1500)["walk_code"] == "WALK_TIMEOUT"


def test_a_retry_press_that_finds_the_stop_settles_the_row_at_the_end_price(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 27, True)
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_tp_hit_event
    boom = {"n": 0}

    async def flaky(*a, **k):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("injected")
        return await real(*a, **k)
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887027, sig, entry_candles)          # entry written, then the failure: RETRO_PENDING
    life.process_user_trade_tp_hit_event = real
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and row.replay_marker_at is None
    stop_candles = [_c(0, 3010, 3050), _c(1, 2960, 2990), _c(2, 2850, 2890), _c(3, 2860, 2880), _c(4, 2870, 2890)]  # the fresh walk finds the stop
    q2 = _press(monkeypatch, s, life, 887027, sig, stop_candles, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CLOSED and row.replay_marker_at is None    # settled at the end price, never orphaned, never cancelled
    assert D(str(row.close_price)) == D("2850") and D(str(row.open_size_percent)) == D("0")  # CG-A04 gap exit at the 2850 open, not the 2900 stop
    assert abs(float(row.pnl_percentage) - (-100 * (3000 - 2850) / 3000)) < 0.001    # entry only: the whole size closes at the gap open
    assert row.pnl_basis == "WEIGHTED_EXITS" and abs(float(row.last_exit_pnl_percentage) - (-5.0)) < 0.001
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert [e for e, _ in _evs(s, row)].count("ACTIVATED") == 1
    assert "سُوّيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "SETTLED"
    q3 = _press(monkeypatch, s, life, 887027, sig, stop_candles, batch=q2.batch)      # a third press answers from the record
    assert "سُوّيت" in str(q3.answer.await_args_list) and s.query(UserTrade).count() == 1
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1                    # and the settle itself is idempotent
    assert asyncio.run(life.settle_retro_user_trade(row.id, None, None, "ENDED")) == "CLOSED"
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1


def test_a_retry_press_settles_at_the_simulated_entry_when_the_interrupted_sequence_never_wrote_it(world, monkeypatch):
    s, life = world
    sig, act_at = _signal(s, 29, True)                               # the stored run entered at 3000; the first press wrote nothing
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_activation_event

    async def flaky(*a, **k):
        life.process_user_trade_activation_event = real
        raise RuntimeError("injected")                                               # the failure lands BEFORE the entry write
    life.process_user_trade_activation_event = flaky
    q1 = _press(monkeypatch, s, life, 887029, sig, entry_candles)
    row = _row(s)
    assert row.status == UserTradeStatus.PENDING_ACTIVATION and [e for e, _ in _evs(s, row) if e != "FORWARDED"] == []
    stop_candles = [_c(0, 3010, 3050), _c(1, 2960, 2990), _c(2, 2850, 2890), _c(3, 2860, 2880), _c(4, 2870, 2890)]
    q2 = _press(monkeypatch, s, life, 887029, sig, stop_candles, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    # the reviewer demand (85456391's principle): the simulation DID enter, so the row is settled at the simulated entry and the stop
    assert row.status == UserTradeStatus.CLOSED and D(str(row.close_price)) == D("2850")  # CG-A04 gap exit at the open
    assert D(str(row.open_size_percent)) == D("0")
    assert abs(float(row.pnl_percentage) - (-100 * (3000 - 2850) / 3000)) < 0.001
    assert row.pnl_basis == "WEIGHTED_EXITS" and abs(float(row.last_exit_pnl_percentage) - (-5.0)) < 0.001
    acts = [(e, t) for e, t in _evs(s, row) if e == "ACTIVATED"]
    assert len(acts) == 1 and acts[0][1] == _utc(act_at)                                  # the entry is written at its own time, once
    assert _utc(row.activated_at) == _utc(act_at)          # (c): without it the settled row vanishes from the trader's stats
    act_events = [e for e in s.query(UserTradeEvent).filter_by(user_trade_id=row.id) if e.event_type == "ACTIVATED"]
    act_price = act_events[0].event_data.get("price")
    assert act_price is not None and D(str(act_price)) == D("3000") and act_events[0].event_data.get("settled") is True   # (f): the simulated fill price stays in the event
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    perf = PerformanceRepository(s)
    assert [t.id for t in perf.get_closed_activated_trades_for_user(row.user_id)] == [row.id]                       # the settled row is counted
    assert perf.get_trader_funnel_metrics(row.user_id)["closed_activated"] == 1
    summary = perf.get_activated_portfolio_summary(row.user_id)
    assert summary["total_trades"] == 1 and summary["weighted_trades"] == 1 and summary["legacy_trades"] == 0
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert "سُوّيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "SETTLED"
    q3 = _press(monkeypatch, s, life, 887029, sig, stop_candles, batch=q2.batch)
    assert "سُوّيت" in str(q3.answer.await_args_list) and s.query(UserTrade).count() == 1
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1 and [e for e, _ in _evs(s, row)].count("ACTIVATED") == 1


def test_a_stop_before_entry_on_retry_cancels_a_row_nothing_was_written_to(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 32, False)                                     # the stored run never entered
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_activation_event

    async def flaky(*a, **k):
        life.process_user_trade_activation_event = real
        raise RuntimeError("injected")                                               # the failure lands BEFORE the entry write
    life.process_user_trade_activation_event = flaky
    q1 = _press(monkeypatch, s, life, 887032, sig, entry_candles)
    row = _row(s)
    assert row.status == UserTradeStatus.PENDING_ACTIVATION and [e for e, _ in _evs(s, row) if e != "FORWARDED"] == []
    stop_first = [_c(0, 2850, 2890), _c(1, 2860, 2880), _c(2, 2855, 2895), _c(3, 2860, 2890), _c(4, 2870, 2895)]  # the stop, never the entry
    q2 = _press(monkeypatch, s, life, 887032, sig, stop_first, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    # the reviewer demand: the simulation never entered and nothing was written — pure cancel, no endless RETRO_PENDING loop
    assert row.status == UserTradeStatus.CANCELLED and row.close_price is None and row.pnl_percentage is None
    assert D(str(row.open_size_percent)) == D("0")
    assert [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 0
    assert [e for e, _ in _evs(s, row)].count("ACTIVATED") == 0
    assert "أُلغيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "CANCELLED"
    q3 = _press(monkeypatch, s, life, 887032, sig, stop_first, batch=q2.batch)
    assert "أُلغيت" in str(q3.answer.await_args_list) and s.query(UserTrade).count() == 1


def test_targets_that_would_close_on_retry_cancel_a_row_nothing_was_written_to(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 33, True, targets=("3100", "3200", "3300"))
    big = [{"price": "3100", "close_percent": 100}, {"price": "3200", "close_percent": 0}, {"price": "3300", "close_percent": 0}]
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3090), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_activation_event

    async def flaky(*a, **k):
        life.process_user_trade_activation_event = real
        raise RuntimeError("injected")
    life.process_user_trade_activation_event = flaky
    q1 = _press(monkeypatch, s, life, 887033, sig, entry_candles, targets=big)
    row = _row(s)
    assert row.status == UserTradeStatus.PENDING_ACTIVATION and [e for e, _ in _evs(s, row) if e != "FORWARDED"] == []
    tp_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]  # TP1 (100%) on the retry
    q2 = _press(monkeypatch, s, life, 887033, sig, tp_candles, targets=big, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CANCELLED and row.close_price is None and row.pnl_percentage is None
    assert [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 0
    assert "أُلغيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "CANCELLED"


def test_targets_that_would_close_on_retry_settle_a_row_with_written_targets(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 34, True, targets=("3100", "3200", "3300"))
    t60 = [{"price": "3100", "close_percent": 60}, {"price": "3200", "close_percent": 40}, {"price": "3300", "close_percent": 0}]
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]  # entry + TP1
    real_adopt = LifecycleService.adopt_historical_run_boundary
    boom = {"n": 0}

    def flaky_adopt(*a, **k):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("injected")          # the failure lands after the entry and TP1, before the marker
        return real_adopt(*a, **k)
    monkeypatch.setattr(LifecycleService, "adopt_historical_run_boundary", flaky_adopt)
    q1 = _press(monkeypatch, s, life, 887034, sig, entry_candles, targets=t60)
    monkeypatch.setattr(LifecycleService, "adopt_historical_run_boundary", real_adopt)
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and row.replay_marker_at is None
    assert [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1 and D(str(row.open_size_percent)) == D("40.0")
    tp_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3210), _c(3, 3010, 3050), _c(4, 3000, 3040)]  # TP1 then TP2 (60+40)
    q2 = _press(monkeypatch, s, life, 887034, sig, tp_candles, targets=t60, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CLOSED and D(str(row.close_price)) == D("3200") and D(str(row.open_size_percent)) == D("0")
    tp1 = 60 * (3100 - 3000) / 3000                  # the written target realizes its 60% share at its own price
    tp2 = 40 * (3200 - 3000) / 3000                  # the settle writes the missing TP2 and it realizes its 40%
    assert abs(float(row.pnl_percentage) - (tp1 + tp2)) < 0.001
    assert row.pnl_basis == "WEIGHTED_EXITS" and abs(float(row.last_exit_pnl_percentage) - (200 / 30)) < 0.001
    assert [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1 and [e for e, _ in _evs(s, row)].count("TP2_HIT") == 1
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert "سُوّيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "SETTLED"


def test_a_stored_run_target_the_sequence_missed_is_written_by_the_settle(world, monkeypatch):
    s, life = world
    sig, act_at = _signal(s, 35, True)
    HistoricalSignalService().record_event(s, signal_id=sig.id, event_type="TP1", event_timestamp=act_at + M, dedup_key="rtp35",
                                           market_as_of=act_at + M, data_source="t", price=D("3100"), replay_run_id=RUN_ID)
    s.flush()
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_tp_hit_event

    async def flaky(*a, **k):
        life.process_user_trade_tp_hit_event = real
        raise RuntimeError("injected")              # the failure lands before the stored TP1 is written to the row
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887035, sig, entry_candles)
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and [e for e, _ in _evs(s, row)].count("TP1_HIT") == 0
    stop_candles = [_c(0, 3010, 3050), _c(1, 2960, 2990), _c(2, 2850, 2890), _c(3, 2860, 2880), _c(4, 2870, 2890)]
    q2 = _press(monkeypatch, s, life, 887035, sig, stop_candles, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CLOSED and D(str(row.close_price)) == D("2850")  # CG-A04 gap exit at the open
    tp1 = 50 * (3100 - 3000) / 3000                  # the stored target is written by the settle and realizes its 50%
    rest = 50 * (2850 - 3000) / 3000
    assert abs(float(row.pnl_percentage) - (tp1 + rest)) < 0.001
    assert row.pnl_basis == "WEIGHTED_EXITS"
    written_tp1 = [e for e in s.query(UserTradeEvent).filter_by(user_trade_id=row.id) if e.event_type == "TP1_HIT"]
    assert len(written_tp1) == 1 and written_tp1[0].event_data.get("settled") is True
    assert _utc(written_tp1[0].event_timestamp) == _utc(act_at + M)    # at the stored touch's own time, not the settle time
    assert [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1


def test_partial_targets_then_the_stop_on_retry_settle_with_realized_pnl_and_no_cancel(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 30, True, targets=("3100", "3200", "3300"))
    t30 = [{"price": "3100", "close_percent": 30}, {"price": "3200", "close_percent": 30}, {"price": "3300", "close_percent": 40}]
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3210), _c(3, 3010, 3050), _c(4, 3000, 3040)]  # entry, TP1, TP2
    real = life.process_user_trade_tp_hit_event
    boom = {"n": 0}

    async def flaky(*a, **k):
        boom["n"] += 1
        if boom["n"] == 2:
            raise RuntimeError("injected")          # TP1 lands (30%); TP2 never written
        return await real(*a, **k)
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887030, sig, entry_candles, targets=t30)
    life.process_user_trade_tp_hit_event = real
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and D(str(row.open_size_percent)) == D("70.0")
    assert [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1
    stop_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 2850, 2890), _c(3, 2860, 2880), _c(4, 2870, 2890)]  # the retry walk finds the stop
    q2 = _press(monkeypatch, s, life, 887030, sig, stop_candles, batch=q1.batch, targets=t30)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CLOSED and D(str(row.close_price)) == D("2850") and D(str(row.open_size_percent)) == D("0")  # CG-A04 gap exit
    tp1 = 30 * (3100 - 3000) / 3000                  # the written target realizes its 30% share at its own price
    rest = 70 * (2850 - 3000) / 3000                 # the remainder closes at the gap open: the balancing operation (85437728)
    assert abs(float(row.pnl_percentage) - (tp1 + rest)) < 0.001
    assert row.pnl_basis == "WEIGHTED_EXITS" and abs(float(row.last_exit_pnl_percentage) - (-100 * (3000 - 2850) / 3000)) < 0.001
    assert [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1
    assert [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert "سُوّيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "SETTLED"


def test_a_retry_press_with_an_inconclusive_walk_keeps_the_row_pending_and_cancels_nothing(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 28, True)
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_tp_hit_event

    async def flaky(*a, **k):
        life.process_user_trade_tp_hit_event = real
        raise RuntimeError("injected")
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887028, sig, entry_candles)
    holed = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(3, 3010, 3050), _c(4, 3000, 3040)]   # minute 2 missing: WALK_HOLE
    q2 = _press(monkeypatch, s, life, 887028, sig, holed, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and row.replay_marker_at is None        # nothing cancelled on an inconclusive check
    assert [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert q2.batch.metadata_json["personal_result"]["status"] == "RETRO_PENDING"
    assert "ما تزال بانتظار" in str(q2.message.reply_text.await_args_list)


def test_a_retry_press_that_reaches_the_last_target_settles_at_the_target_and_writes_the_missing_tp(world, monkeypatch):
    s, life = world
    sig, _ = _signal(s, 31, True)                                        # two targets 3100/3200 at 50/50
    entry_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3090), _c(3, 3010, 3050), _c(4, 3000, 3040)]
    real = life.process_user_trade_tp_hit_event

    async def flaky(*a, **k):
        life.process_user_trade_tp_hit_event = real
        raise RuntimeError("injected")                                   # the failure lands before any TP write: entry only
    life.process_user_trade_tp_hit_event = flaky
    q1 = _press(monkeypatch, s, life, 887031, sig, entry_candles)
    row = _row(s)
    assert row.status == UserTradeStatus.ACTIVATED and [e for e, _ in _evs(s, row)].count("TP1_HIT") == 0
    target_candles = [_c(0, 3010, 3050), _c(1, 3040, 3110), _c(2, 3020, 3210), _c(3, 3010, 3050), _c(4, 3000, 3040)]  # TP1 then the last target
    q2 = _press(monkeypatch, s, life, 887031, sig, target_candles, batch=q1.batch)
    s.expire_all()
    row = _row(s)
    assert row.status == UserTradeStatus.CLOSED and D(str(row.close_price)) == D("3200")   # settled at the ending price (the target), not the stop
    tp1 = 50 * (3100 - 3000) / 3000                                      # the proven TP1 is written by the settle and realizes its 50%
    rest = 50 * (3200 - 3000) / 3000
    assert abs(float(row.pnl_percentage) - (tp1 + rest)) < 0.001
    assert row.pnl_basis == "WEIGHTED_EXITS" and abs(float(row.last_exit_pnl_percentage) - (100 * (3200 - 3000) / 3000)) < 0.001
    assert [e for e, _ in _evs(s, row)].count("TP1_HIT") == 1 and [e for e, _ in _evs(s, row)].count("RETRO_SETTLED") == 1
    assert [e for e, _ in _evs(s, row)].count("RETRO_CANCELLED") == 0
    assert "سُوّيت" in str(q2.message.reply_text.await_args_list)
    assert q2.batch.metadata_json["personal_result"]["status"] == "SETTLED"
