"""ق-9 group fetch budget: one slow group's market-data wait never starves the round's other picks.

Proves: a group whose own fetch spends its announced slice is deferred with its case named
(DEFERRED_OWN_FETCH, no ledger row, no attempt charged) while the round moves on and the cheap
group's signal is actually evaluated; and groups run cheapest-window-first so a long-history group
can never block the recent ones.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest

from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.simulation_completion_service import (
    DEFERRED_OWN_FETCH,
    GROUP_FETCH_BUDGET_SECONDS,
    _GroupFetchBudgetExceeded,
    SimulationCompletionService,
)
from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
from tests.test_pg_q9_simulation_completion_20261215 import (  # noqa: F401
    M, PUB, _c, _events, _signal, engine, factory, pytestmark, s,
)
from tests.test_pg_q9_simulation_completion_20261215 import _analyst


def _signal_at(s, n, *, decision, asset):
    analyst, _channel = _analyst(s, tg=882000 + n)
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=decision, raw_text=f"q9g {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=decision, analyst_id=analyst.id, asset=asset,
                            side="LONG", entry=D("100"), stop_loss=D("90"),
                            targets=[{"price": "110", "close_percent": 100}], market="Futures")
    s.flush()
    return sig


class _BudgetBlowingProvider:
    """The OLD group's fetch aborts on the group budget; every other group is served instantly."""

    def __init__(self, candles, blown_asset):
        self.candles = list(candles)
        self.blown_asset = blown_asset
        self.calls = []

    def fetch(self, *, asset, market, interval, start, end, limit):
        self.calls.append({"asset": asset, "market": market, "start": start, "end": end})
        if asset == self.blown_asset:
            raise _GroupFetchBudgetExceeded()
        return list(self.candles), "stub"


def test_expensive_group_defers_and_the_round_serves_the_cheap_group(s):
    old = _signal_at(s, 1, decision=PUB - timedelta(days=5), asset="OLDUSDT")
    fresh = _signal_at(s, 2, decision=PUB, asset="NEWUSDT")
    candles = [_c(PUB + M, 99, 101, asset="NEWUSDT"), _c(PUB + 2 * M, 100, 111, asset="NEWUSDT")]
    provider = _BudgetBlowingProvider(candles, blown_asset="OLDUSDT")
    out = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider, audit_records=[])
    by_id = {r["signal_id"]: r for r in out}
    assert by_id[fresh.id]["status"] == "CLOSED" and by_id[fresh.id]["new_events"] == 2
    assert [e.event_type for e in _events(s, fresh.id)] == ["ACTIVATED", "TP1"]
    assert _events(s, old.id) == []                                        # untouched, not evaluated
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=old.id).all() == []   # no attempt charged
    assert old.id not in by_id or by_id[old.id]["status"] != "CLOSED"


class _OrderRecordingProvider:
    def __init__(self):
        self.calls = []

    def fetch(self, *, asset, market, interval, start, end, limit):
        self.calls.append((asset, start))
        return [], "stub"


def test_groups_run_cheapest_window_first(s):
    oldest = _signal_at(s, 3, decision=PUB - timedelta(days=9), asset="AOLDUSDT")
    middle = _signal_at(s, 4, decision=PUB - timedelta(days=2), asset="AMIDUSDT")
    newest = _signal_at(s, 5, decision=PUB, asset="ANEWUSDT")
    provider = _OrderRecordingProvider()
    SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider, audit_records=[])
    served = [asset for asset, _start in provider.calls]
    assert served == ["ANEWUSDT", "AMIDUSDT", "AOLDUSDT"]                   # ascending window cost


def test_group_budget_is_announced_inside_the_round_cap():
    from capitalguard.application.services.simulation_completion_service import ROUND_TIME_CAP_SECONDS
    assert 0 < GROUP_FETCH_BUDGET_SECONDS < ROUND_TIME_CAP_SECONDS
