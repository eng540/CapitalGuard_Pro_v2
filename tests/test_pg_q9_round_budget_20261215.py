"""ق-9 round bounds (V5-03): disposable PG, real commits.

Proves: an item that already spent three attempts in 24 hours is left untouched until the budget
reopens; a committed attempt is ledgered exactly once per round; a provider failure ledgers nothing
and retries nothing inside the round; the 60-second round cap stops starting new work while the
items already picked wait untouched; and the manual button (complete_one) is an explicit authorized
request, never blocked or ledgered by the sweep budget.
"""
from datetime import datetime, timedelta, timezone

from capitalguard.application.services.simulation_completion_service import (
    ATTEMPT_LIMIT_24H,
    ROUND_TIME_CAP_SECONDS,
    SimulationCompletionService,
)
from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
from tests.test_pg_q9_simulation_completion_20261215 import (  # noqa: F401
    M, PUB, _c, _events, _Provider, _signal, engine, factory, pytestmark, s,
)

H = timedelta(hours=1)


def _attempts(s, signal_id):
    return s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).all()


def test_three_attempts_in_24h_exclude_the_item_until_the_window_reopens(s):
    spent = _signal(s, 60)
    fresh = _signal(s, 61)
    for k in range(ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=spent.id, attempted_at=PUB - (k + 1) * H, outcome="OPEN"))
    s.add(HistoricalCompletionAttempt(signal_id=fresh.id, attempted_at=PUB - 25 * H, outcome="OPEN"))  # outside the window
    s.commit()
    provider = _Provider([_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)])
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider)
    ids = {r["signal_id"] for r in out}
    assert spent.id not in ids and fresh.id in ids
    assert _events(s, spent.id) == []                    # untouched, not expired, not failed
    assert [e.event_type for e in _events(s, fresh.id)] == ["ACTIVATED", "TP1"]


def test_each_committed_attempt_is_ledgered_once(s):
    sig = _signal(s, 62)
    quiet = _Provider([_c(PUB + M, 101, 105)])
    out = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=quiet)
    assert out == [{"signal_id": sig.id, "status": "OPEN", "new_events": 0}]
    rows = _attempts(s, sig.id)
    assert len(rows) == 1 and rows[0].outcome == "OPEN" and rows[0].attempted_at == PUB + 2 * M


def test_provider_failure_ledgers_nothing_and_retries_nothing_in_round(s):
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
    sig = _signal(s, 63)
    provider = _Provider(error=HistoricalMarketProviderError("down"))
    out = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert out == [{"signal_id": sig.id, "status": "PROVIDER_FAILED", "new_events": 0}]
    assert _attempts(s, sig.id) == []                    # no budget spent on a group the provider never served
    assert provider.calls and len(provider.calls) == 1   # one fetch, no in-round retry


def test_round_time_cap_stops_starting_new_work(s):
    sigs = [_signal(s, 64 + i, asset=f"A{i}USDT") for i in range(3)]   # distinct symbols: one group each
    provider = _Provider([_c(PUB + M, 101, 105)])
    ticks = iter([0.0, 0.0, 0.0])                                 # round start + first group checks, then the round is spent
    svc = SimulationCompletionService(clock=lambda: next(ticks, ROUND_TIME_CAP_SECONDS + 1))
    out = svc.sweep(s, now=PUB + 2 * M, provider=provider)
    assert len(out) == 1                                               # one group started, the rest untouched
    done = {r["signal_id"] for r in out}
    waiting = [sig for sig in sigs if sig.id not in done]
    assert len(waiting) == 2
    for sig in waiting:
        assert _events(s, sig.id) == [] and _attempts(s, sig.id) == []


def test_manual_complete_one_is_an_authorized_request_outside_the_budget(s):
    sig = _signal(s, 67)
    for k in range(ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB - (k + 1) * H, outcome="OPEN"))
    s.commit()
    svc = SimulationCompletionService()
    out = svc.complete_one(s, signal_id=sig.id, now=PUB + 3 * M, candles=[_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)])
    s.commit()
    assert out["status"] == "CLOSED" and out["new_events"] == 2        # the explicit press completes
    assert len(_attempts(s, sig.id)) == ATTEMPT_LIMIT_24H              # and is not ledgered by the sweep path
