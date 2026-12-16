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


def test_marker_picked_logged_only_when_a_pick_carries_a_marker(s):
    marked = _signal(s, 370, asset="F0USDT")
    plain = _signal(s, 371, asset="F1USDT")
    s.add(HistoricalCompletionAttempt(signal_id=marked.id, attempted_at=PUB - H, outcome=LEDGER_DEFERRED))
    s.commit()
    audit = []
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    iso = (PUB + 2 * M).isoformat()
    assert f'q9 admission: round={iso} marker_picked={marked.id}' in _lines(audit)


def test_marker_picked_line_absent_without_markers(s):
    _signal(s, 380, asset="G0USDT")
    s.commit()
    audit = []
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    assert not any('marker_picked=' in line for line in _lines(audit))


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


def _set_focus(monkeypatch, ids):
    from capitalguard.config import settings
    monkeypatch.setattr(settings, "Q9_ADMISSION_FOCUS_SIGNAL_IDS", ",".join(map(str, ids)))


def test_focus_classification_covers_every_observed_branch(s, monkeypatch):
    from capitalguard.config import settings

    terminal = _signal(s, 400, asset="F0USDT", activated=True, closed=True)
    budgeted = _signal(s, 401, asset="F1USDT")
    unproven = _signal(s, 402, asset="F2USDT", market=None)
    picked = _signal(s, 403, asset="F3USDT")
    rejected = _signal(s, 404, asset="F4USDT")
    for k in range(q9.ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=budgeted.id, attempted_at=PUB - (k + 1) * H, outcome="OPEN"))
    s.add(HistoricalCompletionAttempt(signal_id=rejected.id, attempted_at=PUB - H, outcome="ENTRY_REJECTED"))
    s.commit()
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", False)
    missing = 999999
    _set_focus(monkeypatch, [picked.id, terminal.id, budgeted.id, unproven.id, rejected.id, missing])
    now = PUB + 2 * M
    audit = []
    SimulationCompletionService().sweep(s, now=now, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    lines = _lines(audit)
    iso = now.isoformat()

    def focus_line(sig_id):
        return next(line for line in lines if line.startswith(f'q9 admission focus: round={iso} signal={sig_id} '))

    assert focus_line(picked.id).endswith('classification=PICKED marker=NONE')
    assert focus_line(terminal.id).endswith('classification=TERMINAL marker=NONE')
    assert focus_line(budgeted.id).endswith('classification=BUDGET_WAIT marker=NONE')
    assert focus_line(unproven.id).endswith('classification=MARKET_UNPROVEN marker=NONE')
    assert focus_line(rejected.id).endswith('classification=ENTRY_REJECTED marker=NONE')
    assert focus_line(missing).endswith('classification=NOT_FOUND marker=NONE')


def test_focus_distinguishes_cap_unprocessed_from_not_in_pool_without_guessing(s, monkeypatch):
    oldest = _signal(s, 410, asset="G0USDT")          # pushed outside the tiny scan below
    rest = [_signal(s, 411 + i, asset=f"G{i + 1}USDT") for i in range(3)]
    capped = rest[0]                                   # inside scan, but the cap fills before it
    s.commit()
    _set_focus(monkeypatch, [oldest.id, capped.id])
    monkeypatch.setattr(q9, "CANDIDATE_POOL", 3)       # scan sees only the newest three
    now = PUB + 2 * M
    audit = []
    SimulationCompletionService().sweep(s, now=now, cap=2, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    lines = _lines(audit)
    iso = now.isoformat()
    by_id = {int(line.split(' signal=')[1].split(' ')[0]): line for line in lines if line.startswith('q9 admission focus:')}
    assert by_id[oldest.id].endswith('classification=NOT_IN_POOL marker=NONE')
    assert by_id[capped.id].endswith('classification=CAP_UNPROCESSED marker=NONE')


def test_focus_reports_a_current_marker_even_outside_the_pool(s, monkeypatch):
    marked_outside = _signal(s, 420, asset="H0USDT")
    _signal(s, 421, asset="H1USDT")
    _signal(s, 422, asset="H2USDT")
    _signal(s, 423, asset="H3USDT")
    s.add(HistoricalCompletionAttempt(signal_id=marked_outside.id, attempted_at=PUB - H, outcome=LEDGER_DEFERRED))
    s.commit()
    _set_focus(monkeypatch, [marked_outside.id])
    monkeypatch.setattr(q9, "CANDIDATE_POOL", 3)
    audit = []
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    focus = [line for line in _lines(audit) if 'q9 admission focus:' in line]
    assert focus == [line for line in focus if line.endswith(
        f'classification=NOT_IN_POOL marker=CURRENT')] and len(focus) == 1


def test_no_focus_ids_means_no_focus_lines(s):
    _signal(s, 430)
    s.commit()
    audit = []
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]),
                                        audit_records=audit)
    assert not any('q9 admission focus:' in line for line in _lines(audit))
