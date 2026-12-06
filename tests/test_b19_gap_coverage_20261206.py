"""B19 (F-02b, F-26): a missing candle hides what price did there, so later events are never VERIFIED,
and a gapped window never reports 1.0 coverage."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from sqlalchemy import select

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.domain.coverage import CoverageStatus, calculate_historical_coverage
from capitalguard.infrastructure.db.models import HistoricalSignalAttribution as A


def T(h):
    return datetime(2026, 1, 1, h, 0, tzinfo=timezone.utc)


def C(h, o, hi, lo, c):
    return MarketCandle("BTCUSDT", "Futures", T(h), D(o), D(hi), D(lo), D(c), D(1), "gap-test")


def _signal(db_session):
    ss = HistoricalSignalService()
    ev = ss.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=T(9),
                            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110@100%")
    sig = ss.create_signal(db_session, evidence_id=ev.id, decision_timestamp=T(9), analyst_id=1, asset="BTCUSDT",
                           side="LONG", entry=D("100"), stop_loss=D("90"),
                           targets=[{"price": "110", "close_percent": 100}])
    ss.add_attribution(db_session, signal_id=sig.id, attribution_kind="ANALYST", analyst_id=1,
                       proof_type="ANALYST_ACCOUNT_CONFIRMATION", proof_ref="test://a/1",
                       confidence_score="1.0000", dedup_key=f"t:{sig.id}")
    att = db_session.execute(select(A).where(A.signal_id == sig.id)).scalar_one()
    ss.review_attribution(db_session, attribution_id=att.id, reviewer_user_id=99, status="VERIFIED", note="t")
    return sig


def _statuses(db_session, sig, candles):
    events = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=T(14), interval="1h", candles=candles, refresh_ranking=True)
    return [(e.event_type, e.replay_status) for e in events]


def test_missing_candle_before_target_makes_target_unverified_and_unranked(db_session):
    sig = _signal(db_session)
    # hour 12 is missing: price could have crashed through the stop 90 there before recovering to 112.
    out = _statuses(db_session, sig, [C(10, "100", "100.5", "99", "100"), C(11, "100", "105", "95", "104"),
                                      C(13, "104", "112", "100", "111")])
    assert ("ACTIVATED", "VERIFIED") in out
    assert ("TP1", "UNVERIFIED") in out and ("TP1", "VERIFIED") not in out
    assert sig.eligible_for_ranking is False


def test_same_series_without_the_hole_keeps_verified_target(db_session):
    sig = _signal(db_session)
    out = _statuses(db_session, sig, [C(10, "100", "100.5", "99", "100"), C(11, "100", "105", "95", "104"),
                                      C(12, "104", "108", "99", "105"), C(13, "104", "112", "100", "111")])
    assert ("TP1", "VERIFIED") in out


def test_events_before_the_hole_stay_verified(db_session):
    sig = _signal(db_session)
    out = dict(_statuses(db_session, sig, [C(10, "100", "100.5", "99", "100"), C(11, "100", "111", "99", "110"),
                                           C(13, "110", "112", "100", "111")]))
    assert out["ACTIVATED"] == "VERIFIED" and out["TP1"] == "VERIFIED"


def test_gapped_window_never_reports_full_ratio():
    # F-26: start 10:00, end 13:00, candles at 10, 11, 13 (12 missing). The start-instant candle must not
    # fill the hole in the count.
    cov = calculate_historical_coverage(requested_start=T(10), requested_end=T(13),
                                        candle_times=[T(10), T(11), T(13)], interval=timedelta(hours=1))
    assert cov.status is CoverageStatus.GAPPED
    assert cov.coverage_ratio < 1.0
    assert cov.actual_candles < cov.expected_candles


def test_complete_window_still_reports_full_ratio():
    cov = calculate_historical_coverage(requested_start=T(10), requested_end=T(13),
                                        candle_times=[T(10), T(11), T(12), T(13)], interval=timedelta(hours=1))
    assert cov.status is CoverageStatus.FULL and cov.coverage_ratio == 1.0


# ---- review round: expected-step gap test, missing first candle, and every event path ----
import pytest
from types import SimpleNamespace

from capitalguard.application.services.historical_reputation_service import HistoricalReputationService


def _replay(db_session, sig, candles, **kw):
    svc = kw.pop("svc", None) or HistoricalMarketReplayService()
    return svc.replay_candles(db_session, signal_id=sig.id, replay_end=T(15), interval="1h", candles=candles,
                              refresh_ranking=True, **kw)


def test_series_with_no_consecutive_pair_is_still_a_gap(db_session):
    # candles at 10 and 13 only: the smallest OBSERVED gap is 3h, but the interval is 1h.
    sig = _signal(db_session)
    out = dict((e.event_type, e.replay_status) for e in _replay(
        db_session, sig, [C(10, "100", "100.5", "99", "100"), C(13, "104", "112", "100", "111")]))
    assert out["ACTIVATED"] == "VERIFIED" and out["TP1"] == "UNVERIFIED"


def test_series_stepping_by_two_hours_is_a_gap(db_session):
    sig = _signal(db_session)
    out = dict((e.event_type, e.replay_status) for e in _replay(
        db_session, sig, [C(10, "100", "100.5", "99", "100"), C(12, "100", "101", "99", "100"), C(14, "104", "112", "100", "111")]))
    assert out["TP1"] == "UNVERIFIED"


def test_missing_first_candle_after_the_decision_is_a_gap(db_session):
    # decision 09:00; the first candle is 12:00, so 10:00 and 11:00 are unseen.
    sig = _signal(db_session)
    out = dict((e.event_type, e.replay_status) for e in _replay(
        db_session, sig, [C(12, "100", "112", "99", "111"), C(13, "111", "112", "100", "111")]))
    assert out["ACTIVATED"] == "UNVERIFIED"


def test_first_candle_one_step_after_the_decision_is_not_a_gap(db_session):
    sig = _signal(db_session)
    out = dict((e.event_type, e.replay_status) for e in _replay(
        db_session, sig, [C(10, "100", "112", "99", "111")]))
    assert out["ACTIVATED"] == "VERIFIED"


class _Res:
    def resolve(self, **kw):
        return SimpleNamespace(event="TP1", resolution="VERIFIED_EVENT", confidence=D("1"), reason="t", details={})


# (name, candle at 13 after the hole, extra replay kwargs, expected event type)
def _path_cases():
    base = [C(10, "100", "100.5", "99", "100"), C(11, "100", "105", "95", "104")]
    return {
        "activated": ([C(10, "101", "102", "101", "101"), C(11, "101", "102", "101", "101"), C(13, "101", "102", "99", "101")], {}, "ACTIVATED"),
        "plain_sl": (base + [C(13, "100", "101", "85", "86")], {}, "SL"),
        "plain_tp": (base + [C(13, "104", "112", "100", "111")], {}, "TP1"),
        "pessimistic_sl_first": (base + [C(13, "100", "112", "85", "100")], {}, "SL"),
        "close_conditioned_tp": (base + [C(13, "104", "112", "100", "111")], {"stop_close_tf": timedelta(hours=1)}, "TP1"),
        "close_conditioned_sl": (base + [C(13, "100", "101", "85", "86")], {"stop_close_tf": timedelta(hours=1)}, "SL"),
        "verified_event_in_candle": (base + [C(13, "100", "112", "85", "100")], {"resolver": True}, "TP1"),
    }


@pytest.mark.parametrize("name", list(_path_cases()))
def test_every_event_path_is_unverified_after_a_hole_and_verified_without_one(db_session, name):
    candles, kw, expected = _path_cases()[name]
    kw = dict(kw)
    def run(cs):
        sig = _signal(db_session)
        svc = HistoricalMarketReplayService()
        k = {a: b for a, b in kw.items() if a != "resolver"}
        if kw.get("resolver"):
            svc.intra_candle_resolver = _Res()
            from uuid import uuid4
            from capitalguard.infrastructure.db.models import HistoricalReplayRun
            run_row = HistoricalReplayRun(run_ref=f"HREP-{uuid4().hex[:24].upper()}", signal_id=sig.id, materialization_id=1,
                                          request_fingerprint=uuid4().hex, replay_version="t", policy_version="t",
                                          status="RUNNING", window_start=T(9), window_end=T(15))
            db_session.add(run_row)
            db_session.flush()
            k["replay_run_id"] = run_row.id
        events = _replay(db_session, sig, cs, svc=svc, **k)
        return {e.event_type: e.replay_status for e in events}
    gapped = run(candles)
    assert gapped[expected] == "UNVERIFIED", (name, gapped)
    # same series with the 12:00 candle filled in: the same event is VERIFIED
    filled = sorted(candles + [C(12, "101", "101.5", "100.5", "101")], key=lambda c: c.open_time) if name != "activated" else \
        sorted(candles + [C(12, "101", "102", "101", "101")], key=lambda c: c.open_time)
    assert run(filled)[expected] == "VERIFIED", name


def test_unverified_fill_is_not_counted_as_unfilled(db_session):
    sig = _signal(db_session)
    _replay(db_session, sig, [C(12, "100", "101", "99", "100"), C(13, "100", "101", "99", "100")])
    summary = HistoricalReputationService.summarize(db_session, analyst_id=1)
    assert summary.unfilled_signals == 0
    assert summary.winning_signals == 0 and summary.losing_signals == 0


def test_resumed_replay_with_a_late_first_candle_is_not_marked_as_a_gap(db_session):
    # A resumed replay starts from a saved state: its first candle is legitimately later than the decision.
    from capitalguard.application.services.adaptive_historical_replay import LifecycleState
    late = [C(12, "104", "105", "100", "104"), C(13, "104", "112", "100", "111")]
    sig = _signal(db_session)
    resumed = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=T(15), interval="1h", candles=late, refresh_ranking=True,
        initial_state=LifecycleState(activated=True, reference_price=D("100")))
    assert [(e.event_type, e.replay_status) for e in resumed] == [("TP1", "VERIFIED")]
    # same candles without a saved state: the first post-decision candle is 3 steps late, so it is a gap
    sig2 = _signal(db_session)
    fresh = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig2.id, replay_end=T(15), interval="1h", candles=late, refresh_ranking=True)
    assert fresh and all(e.replay_status == "UNVERIFIED" for e in fresh)


def test_resumed_pending_state_with_a_late_first_candle_is_not_a_gap(db_session):
    # Intent: ANY saved state (not only activated ones) means a resumed replay, whose first candle is legitimately
    # later than the decision. A pending (not yet activated) resumed order still fills VERIFIED.
    from capitalguard.application.services.adaptive_historical_replay import LifecycleState
    sig = _signal(db_session)
    late = [C(12, "101", "102", "99", "100"), C(13, "100", "112", "99", "111")]
    out = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=T(15), interval="1h", candles=late, refresh_ranking=True,
        initial_state=LifecycleState(activated=False, reference_price=D("101")))
    assert out and all(e.replay_status == "VERIFIED" for e in out), [(e.event_type, e.replay_status) for e in out]


def test_resumed_state_without_reference_price_with_a_late_first_candle_is_not_a_gap(db_session):
    # Third saved-state shape: activated=False and reference_price=None. Still a resumed replay: the gap rule
    # for a late first candle does not apply, and the first in-window candle supplies the reference price.
    from capitalguard.application.services.adaptive_historical_replay import LifecycleState
    sig = _signal(db_session)
    late = [C(12, "101", "102", "99", "100"), C(13, "100", "112", "99", "111")]
    out = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig.id, replay_end=T(15), interval="1h", candles=late, refresh_ranking=True,
        initial_state=LifecycleState(activated=False, reference_price=None))
    assert all(e.replay_status == "VERIFIED" for e in out), [(e.event_type, e.replay_status) for e in out]
    # control: the same late candles with no saved state are a gap
    sig2 = _signal(db_session)
    fresh = HistoricalMarketReplayService().replay_candles(
        db_session, signal_id=sig2.id, replay_end=T(15), interval="1h", candles=late, refresh_ranking=True)
    assert all(e.replay_status == "UNVERIFIED" for e in fresh), [(e.event_type, e.replay_status) for e in fresh]
