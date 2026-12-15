"""ق-10/ق-11 (owner 2026-12-15): a descriptive source difference is a warning, never a
ranking blocker; it is measured, and performance accounting never reads it."""
from datetime import datetime, timezone
from decimal import Decimal as D

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService, MarketCandle
from capitalguard.application.services.historical_reputation_service import HistoricalReputationService
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.infrastructure.db.models import HistoricalSignalEvidence


def T(h):
    return datetime(2026, 1, 1, h, 0, tzinfo=timezone.utc)


def C(h, o, hi, lo, c):
    return MarketCandle("BTCUSDT", "Futures", T(h), D(o), D(hi), D(lo), D(c), D(1), "q10-test")


FULL = [C(10, "100", "100.5", "99", "100"), C(11, "100", "105", "95", "104"),
        C(12, "104", "108", "99", "105"), C(13, "104", "112", "100", "111")]


def _eligible_signal(db_session):
    ss = HistoricalSignalService()
    ev = ss.ingest_evidence(db_session, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=T(9),
                            raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110@100%")
    sig = ss.create_signal(db_session, evidence_id=ev.id, decision_timestamp=T(9), analyst_id=1, asset="BTCUSDT",
                           side="LONG", entry=D("100"), stop_loss=D("90"),
                           targets=[{"price": "110", "close_percent": 100}])
    ss.add_attribution(db_session, signal_id=sig.id, attribution_kind="ANALYST", analyst_id=1,
                       proof_type="ANALYST_ACCOUNT_CONFIRMATION", proof_ref="test://q10/1",
                       confidence_score="1.0000", dedup_key=f"q10:{sig.id}")
    from sqlalchemy import select
    from capitalguard.infrastructure.db.models import HistoricalSignalAttribution as A
    att = db_session.execute(select(A).where(A.signal_id == sig.id)).scalar_one()
    ss.review_attribution(db_session, attribution_id=att.id, reviewer_user_id=99, status="VERIFIED", note="t")
    HistoricalMarketReplayService().replay_candles(db_session, signal_id=sig.id, replay_end=T(14),
                                                   interval="1h", candles=FULL, refresh_ranking=True)
    return sig


def _stamp_divergence(db_session, sig):
    ev = db_session.get(HistoricalSignalEvidence, sig.evidence_id)
    ev.metadata_json = {**(ev.metadata_json or {}),
                        "financial_outcome": {"status": "MISMATCH", "warnings": ["FINANCIAL_CONSISTENCY_REVIEW"]},
                        "timeline_reconciliation": {"is_consistent": False}}
    db_session.flush()


def test_descriptive_source_difference_no_longer_blocks_ranking(db_session):
    sig = _eligible_signal(db_session)
    assert HistoricalSignalService().refresh_ranking_eligibility(db_session, sig.id) is True
    _stamp_divergence(db_session, sig)
    # Declared departure (ق-10/ق-11): before this change the mismatch blocked eligibility.
    assert HistoricalSignalService().refresh_ranking_eligibility(db_session, sig.id) is True
    assert sig.eligible_for_ranking is True


def test_divergence_is_measured_and_performance_numbers_do_not_move(db_session):
    sig = _eligible_signal(db_session)
    HistoricalSignalService().refresh_ranking_eligibility(db_session, sig.id)
    base = HistoricalReputationService.summarize(db_session)
    assert base.descriptive_divergence_signals == 0
    _stamp_divergence(db_session, sig)
    after = HistoricalReputationService.summarize(db_session)
    assert after.descriptive_divergence_signals == 1
    assert after.winning_signals == base.winning_signals
    assert after.losing_signals == base.losing_signals
    assert after.pnl_sum_percent == base.pnl_sum_percent
    assert after.win_rate_percent == base.win_rate_percent
    assert after.total_signals == base.total_signals


def test_divergence_count_is_surfaced_in_the_quality_report(db_session):
    """ق-10/ق-11 completion: a measurement nobody can read is not a measurement - the owner quality
    report (the consumed surface: webapp + trust release) carries the divergence count."""
    sig = _eligible_signal(db_session)
    HistoricalSignalService().refresh_ranking_eligibility(db_session, sig.id)
    base = HistoricalReputationService.quality_report(db_session)
    assert base.descriptive_divergence_signals == 0
    _stamp_divergence(db_session, sig)
    after = HistoricalReputationService.quality_report(db_session)
    assert after.descriptive_divergence_signals == 1
    assert after.rank_eligible_signals == base.rank_eligible_signals   # the report's gate numbers never read it


def test_divergence_report_counts_each_signal_referencing_the_same_evidence(db_session):
    first = _eligible_signal(db_session)
    second = HistoricalSignalService().create_signal(
        db_session, evidence_id=first.evidence_id, decision_timestamp=T(9),
        asset="BTCUSDT", side="LONG", entry=D("100"), stop_loss=D("90"),
        targets=[{"price": "110", "close_percent": 100}],
    )
    assert second.id != first.id and second.evidence_id == first.evidence_id
    base = HistoricalReputationService.quality_report(db_session)
    assert base.total_signals == 2 and base.descriptive_divergence_signals == 0
    _stamp_divergence(db_session, first)
    after = HistoricalReputationService.quality_report(db_session)
    assert after.descriptive_divergence_signals == 2
    assert after.rank_eligible_signals == base.rank_eligible_signals
    scoped = HistoricalReputationService.quality_report(db_session, analyst_id=first.analyst_id)
    assert scoped.total_signals == scoped.descriptive_divergence_signals == 1
