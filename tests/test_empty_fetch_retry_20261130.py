from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from capitalguard.application.services.historical_market_replay_service import (
    NO_EVIDENCE_REASON, HistoricalMarketReplayService, MarketCandle)
from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
from tests.test_historical_signal_materialization_service import accepted_g5_draft


class _Flaky:
    def __init__(self, empty_calls=1):
        self.calls = 0
        self.empty_calls = empty_calls

    def fetch(self, **kw):
        self.calls += 1
        if self.calls <= self.empty_calls:
            return [], "t"
        t0 = kw["start"].replace(second=0, microsecond=0)
        return [MarketCandle(asset="BTCUSDT", market="Futures", open_time=t0, open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100"), volume=Decimal("1"), data_source="BINANCE_FUTURES")], "t"


def _setup(db_session):
    d, _ = accepted_g5_draft(db_session)
    sig = HistoricalSignalMaterializationService().materialize(db_session, draft_id=d.id)
    br = db_session.execute(select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.signal_id == sig.id)).scalar_one()
    start = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    sig.decision_timestamp = start
    # The fixture candles are at the 100 scale: the signal levels must live on the same scale (a real reading and its
    # candle series never differ by 100x; the engine rejects that as an implausible entry).
    sig.entry = Decimal("100"); sig.stop_loss = Decimal("90"); sig.targets = [{"price": "110", "close_percent": 100}]
    return sig, br, start, datetime(2026, 11, 30, 10, 30, tzinfo=timezone.utc)


def test_empty_fetch_is_retried_and_state_is_cleared(db_session):
    sig, br, start, end = _setup(db_session)
    prov, svc = _Flaky(), HistoricalMarketReplayService()
    first = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=end, interval="5m", provider=prov)
    assert first["status"] == "REPLAY_PARTIAL" and first["failure_reason"] == NO_EVIDENCE_REASON
    assert first["run"].coverage_status == "UNAVAILABLE" and first["run"].quality_status == "UNVERIFIED"
    second = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=end, interval="5m", provider=prov)
    assert prov.calls == 2
    run = second["run"]
    assert run.id == first["run"].id
    assert run.failure_reason is None and run.failed_at is None
    assert run.coverage_status != "UNAVAILABLE" and run.quality_status != "UNVERIFIED"
    assert run.coverage_ratio and run.coverage_ratio > 0


def test_still_empty_stays_partial_and_other_partial_runs_are_not_refetched(db_session):
    sig, br, start, end = _setup(db_session)
    prov, svc = _Flaky(empty_calls=2), HistoricalMarketReplayService()
    for _ in range(2):
        r = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=end, interval="5m", provider=prov)
        assert r["status"] == "REPLAY_PARTIAL" and r["failure_reason"] == NO_EVIDENCE_REASON
    assert prov.calls == 2
    r["run"].failure_reason = "something else"; r["run"].status = "REPLAY_PARTIAL"; db_session.flush()
    svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=end, interval="5m", provider=prov)
    assert prov.calls == 2


class _EndRecorder(_Flaky):
    def __init__(self, empty_calls=1):
        super().__init__(empty_calls=empty_calls)
        self.ends = []

    def fetch(self, **kw):
        self.ends.append(kw.get("end") or kw.get("replay_end"))
        return super().fetch(**kw)


def test_retry_of_partial_run_extends_window_to_now(db_session):
    sig, br, start, _ = _setup(db_session)
    short_end = datetime(2026, 11, 30, 10, 0, 35, tzinfo=timezone.utc)
    prov, svc = _EndRecorder(), HistoricalMarketReplayService()
    first = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=short_end, interval="5m", provider=prov)
    assert first["status"] == "REPLAY_PARTIAL"
    svc.retry_g6(db_session, receipt_id=_receipt_id(db_session, sig), provider=prov)
    assert prov.ends[0] is not None and prov.ends[-1] > short_end
    assert prov.ends[-1] >= datetime.now(timezone.utc) - timedelta(minutes=5)


def _receipt_id(db_session, sig):
    from capitalguard.infrastructure.db.models import HistoricalForwardReceipt
    rec = db_session.execute(select(HistoricalForwardReceipt).where(HistoricalForwardReceipt.evidence_id == sig.evidence_id)).scalars().first()
    assert rec is not None
    return rec.id


def _first_run(db_session, status, version=None):
    sig, br, start, _ = _setup(db_session)
    short_end = datetime(2026, 11, 30, 10, 0, 35, tzinfo=timezone.utc)
    prov, svc = _EndRecorder(empty_calls=0), HistoricalMarketReplayService()
    first = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=short_end, interval="5m", provider=prov)
    run = first["run"]
    run.status = status
    if version:
        run.replay_version = version
    db_session.flush()
    prov.ends.clear()
    svc.retry_g6(db_session, receipt_id=_receipt_id(db_session, sig), provider=prov)
    return prov, short_end


def test_completed_run_reprocessed_for_stale_engine_keeps_its_stored_window(db_session):
    prov, short_end = _first_run(db_session, "COMPLETED", version="old-engine")
    assert prov.ends, "a stale engine version must be reprocessed"
    assert all(e == short_end for e in prov.ends)


def test_failed_run_refresh_is_extended_to_now(db_session):
    prov, short_end = _first_run(db_session, "FAILED")
    assert prov.ends and prov.ends[-1] > short_end
    assert prov.ends[-1] >= datetime.now(timezone.utc) - timedelta(minutes=5)


def test_never_activated_partial_run_is_still_refreshed_to_now(db_session):
    """Consumer check for DATA_TRUNCATED_NOT_ACTIVATED: the refresh keys on status REPLAY_PARTIAL, not on the termination text."""
    sig, br, start, _ = _setup(db_session)
    short_end = datetime(2026, 11, 30, 10, 0, 35, tzinfo=timezone.utc)
    prov, svc = _EndRecorder(empty_calls=0), HistoricalMarketReplayService()
    first = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=br.id, start=start, replay_end=short_end, interval="5m", provider=prov)
    run = first["run"]
    run.status, run.termination_reason, run.exit_timestamp = "REPLAY_PARTIAL", "DATA_TRUNCATED_NOT_ACTIVATED", None
    db_session.flush()
    prov.ends.clear()
    svc.retry_g6(db_session, receipt_id=_receipt_id(db_session, sig), provider=prov)
    assert prov.ends and prov.ends[-1] > short_end and prov.ends[-1] >= datetime.now(timezone.utc) - timedelta(minutes=5)
