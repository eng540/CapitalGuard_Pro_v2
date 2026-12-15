"""ق-9 fair scheduling (2026-12-16): a picked-but-deferred signal must not wait behind fresh work.

Proves with disposable PG and real commits:
- when the round budget serves fewer groups than admitted, the unreached signals are ledgered
  as deferrals (durable, never attempt-budgeted) and lead the very next round, ahead of both
  already-served and never-checked signals;
- a signal whose own group fetch consumed the round is observed but earns no deferral credit,
  so it cannot keep jumping ahead of signals that never received any budget;
- deferral rows spend neither the 3-per-24h attempt budget nor the 55-minute round spacing;
- each deferred evidence line names the stage the round was consumed in (FETCH before any
  candles for its series arrived, COMPLETE after they did) with the fetch/eval elapsed split.
"""
from datetime import timedelta

from capitalguard.application.services import simulation_completion_service as q9
from capitalguard.application.services.simulation_completion_service import (
    LEDGER_DEFERRED,
    LEDGER_RETRY_DEFERRED,
    ROUND_TIME_CAP_SECONDS,
    SimulationCompletionService,
)
from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
from tests.test_pg_q9_simulation_completion_20261215 import (  # noqa: F401
    M, PUB, _c, _events, _Provider, _signal, engine, factory, pytestmark, s,
)

H = timedelta(hours=1)


def _one_group_per_round_clock():
    """8 clock reads: round start, boundary, fetch bracket, item bracket, then spent at the next boundary."""
    ticks = iter([0.0] * 7 + [ROUND_TIME_CAP_SECONDS])
    return lambda: next(ticks)


def _served(out):
    return {r["signal_id"] for r in out if r["status"] in {"OPEN", "CLOSED"}}


def test_deferred_signals_lead_the_next_rounds_in_service_order(s):
    """Five single-symbol groups, one group served per round. Round 1 serves the newest; the
    deferred remainder must lead round 2 ahead of the just-served signal, and the
    longest-waiting deferred must lead round 3."""
    sigs = [_signal(s, 200 + i, asset=f"D{i}USDT") for i in range(5)]
    s.commit()
    provider = _Provider([_c(PUB + M, 101, 105)])
    svc_kwargs = dict(provider=provider)

    first = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(s, now=PUB + 2 * M, **svc_kwargs)
    assert _served(first) == {sigs[4].id}                       # freshest admitted first while all are unchecked
    deferred_round_1 = {sigs[0].id, sigs[1].id, sigs[2].id, sigs[3].id}
    for signal_id in deferred_round_1:
        rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).all()
        assert [r.outcome for r in rows] == [LEDGER_DEFERRED]   # durable deferral, not an attempt

    second = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(s, now=PUB + 2 * M + H, **svc_kwargs)
    assert _served(second) == {sigs[3].id}                      # a deferred signal, not the round-1 one, not fresh work

    third = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(s, now=PUB + 2 * M + 2 * H, **svc_kwargs)
    assert _served(third) == {sigs[2].id}                       # the longest-waiting deferred leads

    fourth = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(s, now=PUB + 2 * M + 3 * H, **svc_kwargs)
    assert _served(fourth) == {sigs[1].id}
    real = [r for r in s.query(HistoricalCompletionAttempt).all() if r.outcome in q9.REAL_ATTEMPT_OUTCOMES]
    assert len(real) == 4                                       # one real attempt per served signal only


def test_admission_keeps_a_deferred_signal_ahead_of_newer_admissions(s):
    """Cohort growth between rounds must not push a deferred signal out of the next round:
    the ledgered deferral is admitted ahead of a newer never-checked signal."""
    older = _signal(s, 210, asset="E0USDT")
    newer = _signal(s, 211, asset="E1USDT")
    s.commit()
    # Round 1: only the newest fits the budget; the older one is deferred and ledgered.
    first = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(
        s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]))
    assert _served(first) == {newer.id}
    # A fresher signal arrives before round 2. With plain newest-first admission it would
    # take the lead; the deferral ledger must outrank it.
    freshest = _signal(s, 212, asset="E2USDT")
    s.commit()
    second = SimulationCompletionService(clock=_one_group_per_round_clock()).sweep(
        s, now=PUB + 2 * M + H, provider=_Provider([_c(PUB + M, 101, 105)]))
    assert _served(second) == {older.id}
    rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=freshest.id).all()
    assert [r.outcome for r in rows] == [LEDGER_DEFERRED]


