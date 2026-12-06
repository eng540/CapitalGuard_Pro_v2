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
