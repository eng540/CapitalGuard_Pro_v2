"""F-02 remainder: the adaptive G6 replay persists the same result_json coverage block and activation-risk flags as the
standard path, so the decision authority has gaps/bounds and the right reason. The reuse decision is unchanged."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

UTC = timezone.utc


def _run(db_session, days, low="99", entry="90", end=datetime(2025, 1, 10, tzinfo=UTC)):
    from tests.test_stop_before_entry_terminal_20261204 import AdaptiveFakeProvider, _setup, c, _flat_minutes
    from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService
    signal, bridge = _setup(db_session)
    signal.decision_timestamp = datetime(2025, 1, 1, 22, 30, tzinfo=UTC)
    signal.entry = Decimal(entry); signal.stop_loss = Decimal("85"); signal.targets = [{"price": "110", "close_percent": 100}]
    minutes = _flat_minutes(signal.decision_timestamp, 60)
    daily = [c(datetime(2025, 1, d, tzinfo=UTC), "100", "101", low, "100") for d in days]
    r = HistoricalMarketReplayService().replay_g6(db_session, signal_id=signal.id, materialization_id=bridge.id,
                                                   start=signal.decision_timestamp, replay_end=end, provider=AdaptiveFakeProvider(daily, minutes))
    return r["run"]


def _validity(run):
    from capitalguard.application.services.historical_replay_decision_service import HistoricalReplayDecisionAuthority
    return HistoricalReplayDecisionAuthority().coverage_validity(run)


def test_gapped_unactivated_run_persists_gaps_and_flags_activation_risk(db_session):
    run = _run(db_session, (2, 3, 4, 8, 9))  # days 5-7 missing, entry never touched
    rj = run.result_json
    assert run.coverage_status == "GAPPED"
    assert rj["coverage"]["status"] == "GAPPED" and rj["coverage"]["gaps"] == [["2025-01-05T00:00:00+00:00", "2025-01-08T00:00:00+00:00"]]
    assert rj["activation_risk"] is True and rj["entry_ambiguity"] is True
    # fields written earlier in the same function must survive the extra write (**(run.result_json or {}))
    assert rj["lifecycle_status"] and rj["event_count"] == len(rj["event_ids"]) and rj["termination_reason"] == run.termination_reason == "HORIZON_REACHED_UNTRIGGERED"   # owner 86489571: no automatic expiry — the unfilled order is tracked to the horizon
    cov = rj["coverage"]
    assert (cov["requested_start"], cov["requested_end"]) == ("2025-01-02T00:00:00+00:00", "2025-01-10T00:00:00+00:00")
    assert (cov["actual_start"], cov["actual_end"]) == ("2025-01-02T00:00:00+00:00", "2025-01-09T00:00:00+00:00")
    assert (cov["expected_candles"], cov["actual_candles"], cov["ratio"]) == (8, 5, 0.625)
    v = _validity(run)
    assert v.valid is False and v.reason == "GAP_CAN_HIDE_ACTIVATION" and v.gaps


def test_full_coverage_run_persists_a_full_block_and_no_risk(db_session):
    run = _run(db_session, tuple(range(2, 10)))
    rj = run.result_json
    assert run.coverage_status == "FULL" and rj["coverage"]["status"] == "FULL" and rj["coverage"]["gaps"] == []
    assert rj["activation_risk"] is False and rj["entry_ambiguity"] is False
    v = _validity(run)
    assert v.valid is True and v.reason == "FULL_COVERAGE_NO_ACTIVATION_RISK"


def test_gapped_but_activated_run_keeps_the_plain_coverage_reason(db_session):
    run = _run(db_session, (2, 3, 4, 8, 9), entry="100")  # flat minutes at 100 touch the entry on day 0: activated
    rj = run.result_json
    assert rj["activation_risk"] is False
    v = _validity(run)
    assert v.valid is False and v.reason.startswith("COVERAGE_")


def test_reuse_decision_is_the_same_valid_flag_as_before(db_session):
    """Both before and after, a non-FULL status is invalid: only the reason/evidence differ."""
    run = _run(db_session, (2, 3, 4, 8, 9))
    assert run.coverage_status != "FULL" and _validity(run).valid is False


def test_the_stored_block_is_flushed_to_the_database(db_session):
    run = _run(db_session, (2, 3, 4, 8, 9))
    db_session.expire(run)  # force a reload from the database
    assert run.result_json["coverage"]["gaps"] and run.result_json["activation_risk"] is True