def test_group_whose_own_fetch_consumed_the_round_earns_no_deferral_credit(s):
    sig_a = _signal(s, 220, asset="F0USDT")
    sig_b = _signal(s, 221, asset="F1USDT")
    s.commit()
    elapsed = [0.0]

    class SlowGroup:
        def fetch(self, *, asset, **kwargs):
            elapsed[0] += ROUND_TIME_CAP_SECONDS
            raise q9._RoundDeadlineReached()

    audit = []
    out = SimulationCompletionService(clock=lambda: elapsed[0]).sweep(
        s, now=PUB + 2 * M, provider=SlowGroup(), audit_records=audit)
    assert out == []
    # The fetched-and-aborted group (sig_b, newer, fetched first) is observed without ledger credit;
    # the never-fetched sig_a is ledgered, so it leads next round.
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=sig_b.id).count() == 0
    rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=sig_a.id).all()
    assert [r.outcome for r in rows] == [LEDGER_DEFERRED]
    lines = [msg % tuple(args) for msg, *args in audit]
    now_iso = (PUB + 2 * M).isoformat()
    assert f'q9 evidence: round={now_iso} signal={sig_b.id} explicit_market=NOT_CHECKED ' \
           f'outcome=DEFERRED_OWN_FETCH stage=FETCH fetch_s=60.0 eval_s=0.0 marker=NONE' in lines
    assert f'q9 evidence: round={now_iso} signal={sig_a.id} explicit_market=NOT_CHECKED ' \
           f'outcome=DEFERRED_DEADLINE stage=FETCH fetch_s=60.0 eval_s=0.0 marker=STORED' in lines


def test_deferral_rows_spend_neither_attempt_budget_nor_round_spacing(s):
    sig = _signal(s, 230)
    for k in range(q9.ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - (k + 1) * M, outcome=LEDGER_DEFERRED))
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - (k + 1) * M, outcome=LEDGER_RETRY_DEFERRED))
    s.commit()
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
    assert out == [{"signal_id": sig.id, "status": "CLOSED", "new_events": 2}]   # six deferrals: still admitted and served
    real = [r for r in s.query(HistoricalCompletionAttempt).filter_by(signal_id=sig.id).all()
            if r.outcome in q9.REAL_ATTEMPT_OUTCOMES]
    assert len(real) == 1


def test_real_attempt_budget_still_excludes_after_deferrals(s):
    sig = _signal(s, 231)
    for k in range(q9.ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - (k + 1) * H, outcome="OPEN"))
    s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - M, outcome=LEDGER_DEFERRED))
    s.commit()
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=_Provider([_c(PUB + M, 101, 105)]))
    assert out == []                                                  # real budget spent: untouched
    assert _events(s, sig.id) == []
    rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=sig.id).all()
    assert len(rows) == q9.ATTEMPT_LIMIT_24H + 1                      # and the deferral stays uncounted


def test_recent_deferral_does_not_trigger_round_spacing(s):
    sig = _signal(s, 232)
    s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB + 2 * M - timedelta(minutes=56), outcome="OPEN"))
    s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB + 2 * M - timedelta(minutes=5), outcome=LEDGER_DEFERRED))
    s.commit()
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
    assert out == [{"signal_id": sig.id, "status": "CLOSED", "new_events": 2}]


