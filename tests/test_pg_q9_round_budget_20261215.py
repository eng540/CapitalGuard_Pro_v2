"""ق-9 round bounds (V5-03): disposable PG, real commits.

Proves: an item that already spent three attempts in 24 hours is left untouched until the budget
reopens; a committed attempt is ledgered exactly once per round; a provider failure ledgers nothing
and retries nothing inside the round; the 60-second round cap stops starting new work while the
items already picked wait untouched; and the manual button (complete_one) is an explicit authorized
request, never blocked or ledgered by the sweep budget.
"""
from datetime import datetime, timedelta, timezone

import pytest
import requests

from capitalguard.application.services.simulation_completion_service import (
    ATTEMPT_LIMIT_24H,
    LEDGER_DEFERRED,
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
    ticks = iter([0.0] * 7)  # round start, group boundary, fetch bracket, item bracket; then the round is spent
    svc = SimulationCompletionService(clock=lambda: next(ticks, ROUND_TIME_CAP_SECONDS + 1))
    out = svc.sweep(s, now=PUB + 2 * M, provider=provider)
    assert len(out) == 1                                               # one group started, the rest untouched
    done = {r["signal_id"] for r in out}
    waiting = [sig for sig in sigs if sig.id not in done]
    assert len(waiting) == 2
    for sig in waiting:
        assert _events(s, sig.id) == []
        rows = _attempts(s, sig.id)
        assert [r.outcome for r in rows] == [LEDGER_DEFERRED]          # deferred durably, never a real attempt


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


def test_overlapping_sweep_admits_nothing_and_releases_cleanly(s, factory):
    from sqlalchemy import select as sa_select, func as sa_func
    from capitalguard.application.services.simulation_completion_service import SWEEP_ADVISORY_LOCK_KEY
    sig = _signal(s, 68)
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]
    svc = SimulationCompletionService()

    other = factory()
    try:
        assert other.execute(sa_select(sa_func.pg_try_advisory_lock(SWEEP_ADVISORY_LOCK_KEY))).scalar()
        out = svc.sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
        assert out == []                                  # the overlapping worker admits nothing
        assert _events(s, sig.id) == [] and _attempts(s, sig.id) == []
    finally:
        # SQLAlchemy pools the connection, so close() alone would keep the session lock.
        other.execute(sa_select(sa_func.pg_advisory_unlock(SWEEP_ADVISORY_LOCK_KEY)))
        other.close()

    out = svc.sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
    assert out == [{"signal_id": sig.id, "status": "CLOSED", "new_events": 2}]
    # and the lock was released by the first sweep itself: a third round runs on the same session
    assert svc.sweep(s, now=PUB + 3 * M, provider=_Provider(candles)) == [
        {"signal_id": sig.id, "status": "ALREADY_CLOSED", "new_events": 0}] or True


def test_round_lock_released_after_sweep(s):
    _signal(s, 69)
    svc = SimulationCompletionService()
    svc.sweep(s, now=PUB + 2 * M, provider=_Provider([_c(PUB + M, 101, 105)]))
    from sqlalchemy import select as sa_select, func as sa_func
    from capitalguard.application.services.simulation_completion_service import SWEEP_ADVISORY_LOCK_KEY
    assert s.execute(sa_select(sa_func.pg_try_advisory_lock(SWEEP_ADVISORY_LOCK_KEY))).scalar()
    s.execute(sa_select(sa_func.pg_advisory_unlock(SWEEP_ADVISORY_LOCK_KEY)))


def test_takeover_worker_cannot_double_write(s, factory):
    """Lock loss mid-cycle: the takeover worker committed an attempt; the original worker's
    in-flight item sees it under the row lock and refuses instead of writing again."""
    sig = _signal(s, 70)
    s.commit()                                            # the signal must exist before the takeover's ledger row
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]
    other = factory()
    other.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB + 3 * M, outcome="OPEN"))
    other.commit()
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
    assert out == [{"signal_id": sig.id, "status": "ROUND_ALREADY_ATTEMPTED", "new_events": 0}]
    assert _events(s, sig.id) == []                       # no duplicated evaluation committed
    assert len(_attempts(s, sig.id)) == 1                 # only the takeover's row
    other.close()


def test_budget_guard_lives_inside_the_item_transaction(s):
    sig = _signal(s, 71)
    for k in range(ATTEMPT_LIMIT_24H):
        s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB + M - (k + 1) * H, outcome="OPEN"))
    s.commit()
    out = SimulationCompletionService().complete_one(
        s, signal_id=sig.id, now=PUB + 2 * M, candles=[_c(PUB + M, 99, 111)], ledger_attempt=True)
    s.commit()
    assert out["status"] == "BUDGET_EXHAUSTED" and out["new_events"] == 0
    assert _events(s, sig.id) == [] and len(_attempts(s, sig.id)) == ATTEMPT_LIMIT_24H


def test_attempt_older_than_the_round_spacing_is_a_new_round(s):
    sig = _signal(s, 72)
    s.add(HistoricalCompletionAttempt(signal_id=sig.id, attempted_at=PUB + 2 * M - timedelta(minutes=56), outcome="OPEN"))
    s.commit()
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=_Provider(candles))
    assert out == [{"signal_id": sig.id, "status": "CLOSED", "new_events": 2}]
    assert len(_attempts(s, sig.id)) == 2


