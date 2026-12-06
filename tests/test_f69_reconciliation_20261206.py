from datetime import datetime, timezone

import capitalguard.application.services  # noqa: F401  import-cycle guard
from capitalguard.application.services.historical_outcome_reconciliation_service import (
    HistoricalOutcomeReconciliationService as S,
    TimelineEventInput as E,
)

UTC = timezone.utc


def test_mixed_dated_and_undated_events_do_not_crash_and_undated_sort_last():
    ev = [
        E("TP1", None, 2),
        E("SL", datetime(2026, 1, 2, tzinfo=UTC), 3),
        E("ACTIVATED", datetime(2026, 1, 1, tzinfo=UTC), 1),
    ]
    r = S().reconcile_timeline(ev)
    assert r.ordered_event_types == ("ACTIVATED", "SL", "TP1")
    assert "EVENT_TIME_MISSING:TP1" in r.warnings


def test_naive_event_time_is_treated_as_undated_and_does_not_crash():
    ev = [E("ACTIVATED", datetime(2026, 1, 1), 1), E("SL", datetime(2026, 1, 2, tzinfo=UTC), 2)]
    r = S().reconcile_timeline(ev)
    assert r.ordered_event_types == ("SL", "ACTIVATED")


def test_explicit_zero_tolerance_is_strict():
    r = S().check_reported_outcome(side="LONG", entry="100", exit_price="100.10", reported_pnl_pct="0", tolerance_pct="0")
    assert r.status == "MISMATCH"


def test_default_tolerance_unchanged_and_garbage_tolerance_falls_back():
    s = S()
    assert s.check_reported_outcome(side="LONG", entry="100", exit_price="100.10", reported_pnl_pct="0").status == "MATCH"
    assert s.check_reported_outcome(side="LONG", entry="100", exit_price="100.10", reported_pnl_pct="0", tolerance_pct="abc").status == "MATCH"
    assert s.check_reported_outcome(side="LONG", entry="100", exit_price="100.10", reported_pnl_pct="0", tolerance_pct="-1").status == "MATCH"


def test_leveraged_reported_pnl_matches_when_leverage_given_and_mismatches_without():
    s = S()
    kw = dict(side="LONG", entry="100", exit_price="102", reported_pnl_pct="20")
    assert s.check_reported_outcome(**kw).status == "MISMATCH"
    assert s.check_reported_outcome(**kw, leverage="10").status == "MATCH"
    assert s.check_reported_outcome(**kw, leverage="0").status == "MISMATCH"