def test_defer_evidence_names_complete_stage_when_budget_spent_between_items(s):
    older, newer = _signal(s, 240), _signal(s, 241)     # same series: one shared fetch
    s.commit()
    # start=0, boundary=0, fetch 0->1s, item check=1, item start=1, item end=3 (eval 2s), next check: spent.
    ticks = iter([0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 3.0, ROUND_TIME_CAP_SECONDS])
    audit = []
    out = SimulationCompletionService(clock=lambda: next(ticks)).sweep(
        s, now=PUB + 3 * M, provider=_Provider([_c(PUB, 95, 101)]), audit_records=audit)
    assert out == [{"signal_id": newer.id, "status": "OPEN", "new_events": 1}]
    lines = [msg % tuple(args) for msg, *args in audit]
    now_iso = (PUB + 3 * M).isoformat()
    assert lines == [
        f'q9 selection: round={now_iso} picked={newer.id},{older.id}',
        f'q9 evidence: round={now_iso} signal={newer.id} explicit_market=NOT_CHECKED outcome=OPEN '
        f'stage=COMPLETE fetch_s=1.0 eval_s=2.0',
        f'q9 evidence: round={now_iso} signal={older.id} explicit_market=NOT_CHECKED outcome=DEFERRED_DEADLINE '
        f'stage=COMPLETE fetch_s=1.0 eval_s=2.0 marker=STORED',
    ]
    rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=older.id).all()
    assert [r.outcome for r in rows] == [LEDGER_DEFERRED]


def test_unconfirmed_deferral_commit_is_reported_without_claiming_absence(s, monkeypatch):
    """A raised deferral commit means unknown durability, never proven absence: the evidence
    line still drains with marker=COMMIT_UNCONFIRMED, and the next round simply starts fresh."""
    older = _signal(s, 250, asset="G0USDT")
    newer = _signal(s, 251, asset="G1USDT")
    s.commit()
    # Round start, group boundary, then the budget is spent before any fetch: both defer.
    ticks = iter([0.0, ROUND_TIME_CAP_SECONDS])
    real_commit = s.commit
    state = {"fail": True}

    def flaky_commit():
        if state["fail"]:
            state["fail"] = False
            raise OSError("synthetic commit acknowledgment lost")
        return real_commit()

    monkeypatch.setattr(s, "commit", flaky_commit)
    now = PUB + 2 * M
    audit = []
    out = SimulationCompletionService(clock=lambda: next(ticks)).sweep(
        s, now=now, provider=_Provider([_c(PUB + M, 101, 105)]), audit_records=audit)
    assert out == []
    now_iso = now.isoformat()
    lines = [msg % tuple(args) for msg, *args in audit]
    assert f'q9 evidence: round={now_iso} signal={newer.id} explicit_market=NOT_CHECKED ' \
           f'outcome=DEFERRED_DEADLINE stage=FETCH fetch_s=0.0 eval_s=0.0 marker=COMMIT_UNCONFIRMED' in lines
    assert f'q9 evidence: round={now_iso} signal={older.id} explicit_market=NOT_CHECKED ' \
           f'outcome=DEFERRED_DEADLINE stage=FETCH fetch_s=0.0 eval_s=0.0 marker=COMMIT_UNCONFIRMED' in lines
    assert s.query(HistoricalCompletionAttempt).count() == 0   # here the rollback really discarded them

    # The following round starts with no durable markers: admission is newest-first again,
    # and a clean commit reports STORED.
    ticks2 = iter([0.0, ROUND_TIME_CAP_SECONDS])
    audit2 = []
    SimulationCompletionService(clock=lambda: next(ticks2)).sweep(
        s, now=now + H, provider=_Provider([_c(PUB + M, 101, 105)]), audit_records=audit2)
    rows = s.query(HistoricalCompletionAttempt).all()
    assert sorted(r.outcome for r in rows) == [LEDGER_DEFERRED, LEDGER_DEFERRED]
    lines2 = [msg % tuple(args) for msg, *args in audit2]
    assert all('marker=STORED' in line for line in lines2 if 'q9 evidence:' in line)