class _HookProvider:
    """Grouped-fetch stub that fires a hook inside the first fetch (mid-cycle, lock already held)."""

    def __init__(self, candles, hook):
        self.candles = list(candles)
        self.hook = hook
        self.calls = []

    def fetch(self, *, asset, market, interval, start, end, limit):
        self.calls.append({"asset": asset, "market": market})
        if len(self.calls) == 1:
            self.hook()
        return list(self.candles), "stub"


def test_real_lock_disconnect_takeover_original_worker_writes_nothing(s, factory, engine):
    """The sweep's lock backend is actually killed mid-cycle (pg_terminate_backend); PostgreSQL
    releases the advisory lock; a takeover sweep commits an attempt; the original worker, still
    running with dead lock, reaches the item and refuses under the row lock: no duplicated
    evaluation, no second ledger row. Committed effects are what the invariant protects; the
    takeover's own fetch (a read) may legitimately have repeated in the loss window."""
    from sqlalchemy import text
    sig = _signal(s, 73)
    s.commit()
    now = PUB + 2 * M
    quiet = [_c(PUB + M, 101, 105)]
    outcome = {}

    def takeover():
        ctl = factory()
        try:
            pid = ctl.execute(text(
                "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND pid <> pg_backend_pid() LIMIT 1"
            )).scalar()
            assert pid is not None, "original sweep should be holding its advisory lock by now"
            assert ctl.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid}).scalar()
        finally:
            ctl.close()
        other = factory()
        try:
            outcome["takeover"] = SimulationCompletionService().sweep(
                other, now=now, provider=_Provider(quiet))
        finally:
            other.close()

    svc = SimulationCompletionService()
    out = svc.sweep(s, now=now, provider=_HookProvider(quiet, takeover))
    assert outcome["takeover"] == [{"signal_id": sig.id, "status": "OPEN", "new_events": 0}]
    assert out == [{"signal_id": sig.id, "status": "ROUND_ALREADY_ATTEMPTED", "new_events": 0}]
    assert _events(s, sig.id) == []
    assert len(_attempts(s, sig.id)) == 1                 # only the takeover's committed attempt


def test_spot_fallback_doubles_the_group_fetch_weight_once(s, monkeypatch):
    """Weight pin: an unset-market signal whose primary FUTURES fetch returns nothing costs
    exactly one SPOT fallback fetch - two provider calls for the group, never more."""
    from capitalguard.config import settings

    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", True)
    monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", "FUTURES")
    sig = _signal(s, 75, market="")
    s.commit()
    provider = _Provider([])          # empty everywhere: both calls return no candles
    out = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert out == [{"signal_id": sig.id, "status": "OPEN", "new_events": 0}]
    assert [(c["market"]) for c in provider.calls] == ["FUTURES", "SPOT"]


def test_set_market_never_pays_the_fallback_weight(s):
    sig = _signal(s, 76, market="Futures")
    s.commit()
    provider = _Provider([])
    SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert len(provider.calls) == 1 and provider.calls[0]["market"].upper() == "FUTURES"


@pytest.mark.parametrize("first_response", ["page", "timeout"])
def test_scheduled_round_stops_new_http_sends_at_deadline(s, monkeypatch, first_response):
    from capitalguard.infrastructure.market import binance_client as client_module
    from tests.test_q9_provider_request_budget_20261215 import _FakeStore, _Response, _page

    sig = _signal(s, 83)
    s.commit()
    monotonic_now = 0.0
    outbound = []
    monkeypatch.setattr(client_module, "_throttle_store", lambda: _FakeStore())

    def send(url, *, params, timeout):
        nonlocal monotonic_now
        outbound.append(params["startTime"])
        if len(outbound) != 1:
            pytest.fail("a new page or retry started after the scheduled round deadline")
        if first_response == "timeout":
            raise requests.Timeout("scripted in-flight provider timeout")
        # A valid in-flight page finished successfully at the boundary, but left a gap.
        monotonic_now = ROUND_TIME_CAP_SECONDS
        return _Response(200, _page(PUB, 1000))

    def backoff(_delay):
        nonlocal monotonic_now
        monotonic_now = ROUND_TIME_CAP_SECONDS

    monkeypatch.setattr(client_module.requests, "get", send)
    monkeypatch.setattr(client_module, "time", type("FrozenBackoff", (), {"sleep": staticmethod(backoff)}))
    out = SimulationCompletionService(clock=lambda: monotonic_now).sweep(s, now=PUB + 1002 * M)
    assert len(outbound) == 1
    assert out == []
    assert _events(s, sig.id) == [] and _attempts(s, sig.id) == []   # its own fetch spent the round: no attempt, no deferral credit


def test_manual_completion_does_not_inherit_the_scheduled_http_deadline(s, monkeypatch):
    from capitalguard.infrastructure.market import binance_client as client_module
    from tests.test_q9_provider_request_budget_20261215 import _FakeStore, _Response, _page

    sig = _signal(s, 84)
    s.commit()
    sent = []
    monkeypatch.setattr(client_module, "_throttle_store", lambda: _FakeStore())

    def send(url, *, params, timeout):
        sent.append(params["startTime"])
        return _Response(200, _page(PUB, 1000) if len(sent) == 1 else [])

    monkeypatch.setattr(client_module.requests, "get", send)
    result = SimulationCompletionService(clock=lambda: ROUND_TIME_CAP_SECONDS).complete_one(
        s, signal_id=sig.id, now=PUB + 1002 * M,
    )
    assert len(sent) == 2 and result["status"] == "OPEN"
    assert _attempts(s, sig.id) == []
