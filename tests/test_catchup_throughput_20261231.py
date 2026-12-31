"""Catch-up throughput ceiling (live 2026-12-31).

Timed readings 18:32:49-18:37:34 Aden on ccd217e3: BTCUSDT Futures
distance grew 1,622,014 -> 1,635,398 agg ids and ETHUSDT
2,199,132 -> 2,205,372 (net +46.96 and +21.89 ids/s) with both REST
fills running, after the buffer-overflow fix eab13f49 deployed. The
binding ceiling was arithmetic: the shared Futures aggTrades budget
admitted 60 calls/min x 1000 ids/page = 1000 ids/s COMBINED across
symbols, below the live agg rate, so the distance could never close.
The budget now admits 100 calls/min (2000 weight/min sustained,
2100 worst rolling minute of the 2400 venue limit) and the
per-symbol collapsed pace matches it, lifting the combined ceiling
to ~1667 ids/s. No lifecycle rule changes; gap events still replay
in true order inside recovered evidence.
"""
from capitalguard.infrastructure.market.aggtrades_budget import (
    aggtrades_budget)
from capitalguard.infrastructure.market.ws_client import BinanceWSClient


def test_fill_ceiling_exceeds_observed_live_growth():
    budget = aggtrades_budget("FUTURES")
    ceiling_ids_per_second = (
        budget.calls_per_minute * BinanceWSClient._BACKFILL_PAGE_LIMIT
        / 60.0)
    # Old ceiling 1000 ids/s combined; observed net growth alone was
    # +69.85 ids/s combined on top of whatever the fill delivered.
    assert ceiling_ids_per_second > 1600
    # Declared venue margin survives: worst rolling minute < limit.
    worst = (budget.calls_per_minute + budget.burst_calls) * budget.weight
    assert worst == 2100
    assert budget.weight_limit_per_minute - worst == 300


def test_pace_lets_one_symbol_use_whole_budget():
    budget = aggtrades_budget("FUTURES")
    pace = BinanceWSClient._BACKFILL_COLLAPSED_PAGE_PACE
    # Page starts per minute allowed by pace >= budget admissions, so
    # a single catching-up symbol is governed by the shared budget
    # alone, never stranded below it by its own pace.
    assert 60.0 / pace >= budget.calls_per_minute


def test_budget_snapshot_names_admissions_and_pending():
    snap = aggtrades_budget("FUTURES").snapshot()
    assert snap["calls_per_minute"] == 100.0
    assert snap["weight_limit_per_minute"] == 2400
    assert isinstance(snap["admitted_total"], int)
    assert isinstance(snap["pending"], int)
