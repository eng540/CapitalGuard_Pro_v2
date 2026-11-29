from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.domain.coverage import calculate_historical_coverage

def T(h): return datetime(2026,1,1,h,0,tzinfo=timezone.utc)
def C(h,o,hi,lo,c): return MarketCandle("BTCUSDT","Futures",T(h),D(o),D(hi),D(lo),D(c),D(1),"gap-test")

def test_gap_hides_stop(db_session):
    ss = HistoricalSignalService()
    ev = ss.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=T(9), raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110@100%")
    sig = ss.create_signal(db_session, evidence_id=ev.id, decision_timestamp=T(9), analyst_id=1, asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"), targets=[{"price":"110","close_percent":100}])
    ss.add_attribution(db_session, signal_id=sig.id, attribution_kind="ANALYST", analyst_id=1, proof_type="ANALYST_ACCOUNT_CONFIRMATION", proof_ref="test://a/1", confidence_score="1.0000", dedup_key=f"t:{sig.id}")
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import HistoricalSignalAttribution as A
    att=db_session.execute(select(A).where(A.signal_id==sig.id)).scalar_one()
    ss.review_attribution(db_session, attribution_id=att.id, reviewer_user_id=99, status="VERIFIED", note="t")
    # hour 12 candle is MISSING; in reality price crashed to 85 there (stop 90 hit) and recovered to 112 at hour 13
    candles=[C(10,"100","100.5","99","100"), C(11,"100","105","95","104"), C(13,"104","112","100","111")]
    events = HistoricalMarketReplayService().replay_candles(db_session, signal_id=sig.id, replay_end=T(14), interval="1h", candles=candles, refresh_ranking=True)
    print("EVENTS:", [(e.event_type, e.replay_status) for e in events])
    cov = calculate_historical_coverage(requested_start=T(10), requested_end=T(13), candle_times=[c.open_time for c in candles], interval=timedelta(hours=1))
    print("COVERAGE:", cov.status, "ratio", cov.coverage_ratio, "gaps", cov.gaps)
    print('ELIGIBLE_FOR_RANKING:', sig.eligible_for_ranking)
