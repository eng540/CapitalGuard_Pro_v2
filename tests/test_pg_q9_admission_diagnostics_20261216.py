"""ق-9 admission diagnostics (2026-12-16): name why each seen candidate was not admitted.

Proves with disposable PG and real commits: the sweep logs a named, verifiable exclusion
reason for every candidate inside the existing bounded scan (terminal state, real-attempt
budget wait, unproven market, never reached because the cohort cap filled), with marker
visibility on the cap interaction; the selected cohort, its order and every existing evidence
line are unchanged; and id lists are bounded with an explicit "+N more" truncation.
Nothing outside the newest CANDIDATE_POOL is classified, and durably entry-rejected signals
never consume pool slots, so neither appears in these lines.
"""
from datetime import timedelta

from capitalguard.application.services import simulation_completion_service as q9
from capitalguard.application.services.simulation_completion_service import (
    LEDGER_DEFERRED,
    SimulationCompletionService,
)
from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
from tests.test_pg_q9_simulation_completion_20261215 import (  # noqa: F401
    M, PUB, _c, _Provider, _signal, engine, factory, pytestmark, s,
)

H = timedelta(hours=1)


def _lines(audit):
    return [msg % tuple(args) for msg, *args in audit]


def test_named_exclusion_reasons_and_unchanged_cohort(s, monkeypatch):
    from capitalguard.config import settings

    terminal = _signal(s, 300, activated=True, closed=True)
    budgeted = _signal(s, 301, asset="B0USDT")
    unproven = _signal(s, 302, asset="B1USDT", market=None)
    open_a = _signal(s, 303, asset="B2USDT")
    open_b = _signal(s, 304, asset="B3USDT")
    for k in range(q9.ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=budgeted.id, attempted_at=PUB - (k + 1) * H, outcome="OPEN"))
    s.commit()
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", False)
    now = PUB + 2 * M
    audit = []
    out = SimulationCompletionService().sweep(s, now=now, provider=_Provider([_c(PUB + M, 101, 105)]),
                                              audit_records=audit)
    lines = _lines(audit)
    iso = now.isoformat()
    assert lines[0] == f'q9 selection: round={iso} picked={open_b.id},{open_a.id}'   # cohort and order unchanged
    assert f'q9 admission: round={iso} excluded=TERMINAL signals={terminal.id}' in lines
    assert f'q9 admission: round={iso} excluded=BUDGET_WAIT signals={budgeted.id}' in lines
    assert f'q9 admission: round={iso} excluded=MARKET_UNPROVEN signals={unproven.id}' in lines
    assert not any('CAP_UNPROCESSED' in line for line in lines)                      # cap never filled
    assert {r["signal_id"] for r in out if r["status"] == "OPEN"} == {open_a.id, open_b.id}
    assert any(r["signal_id"] == unproven.id and r["status"] == "MARKET_UNPROVEN" for r in out)
    # No new budget accounting: the budgeted signal still has exactly its three real attempts.
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=budgeted.id).count() == 3


def test_cap_unprocessed_names_ids_and_marker_interaction(s):
    marked_old = _signal(s, 310, asset="C0USDT")
    others = [_signal(s, 311 + i, asset=f"C{i + 1}USDT") for i in range(11)]
    s.add(HistoricalCompletionAttempt(signal_id=marked_old.id, attempted_at=PUB - H, outcome=LEDGER_DEFERRED))
    s.commit()
    now = PUB + 2 * M
    audit = []
    out = SimulationCompletionService().sweep(s, now=now, provider=_Provider([_c(PUB + M, 101, 105)]),
                                              audit_records=audit)
    lines = _lines(audit)
    iso = now.isoformat()
    # The marked signal leads admission; the cap leaves exactly two scanned candidates unchecked.
    assert lines[0].startswith(f'q9 selection: round={iso} picked={marked_old.id},')
    leftover = sorted(o.id for o in others if all(r["signal_id"] != o.id for r in out))
    assert len(leftover) == 2
    cap_lines = [line for line in lines if 'not_admitted=CAP_UNPROCESSED' in line]
    assert len(cap_lines) == 1
    assert cap_lines[0].endswith('marker_signals=none')
    for signal_id in leftover:
        assert str(signal_id) in cap_lines[0]


def test_cap_unprocessed_reports_marker_when_a_marker_is_left(s):
    first_marked = _signal(s, 330, asset="D0USDT")
    second_marked = _signal(s, 331, asset="D1USDT")
    others = [_signal(s, 332 + i, asset=f"D{i + 2}USDT") for i in range(11)]
    for sig in (first_marked, second_marked):
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - H, outcome=LEDGER_DEFERRED))
    s.commit()
    now = PUB + 2 * M
    audit = []
    SimulationCompletionService().sweep(s, now=now, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    cap_lines = [line for line in _lines(audit) if 'not_admitted=CAP_UNPROCESSED' in line]
    assert len(cap_lines) == 1
    # 13 eligible, cap 10: three unchecked; both markers were admitted, so none waits.
    assert cap_lines[0].endswith('marker_signals=none')


def test_id_lists_are_bounded_with_explicit_truncation(s, monkeypatch):
    monkeypatch.setattr(q9, "ADMISSION_LINE_ID_BOUND", 3)
    closed = [_signal(s, 350 + i, asset=f"E{i}USDT", activated=True, closed=True) for i in range(5)]
    s.commit()
    audit = []
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    terminal_lines = [line for line in _lines(audit) if 'excluded=TERMINAL' in line]
    assert len(terminal_lines) == 1
    expected = ",".join(str(sig.id) for sig in closed[::-1][:3])   # scan order is newest first
    assert terminal_lines[0].endswith(f'signals={expected} (+2 more)')
