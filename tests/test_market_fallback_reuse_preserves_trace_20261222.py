"""A saved Futures->Spot fallback trace survives reuse under a later request policy.

The first run is a real fallback: policy FUTURES, Futures candles unavailable,
the whole run redone on SPOT, and ``assumed_market``/``market_fallback`` persisted
on the run. A later ``replay_g6`` for the same window reuses that saved run
(no fetch); its result, the stored record, and the card must still carry the
transition that actually produced the run, whatever the later policy says.
"""
import pytest
from sqlalchemy import select

from capitalguard.application.services.historical_market_replay_service import (
    HistoricalMarketReplayService as R,
)
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import HistoricalReplayRun, HistoricalSignal
from tests.test_market_unspecified_does_not_block_20261130 import SeriesProvider, _run_with


@pytest.fixture
def switch(monkeypatch):
    def set_(on, market="FUTURES"):
        monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", on)
        monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", market)

    set_(False)
    return set_


@pytest.mark.parametrize("later", ["policy_spot", "policy_off", "stated_spot"])
def test_reusing_a_saved_fallback_run_never_erases_its_transition_trace(db_session, switch, later):
    switch(True, "FUTURES")
    item = _run_with(db_session, SeriesProvider("error"))["items"][0]
    assert item["assumed_market"] == "SPOT" and item["market_fallback"] is True

    run = db_session.execute(select(HistoricalReplayRun)).scalars().one()
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert signal.market is None
    assert run.result_json["assumed_market"] == "SPOT"
    assert run.result_json["market_fallback"] is True
    saved_result = dict(run.result_json)

    # The later request arrives under a different policy / stated market.
    if later == "policy_spot":
        switch(True, "SPOT")
    elif later == "policy_off":
        switch(False)
    else:
        switch(True, "FUTURES")
        signal.market = "SPOT"
        db_session.flush()

    provider = SeriesProvider("ok")
    out = R().replay_g6(
        db_session,
        signal_id=signal.id,
        materialization_id=run.materialization_id,
        start=run.window_start,
        replay_end=run.window_end,
        interval=run.interval,
        limit=run.limit_count,
        provider=provider,
    )

    # Reuse itself is intact: same saved run, no new fetch, no second run.
    assert out["replayed"] is True and out["run"].id == run.id
    assert provider.markets == []
    assert len(db_session.execute(select(HistoricalReplayRun)).scalars().all()) == 1

    # The saved transition trace is reported and stored exactly as saved.
    assert out["assumed_market"] == "SPOT"
    assert out["market_fallback"] is True
    assert out["market_assumed"] is True
    db_session.expire(run)
    assert run.result_json == saved_result

    # And the card still names the Spot series the simulation actually ran on.
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card

    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
            "targets": [{"price": "110"}]}
    text = build_single_result_card(
        base,
        temporal_route="HISTORICAL_CANDIDATE",
        replay_result={**out, "replay_status": "COMPLETED", "lifecycle_status": "CLOSED_TARGETS"},
    ).text
    assert "سوق المحاكاة: فوري" in text
